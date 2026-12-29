"""The done-condition for build step 2: twenty simultaneous refunds pay once.

The blueprint measured three cases on a prototype and asks for them as a
test:

    20 simultaneous full refunds, row lock only ................ 1 paid
    the same, with only CHECK (refunded <= paid) ............... 1 paid
    the same, with NEITHER .................................... 20 paid

The last line is the reason both layers exist, and the reason this file does
not simply trust the first. Each worker gets its own decision, so the
`unique (decision_id)` key cannot be what stops them -- only the lock and the
ledger can.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from nivaranam.store.db import DbConnection, connect
from nivaranam.store.rebuild import rebuild
from nivaranam.store.refunds import RefundLine, Reservation, release, reserve_refund
from tests.conftest import (
    CUSTOMER,
    ORDER,
    TENANT,
    budget_today,
    ledger,
    seed_decision,
    seed_store,
    seed_ticket,
)

WORKERS = 20
FULL = 120_000

pytestmark = pytest.mark.db


def _attempt(db_url: str, decision_id: int, barrier: threading.Barrier) -> Reservation:
    """One worker: open its own connection, wait for the others, then go."""
    with connect(db_url) as conn:
        barrier.wait()
        result = reserve_refund(
            conn,
            tenant_id=TENANT,
            order_ref=ORDER,
            customer_ref=CUSTOMER,
            decision_id=decision_id,
            amount_paise=FULL,
            currency="INR",
            money_mode="simulated",
            lines=(RefundLine(line_id=f"L{decision_id}", amount_paise=FULL),),
            idempotency_key=f"key-{decision_id}",
        )
        conn.commit()
        return result.reservation


def test_twenty_simultaneous_full_refunds_pay_once(
    db: DbConnection, db_url: str
) -> None:
    """The step-2 gate. Not a mock: 20 real connections, one real order."""
    seed_store(db, captured_paise=FULL)
    ticket_id = seed_ticket(db)
    decisions = [seed_decision(db, ticket_id, amount_paise=FULL) for _ in range(WORKERS)]

    barrier = threading.Barrier(WORKERS)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        outcomes = list(pool.map(lambda d: _attempt(db_url, d, barrier), decisions))

    paid = [o for o in outcomes if o is Reservation.RESERVED]
    refused = [o for o in outcomes if o is Reservation.REFUSED_NO_HEADROOM]

    assert len(paid) == 1, f"expected exactly 1 paid, got {len(paid)}: {outcomes}"
    assert len(refused) == WORKERS - 1

    after = ledger(db)
    assert after["refunded_paise"] == FULL
    assert after["refunded_paise"] <= after["captured_paise"]

    with db.cursor() as cur:
        cur.execute("select count(*) as n from refund where state = 'reserved'")
        row = cur.fetchone()
    assert row is not None and row["n"] == 1


def test_a_partial_refund_race_never_exceeds_the_capture(
    db: DbConnection, db_url: str
) -> None:
    """Twenty workers each asking for a tenth. Eight fit; the rest must not."""
    captured = 8 * 10_000
    seed_store(db, captured_paise=captured)
    ticket_id = seed_ticket(db)
    decisions = [seed_decision(db, ticket_id, amount_paise=10_000) for _ in range(WORKERS)]

    barrier = threading.Barrier(WORKERS)

    def attempt(decision_id: int) -> Reservation:
        with connect(db_url) as conn:
            barrier.wait()
            result = reserve_refund(
                conn,
                tenant_id=TENANT,
                order_ref=ORDER,
                customer_ref=CUSTOMER,
                decision_id=decision_id,
                amount_paise=10_000,
                currency="INR",
                money_mode="simulated",
                lines=(RefundLine(line_id=f"L{decision_id}", amount_paise=10_000),),
                idempotency_key=f"key-{decision_id}",
            )
            conn.commit()
            return result.reservation

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        outcomes = list(pool.map(attempt, decisions))

    paid = [o for o in outcomes if o is Reservation.RESERVED]

    assert len(paid) == 8, f"expected 8 of {WORKERS} to fit, got {len(paid)}"
    assert ledger(db)["refunded_paise"] == captured


def test_an_outside_refund_eats_into_the_headroom(db: DbConnection) -> None:
    """H3 counts refunds store staff made by hand, or it is unsound."""
    seed_store(db, captured_paise=FULL, external_refunded_paise=FULL - 1)
    ticket_id = seed_ticket(db)
    decision_id = seed_decision(db, ticket_id, amount_paise=FULL)

    result = reserve_refund(
        db,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=decision_id,
        amount_paise=FULL,
        currency="INR",
        money_mode="simulated",
        lines=(RefundLine(line_id="L1", amount_paise=FULL),),
        idempotency_key="key-outside",
    )

    assert result.reservation is Reservation.REFUSED_NO_HEADROOM
    assert "H3" in result.findings


def test_retrying_with_the_same_key_does_not_pay_twice(db: DbConnection) -> None:
    """A worker that crashed after committing must not reserve again."""
    seed_store(db, captured_paise=FULL)
    ticket_id = seed_ticket(db)
    decision_id = seed_decision(db, ticket_id, amount_paise=FULL)

    def go() -> object:
        result = reserve_refund(
            db,
            tenant_id=TENANT,
            order_ref=ORDER,
            customer_ref=CUSTOMER,
            decision_id=decision_id,
            amount_paise=FULL,
            currency="INR",
            money_mode="simulated",
            lines=(RefundLine(line_id="L1", amount_paise=FULL),),
            idempotency_key="key-same",
        )
        db.commit()
        return result

    first = go()
    second = go()

    assert first.reservation is Reservation.RESERVED  # type: ignore[attr-defined]
    assert second.reservation is Reservation.ALREADY_RESERVED  # type: ignore[attr-defined]
    assert second.refund_id == first.refund_id  # type: ignore[attr-defined]
    assert ledger(db)["refunded_paise"] == FULL


def test_the_unprovable_budget_only_moves_for_unprovable_refunds(
    db: DbConnection,
) -> None:
    """S2's counter has to be rebuildable from refund rows alone."""
    seed_store(db, captured_paise=FULL)
    ticket_id = seed_ticket(db)

    proven = seed_decision(db, ticket_id, amount_paise=10_000)
    reserve_refund(
        db,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=proven,
        amount_paise=10_000,
        currency="INR",
        money_mode="simulated",
        lines=(RefundLine(line_id="L1", amount_paise=10_000),),
        idempotency_key="key-proven",
        unprovable=False,
    )
    db.commit()
    assert budget_today(db) == 0

    guessed = seed_decision(db, ticket_id, amount_paise=20_000)
    reserve_refund(
        db,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=guessed,
        amount_paise=20_000,
        currency="INR",
        money_mode="simulated",
        lines=(RefundLine(line_id="L2", amount_paise=20_000),),
        idempotency_key="key-guessed",
        unprovable=True,
    )
    db.commit()
    assert budget_today(db) == 20_000


# --- why both layers exist ----------------------------------------------------
#
# "1 paid" above says nothing on its own: it could be the unique key, or luck,
# or a race that never actually raced. These three cases reproduce the
# blueprint's prototype measurement on a stripped-down ledger, so the claim
# "either layer is sufficient, neither is not" is measured here rather than
# quoted. Production tables are untouched; this builds and drops its own
# schema.

RACE_SCHEMA = "race_probe"


def _build_probe(conn: DbConnection, *, with_check: bool) -> None:
    check = (
        ", constraint probe_never_over_refunded check (refunded <= captured)"
        if with_check
        else ""
    )
    with conn.cursor() as cur:
        cur.execute(f"drop schema if exists {RACE_SCHEMA} cascade")
        cur.execute(f"create schema {RACE_SCHEMA}")
        cur.execute(
            f"create table {RACE_SCHEMA}.ledger ("
            f"  order_ref text primary key,"
            f"  captured  bigint not null,"
            f"  refunded  bigint not null default 0"
            f"  {check})"
        )
        cur.execute(
            f"insert into {RACE_SCHEMA}.ledger (order_ref, captured) values ('ORD-1', %s)",
            (FULL,),
        )
    conn.commit()


def _probe_worker(db_url: str, barrier: threading.Barrier, *, with_lock: bool) -> bool:
    """Read the ledger, decide, write. Returns True if this worker got paid."""
    lock = "for update" if with_lock else ""
    with connect(db_url) as conn:
        barrier.wait()
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"select captured, refunded from {RACE_SCHEMA}.ledger "
                        f"where order_ref = 'ORD-1' {lock}"
                    )
                    row = cur.fetchone()
                    assert row is not None
                    if row["captured"] - row["refunded"] < FULL:
                        return False
                    cur.execute(
                        f"update {RACE_SCHEMA}.ledger set refunded = refunded + %s "
                        f"where order_ref = 'ORD-1'",
                        (FULL,),
                    )
            return True
        except psycopg.errors.CheckViolation:
            return False


def _run_probe(db_url: str, *, with_lock: bool, with_check: bool) -> tuple[int, int, int]:
    with connect(db_url) as setup:
        _build_probe(setup, with_check=with_check)

    barrier = threading.Barrier(WORKERS)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(
            pool.map(lambda _: _probe_worker(db_url, barrier, with_lock=with_lock), range(WORKERS))
        )

    with connect(db_url) as teardown:
        with teardown.cursor() as cur:
            cur.execute(f"select captured, refunded from {RACE_SCHEMA}.ledger")
            row = cur.fetchone()
            assert row is not None
            captured, refunded = int(row["captured"]), int(row["refunded"])
            cur.execute(f"drop schema {RACE_SCHEMA} cascade")
        teardown.commit()

    return sum(results), refunded, captured


@pytest.mark.slow
@pytest.mark.parametrize(
    ("with_lock", "with_check"),
    [(True, False), (False, True), (True, True)],
    ids=["row-lock-only", "check-only", "both-as-shipped"],
)
def test_either_layer_alone_already_pays_exactly_once(
    db_url: str, with_lock: bool, with_check: bool
) -> None:
    paid, refunded, captured = _run_probe(db_url, with_lock=with_lock, with_check=with_check)

    assert paid == 1, f"{paid} of {WORKERS} workers were paid"
    assert refunded == captured, f"ledger ended at {refunded} of {captured} captured"


@pytest.mark.slow
def test_with_neither_layer_the_ledger_is_over_refunded(db_url: str) -> None:
    """The reason both layers ship.

    Note what is asserted and what is not. The blueprint records 20 of 20 paid
    from one prototype run; measured here the count is 18-20, because without
    a lock a worker that happens to read after another commits does refuse.
    The schedule is timing-dependent, so asserting an exact count would be a
    flaky test -- an earlier draft of this file asserted 20 and passed twice
    by luck before a direct measurement showed 18.

    The invariant that is not timing-dependent is the damage: more than one
    worker is paid, and the ledger ends up holding more refunded than was ever
    captured. That is the thing neither layer allows.
    """
    paid, refunded, captured = _run_probe(db_url, with_lock=False, with_check=False)

    assert paid > 1, f"only {paid} worker was paid; the race did not happen"
    assert refunded > captured, (
        f"ledger ended at {refunded} refunded of {captured} captured; "
        f"without either layer it should have gone over"
    )


# --- what happens when a database constraint is the thing that refuses -------


@pytest.mark.db
def test_a_line_already_refunded_is_refused_and_not_a_crash(db: DbConnection) -> None:
    """`refund_line_once_per_order` must come back as a refusal, not an exception.

    The Python headroom check and the database constraints are two layers on
    purpose, and the point of the second is that it catches what the first
    missed. That only helps if reaching it produces an answer the caller can
    act on.

    Found by M1, and the shape of it is worth keeping. The `try/except` sat
    *inside* `with conn.transaction()`, which works at the top level and fails
    everywhere the pipeline actually calls this: PostgreSQL turns a `COMMIT`
    on an aborted transaction into a silent `ROLLBACK`, but a `RELEASE
    SAVEPOINT` on one is an error. So when `reserve_refund` owned the
    outermost transaction the handler returned cleanly, and when it was nested
    inside a stage's transaction -- every real call -- the same handler
    crashed the stage with `InFailedSqlTransaction`.

    The first version of this test called `reserve_refund` at the top level
    and passed against the broken code. **It is wrapped in a transaction here
    for that reason**, which is how the stages call it.

    Nothing noticed before M1 because every race test is refused by the Python
    headroom check before any statement fails, and the constraint tests go
    straight to SQL without coming through this function.
    """
    seed_store(db, captured_paise=200_000)
    ticket_id = seed_ticket(db)
    first_decision = seed_decision(db, ticket_id, amount_paise=100_000)
    second_decision = seed_decision(db, ticket_id, amount_paise=100_000)

    lines = (RefundLine(line_id="L1", amount_paise=100_000),)

    # The pipeline always calls this inside the stage's own transaction, so
    # `conn.transaction()` below is a savepoint rather than a BEGIN.
    db.execute("select 1")  # opens the outer transaction

    first = reserve_refund(
        db,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=first_decision,
        amount_paise=100_000,
        currency="INR",
        money_mode="simulated",
        lines=lines,
        idempotency_key="nv-line-taken-1",
    )
    assert first.reservation is Reservation.RESERVED

    second = reserve_refund(
        db,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=second_decision,
        amount_paise=100_000,
        currency="INR",
        money_mode="simulated",
        lines=lines,
        idempotency_key="nv-line-taken-2",
    )

    assert second.reservation is Reservation.REFUSED_LINE_TAKEN
    assert not second.paid
    assert "H4" in second.findings

    # And the refusal left the ledger exactly where the first refund put it.
    assert ledger(db)["refunded_paise"] == 100_000


# --- which day the money is counted against -----------------------------------


@pytest.mark.parametrize(
    "zone",
    ["Pacific/Kiritimati", "Pacific/Midway"],
    ids=["fourteen-hours-ahead-of-utc", "eleven-hours-behind"],
)
def test_the_budget_day_is_utc_whatever_timezone_the_process_runs_in(
    db: DbConnection, zone: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S2's daily cap must be counted against the day the auditor reads.

    `rebuild.py` buckets a refund by `(created_at at time zone 'UTC')::date`
    and says in its docstring that the day is taken in UTC "so a refund does
    not land in two different days depending on who asks". `reserve_refund`
    was asking `date.today()`, which answers in whatever zone the process runs
    in. On a laptop in IST the two disagreed from 00:00 to 05:30 every night:
    a budget row opened for tomorrow while the refund counted into it carried
    today's UTC date.

    That is S2's unprovable store cap resetting five and a half hours early --
    spend the allowance, wait for local midnight, spend it again inside one
    UTC day, which is the bound M1 reports as this project's worst case.

    Two zones, because one is not enough to be sure of catching it.
    `Pacific/Kiritimati` is UTC+14, so its date runs ahead of UTC's from 10:00
    UTC onwards; `Pacific/Midway` is UTC-11 and runs behind until 11:00 UTC.
    Between them every hour is covered, so one of the two always disagrees
    with UTC -- whatever time of day the suite happens to run.
    """
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        seed_store(db, captured_paise=FULL)
        decision_id = seed_decision(db, seed_ticket(db), amount_paise=20_000)

        result = reserve_refund(
            db,
            tenant_id=TENANT,
            order_ref=ORDER,
            customer_ref=CUSTOMER,
            decision_id=decision_id,
            amount_paise=20_000,
            currency="INR",
            money_mode="simulated",
            lines=(RefundLine(line_id="L1", amount_paise=20_000),),
            idempotency_key="key-utc-day",
            unprovable=True,
        )
        db.commit()
        assert result.reservation is Reservation.RESERVED

        with db.cursor() as cur:
            cur.execute(
                "select b.day as budget_day,"
                "       (r.created_at at time zone 'UTC')::date as refund_day "
                "from refund r "
                "join daily_budget b on b.tenant_id = r.tenant_id "
                "where r.idempotency_key = %s",
                ("key-utc-day",),
            )
            row = cur.fetchone()
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()

    assert row is not None, "the unprovable refund opened no budget row at all"
    assert row["budget_day"] == row["refund_day"], (
        f"running in {zone}, the cap was counted against {row['budget_day']} while the "
        f"refund is stamped {row['refund_day']}. The auditor reads the refund's day, so "
        f"S2's daily cap would reset on the machine's clock instead of UTC."
    )


# --- giving the money back ----------------------------------------------------
#
# Every test above is about a counter that must not go up twice. These are
# about the one path where it comes down: a refund the gateway definitely
# refused. `release` is `_reserve` read backwards -- the same three locks in
# the same order, customer then order then day -- and these hold it to that,
# because a decrement that takes its locks in a different order is how two
# processes stop moving (ADR-063).


def _reserved(
    conn: DbConnection,
    amount_paise: int,
    *,
    unprovable: bool = False,
    key: str = "k1",
    line_id: str = "L1",
) -> int:
    """One reserved refund, and its id."""
    decision_id = seed_decision(conn, seed_ticket(conn), amount_paise=amount_paise)
    result = reserve_refund(
        conn,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=decision_id,
        amount_paise=amount_paise,
        currency="INR",
        money_mode="simulated",
        lines=(RefundLine(line_id=line_id, amount_paise=amount_paise),),
        idempotency_key=key,
        unprovable=unprovable,
    )
    conn.commit()
    assert result.reservation is Reservation.RESERVED, result.detail
    assert result.refund_id is not None
    return result.refund_id


def test_a_release_gives_back_the_ledger_and_the_budget_together(
    db: DbConnection,
) -> None:
    """Both counters the reservation raised, in one transaction with the state."""
    seed_store(db, captured_paise=FULL)
    refund_id = _reserved(db, 20_000, unprovable=True)
    assert ledger(db)["refunded_paise"] == 20_000
    assert budget_today(db) == 20_000

    assert release(db, TENANT, refund_id, gateway_ref="rfnd_refused")
    db.commit()

    assert ledger(db)["refunded_paise"] == 0
    assert budget_today(db) == 0
    assert rebuild(db, check_only=True).agrees


def test_a_refused_refund_frees_the_line_so_the_customer_can_still_be_paid(
    db: DbConnection,
) -> None:
    """H4 may not punish a customer for a provider's 404.

    `refund_line` is the strong half of "a line is refunded once, ever" -- a
    unique constraint with no state in it -- so a row left behind by a refund
    the gateway definitely refused bars that line forever. The first real
    Razorpay sandbox run found this: two refunds failed on a wrong URL, and
    the replacement tickets were denied by H4 for a refund that never
    happened.
    """
    seed_store(db, captured_paise=FULL)
    doomed = _reserved(db, 30_000, key="refused-once", line_id="L1")
    db.commit()
    assert _lines_held(db) == ["L1"]

    assert release(db, TENANT, doomed, gateway_ref=None)
    db.commit()

    assert _lines_held(db) == [], "the line is still held by a refund that never paid"

    # And the proof that it is actually free: the same line reserves again.
    again = _reserved(db, 30_000, key="paid-the-second-time", line_id="L1")
    db.commit()
    assert again != doomed
    assert _lines_held(db) == ["L1"]
    assert rebuild(db, check_only=True).agrees


def test_rebuild_frees_a_line_an_older_release_left_held(db: DbConnection) -> None:
    """The repair for stores that ran the version without the delete.

    Written as the database can actually be found -- a `failed` refund whose
    `refund_line` row survived -- because that is what every store running
    before the fix has, and a fix nobody can apply to an existing store is
    half a fix.
    """
    seed_store(db, captured_paise=FULL)
    refund_id = _reserved(db, 30_000, key="old-shape", line_id="L1")
    with db.cursor() as cur:
        # `release` without its delete, which is exactly the old code.
        cur.execute(
            "update refund set state = 'failed', settled_at = now() where id = %s",
            (refund_id,),
        )
        cur.execute(
            "update order_ledger set refunded_paise = refunded_paise - 30000 "
            "where tenant_id = %s and order_ref = %s",
            (TENANT, ORDER),
        )
    db.commit()
    assert _lines_held(db) == ["L1"]

    found = rebuild(db, check_only=True)
    assert not found.agrees
    assert any(d.counter == "refund_line" and "L1" in d.key for d in found.disagreements), (
        [str(d) for d in found.disagreements]
    )

    repaired = rebuild(db)
    assert repaired.repaired >= 1
    assert _lines_held(db) == []
    assert rebuild(db, check_only=True).agrees


def _lines_held(conn: DbConnection) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "select line_id from refund_line where tenant_id = %s and order_ref = %s "
            "order by line_id",
            (TENANT, ORDER),
        )
        return [row["line_id"] for row in cur.fetchall()]


def test_a_release_leaves_the_other_refunds_on_the_order_alone(
    db: DbConnection,
) -> None:
    """The decrement is this refund's amount, not the order's whole counter."""
    seed_store(db, captured_paise=FULL)
    _reserved(db, 30_000, key="stays", line_id="L1")
    doomed = _reserved(db, 20_000, key="goes", line_id="L2")
    assert ledger(db)["refunded_paise"] == 50_000

    assert release(db, TENANT, doomed, gateway_ref=None)
    db.commit()

    assert ledger(db)["refunded_paise"] == 30_000
    assert rebuild(db, check_only=True).agrees


def test_releasing_twice_gives_the_money_back_once(db: DbConnection) -> None:
    """Two workers can reach one refund: `claim_unsettled` orders the reads and
    does not reserve the row. The second call must find nothing to do.

    Without the conditional `update` this is how a failed refund hands back
    its money twice and the check constraint fires on a counter that was
    never wrong.
    """
    seed_store(db, captured_paise=FULL)
    refund_id = _reserved(db, 20_000, unprovable=True)

    assert release(db, TENANT, refund_id, gateway_ref=None)
    db.commit()
    assert not release(db, TENANT, refund_id, gateway_ref=None)
    db.commit()

    assert ledger(db)["refunded_paise"] == 0
    assert budget_today(db) == 0


def test_a_release_gives_back_the_day_the_money_was_taken_from(
    db: DbConnection,
) -> None:
    """A refund reserved yesterday and refused today releases *yesterday's* cap.

    S2's counter is per day, and the day is the refund's own
    `(created_at at time zone 'UTC')::date` -- the same expression `rebuild`
    buckets by. Decrementing today's row instead would be wrong twice over:
    yesterday stays overstated, and today goes negative or hits the `>= 0`
    check for an allowance it never spent.
    """
    seed_store(db, captured_paise=FULL)
    refund_id = _reserved(db, 20_000, unprovable=True)

    # Move the refund and the budget row it opened back one day, which is what
    # a refund that sat accepted overnight looks like.
    with db.cursor() as cur:
        cur.execute(
            "update refund set created_at = created_at - interval '1 day' where id = %s",
            (refund_id,),
        )
        cur.execute(
            "update daily_budget set day = day - 1 where tenant_id = %s", (TENANT,)
        )
        # And today has an allowance of its own, spent by somebody else.
        cur.execute(
            "insert into daily_budget (tenant_id, day, currency, unprovable_refunded_paise) "
            "values (%s, current_date, 'INR', 5_000)",
            (TENANT,),
        )
    db.commit()

    assert release(db, TENANT, refund_id, gateway_ref=None)
    db.commit()

    with db.cursor() as cur:
        cur.execute(
            "select day, unprovable_refunded_paise as spent from daily_budget "
            "where tenant_id = %s order by day",
            (TENANT,),
        )
        days = {str(r["day"]): r["spent"] for r in cur.fetchall()}

    yesterday, today = sorted(days)
    assert days[yesterday] == 0, "the day the money was taken from was not given back"
    assert days[today] == 5_000, "today's allowance was decremented instead"


def test_a_release_does_not_open_a_budget_row_to_decrement_it(
    db: DbConnection,
) -> None:
    """If the day's row is gone, there is nothing to give back there.

    Creating one in order to subtract from it would mean creating a counter
    whose only purpose is to break its own `>= 0` check. The ledger still
    comes back, and `rebuild` is what reopens budget rows.
    """
    seed_store(db, captured_paise=FULL)
    refund_id = _reserved(db, 20_000, unprovable=True)
    with db.cursor() as cur:
        cur.execute("delete from daily_budget where tenant_id = %s", (TENANT,))
    db.commit()

    assert release(db, TENANT, refund_id, gateway_ref=None)
    db.commit()

    assert ledger(db)["refunded_paise"] == 0
    with db.cursor() as cur:
        cur.execute("select count(*) as n from daily_budget where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and row["n"] == 0


def _release_worker(db_url: str, refund_id: int, barrier: threading.Barrier) -> bool:
    with connect(db_url) as conn:
        barrier.wait()
        done = release(conn, TENANT, refund_id, gateway_ref=None)
        conn.commit()
        return done


def _reserve_worker(
    db_url: str, decision_id: int, amount_paise: int, barrier: threading.Barrier
) -> Reservation:
    """`_attempt` with the amount left open, because this race is not about
    twenty workers all claiming the whole capture."""
    with connect(db_url) as conn:
        barrier.wait()
        result = reserve_refund(
            conn,
            tenant_id=TENANT,
            order_ref=ORDER,
            customer_ref=CUSTOMER,
            decision_id=decision_id,
            amount_paise=amount_paise,
            currency="INR",
            money_mode="simulated",
            lines=(RefundLine(line_id=f"NEW{decision_id}", amount_paise=amount_paise),),
            idempotency_key=f"new-{decision_id}",
        )
        conn.commit()
        return result.reservation


def test_releases_and_reservations_racing_one_order_end_up_agreeing(
    db: DbConnection, db_url: str
) -> None:
    """The lock-order test, run rather than argued.

    Ten workers reserve a tenth of the capture each while ten others release
    refunds already on the order -- every one of them wanting the customer
    row, the order's ledger and the day's budget, and the releasers wanting a
    refund row on top. If `release` took those in any other order this is
    where two of them would sit waiting for each other; Postgres would break
    the tie by killing one with a deadlock error, which `reserve_refund` does
    not catch and this test would see.

    What is asserted at the end is not "nothing failed" but the thing that
    matters: the counter still agrees with the rows it is derived from, and
    H3's ceiling held throughout.
    """
    seed_store(db, captured_paise=FULL)
    tenth = FULL // 10
    doomed = [
        _reserved(db, tenth, key=f"old-{i}", line_id=f"OLD{i}") for i in range(10)
    ]
    assert ledger(db)["refunded_paise"] == FULL

    barrier = threading.Barrier(20)
    fresh = [
        seed_decision(db, seed_ticket(db), amount_paise=tenth) for _ in range(10)
    ]
    db.commit()

    with ThreadPoolExecutor(max_workers=20) as pool:
        releasing = [pool.submit(_release_worker, db_url, r, barrier) for r in doomed]
        reserving = [
            pool.submit(_reserve_worker, db_url, d, tenth, barrier) for d in fresh
        ]
        released = [f.result() for f in releasing]
        reserved = [f.result() for f in reserving]

    assert all(released), "every release had its own refund and should have won it"
    # How many of the fresh reservations fit depends on how the two groups
    # interleaved, and that is allowed to vary. None of them may overdraw.
    assert all(r in (Reservation.RESERVED, Reservation.REFUSED_NO_HEADROOM) for r in reserved), (
        f"a worker neither paid nor was refused on headroom: {reserved}"
    )

    row = ledger(db)
    assert row["refunded_paise"] <= FULL
    assert rebuild(db, check_only=True).agrees, [
        str(d) for d in rebuild(db, check_only=True).disagreements
    ]

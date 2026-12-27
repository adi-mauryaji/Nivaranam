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
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from nivaranam.store.db import DbConnection, connect
from nivaranam.store.refunds import RefundLine, Reservation, reserve_refund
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

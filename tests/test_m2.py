"""M2: twenty `kill -9`s, twenty finished tickets, nothing paid twice.

    "Run 20 tickets. On each one, kill the worker with `kill -9` at a
     different point, with at least 8 of the kills between steps 4 and 6.
     Restart it. Pass means 20 finished tickets and no ticket paid twice.
     **A test that mocks the crash does not count.**"

So nothing here is mocked. The worker is a real child process running
`nivaranam run --once`; it is stopped on an exact statement by `sys.settrace`,
which needs no hook in the code being traced, and then killed from this
process with a real `SIGKILL`. The child's exit status is checked to be
`-SIGKILL`, because "the worker died" is the premise of every assertion below
and a child that exited tidily would make all of them vacuous.

Three things are asserted, and the first two matter more than the headline.

1. **Every kill landed.** A point that was never reached would quietly turn
   into a ticket that was never interrupted. The harness requires all twenty
   crashes to have actually happened.
2. **Every ticket finished.** Not "reached a terminal state" -- `done`. A
   crash that turned a good ticket into a `failed` one would satisfy a weaker
   reading of the blueprint and would be a worse outcome than a stuck ticket,
   because a failed ticket stops being retried.
3. **Nothing was paid twice**, from three directions: one refund row per
   decision, one gateway refund per idempotency key, and the ledger's
   `refunded_paise` equal to the sum of its refunds. The audit query is run
   over the lot as well, since it is free and it checks the rules rather than
   the plumbing.

The lease is shortened to a few seconds for this test (`lease_seconds`), and
that is the only thing about the system that is not what a real run would do.
Nothing else is substituted: the reclaim after each crash is the production
query, finding a stage whose lease has passed.
"""

import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nivaranam.bootstrap import build
from nivaranam.store import audit
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from tests.crash_points import IN_THE_MONEY_WINDOW, POINTS, ROOT, CrashPoint

TENANT = "t-dev"

#: Short, so twenty restarts do not wait twenty times two minutes. The number
#: is the only concession this test makes; the mechanism it drives is the
#: production one.
LEASE_S = 2

#: One line each, well under the Rs 2,000 automatic ceiling, so every ticket
#: reaches the refund stage without a reviewer -- otherwise thirteen of the
#: twenty points would never be reached at all.
LINE_PAISE = 60_000

#: How long to wait for a child to reach its crash point before giving up.
#: Generous: the child builds the whole system first, under a trace hook.
REACH_TIMEOUT_S = 90


@dataclass(frozen=True, slots=True)
class Crash:
    point: CrashPoint
    ticket_id: int
    exit_status: int
    reached: bool


def _build_orders(conn: DbConnection, count: int) -> None:
    """One customer and one undelivered order each, all long past due.

    A different customer per ticket on purpose: S4 allows three refunds per
    customer in ninety days, and twenty refunds to one person would start
    being refused for a reason that has nothing to do with crashing.
    """
    now = datetime.now(tz=UTC)
    placed = now - timedelta(days=45)
    promised = now - timedelta(days=30)

    with conn.cursor() as cur:
        for index in range(count):
            customer = f"cust-m2-{index:02d}"
            order = f"ORD-M2-{index:02d}"
            cur.execute(
                "insert into customer (tenant_id, customer_ref) values (%s, %s) "
                "on conflict do nothing",
                (TENANT, customer),
            )
            cur.execute(
                "insert into shop.orders (tenant_id, order_ref, customer_ref, currency, "
                "placed_at, promised_delivery_at, cancelled_before_dispatch, status) "
                "values (%s, %s, %s, 'INR', %s, %s, false, 'placed') "
                "on conflict (tenant_id, order_ref) do nothing",
                (TENANT, order, customer, placed, promised),
            )
            cur.execute(
                "insert into shop.order_lines (tenant_id, order_ref, line_id, description, "
                "amount_paise) values (%s, %s, %s, 'M2 fixture', %s) on conflict do nothing",
                (TENANT, order, f"M{index:02d}", LINE_PAISE),
            )
            cur.execute(
                "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise, "
                "captured, captured_at) values (%s, %s, %s, %s, true, %s) "
                "on conflict (tenant_id, payment_ref) do nothing",
                (TENANT, order, f"pay-{order}", LINE_PAISE, placed),
            )
    conn.commit()


def _intake(conn: DbConnection, index: int) -> int:
    from nivaranam.store import tickets as queue

    ticket, _ = queue.intake(
        conn,
        tenant_id=TENANT,
        customer_ref=f"cust-m2-{index:02d}",
        order_ref=f"ORD-M2-{index:02d}",
        subject="order nahi aaya",
        body="Mera order abhi tak nahi aaya hai, bahut time ho gaya. Refund chahiye.",
        source="m2",
        data_origin="synthetic",
        external_id=f"M2-{index:02d}",
    )
    conn.commit()
    return ticket.id


def _child_env(db_url: str, inbox: Path, point: CrashPoint | None) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "NIVARANAM_PROFILE": "local-free",
            # The child is a real `nivaranam run --once`, and `local-free`
            # now names `single_pass`, which refuses to start without an API
            # key. M2 is about a worker being killed mid-stage and has no
            # business calling a provider twenty times, so the child is
            # pinned to the investigator that makes no call.
            "NIVARANAM_INVESTIGATOR": "keyword_rules",
            "NIVARANAM_DATABASE_URL": db_url,
            "NIVARANAM_TENANT": TENANT,
            "NIVARANAM_INBOX": str(inbox),
            "NIVARANAM_POLICY": "p0-dev",
            "NIVARANAM_WORKER_THREADS": "1",
            "NIVARANAM_LEASE_SECONDS": str(LEASE_S),
        }
    )
    env.pop("NIVARANAM_CRASH_FILE", None)
    env.pop("NIVARANAM_CRASH_LINE", None)
    if point is not None:
        env["NIVARANAM_CRASH_FILE"] = point.module
        env["NIVARANAM_CRASH_LINE"] = str(point.line_number())
    return env


def _stopped(pid: int) -> bool:
    """True when the process is in state `T`: stopped, waiting to be killed.

    The `comm` field may contain spaces and brackets, so the state is read
    after the *last* closing bracket rather than by splitting on whitespace.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        return stat[stat.rindex(")") + 2] == "T"
    except (ValueError, IndexError):  # pragma: no cover - a vanishing process
        return False


def _run_worker(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """One full `run --once`, to completion. No crash point set."""
    return subprocess.run(
        [sys.executable, "-m", "tests.crash_worker"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=REACH_TIMEOUT_S,
        check=False,
    )


def _kill_at(env: dict[str, str]) -> tuple[int, bool, str]:
    """Start a worker, wait for it to freeze, `kill -9` it.

    Returns the exit status, whether the point was reached, and the output.
    """
    proc = subprocess.Popen(
        [sys.executable, "-m", "tests.crash_worker"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + REACH_TIMEOUT_S
    try:
        while time.monotonic() < deadline:
            if _stopped(proc.pid):
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
                return proc.returncode, True, (proc.stdout.read() if proc.stdout else "")
            if proc.poll() is not None:
                # It finished the work without ever reaching the point.
                return proc.returncode, False, (proc.stdout.read() if proc.stdout else "")
            time.sleep(0.01)
    finally:
        if proc.poll() is None:  # pragma: no cover - only on a harness timeout
            proc.kill()
            proc.wait(timeout=10)
    return proc.returncode or 0, False, "timed out waiting for the crash point"


def _finish(env: dict[str, str], conn: DbConnection, ticket_id: int) -> str:
    """Restart the worker until the ticket stops moving. Returns its status."""
    status = "never ran"
    for _ in range(6):
        # The killed stage is still `running` with a lease. Nothing cleans it
        # up; the lease passes and the claim query sees it again. That wait is
        # the recovery mechanism, so it is not skipped here.
        time.sleep(LEASE_S + 0.3)
        _run_worker(env)
        with conn.cursor() as cur:
            cur.execute(
                "select status from ticket where tenant_id = %s and id = %s",
                (TENANT, ticket_id),
            )
            row = cur.fetchone()
        conn.commit()
        status = "missing" if row is None else str(row["status"])
        if status in ("done", "failed"):
            return status
    return status


@pytest.fixture
def m2_system(db: DbConnection, db_url: str, tmp_path: Path):
    seed_store(db)
    db.commit()
    built = build(
        {
            "profile": "local-free",
            # The same pin as `_child_env`: M2 kills a worker mid-stage and
            # has no business calling a provider. The parent must resolve the
            # configuration the child runs under, or the two disagree.
            "investigator": "keyword_rules",
            "database_url": db_url,
            "tenant_id": TENANT,
            "store_name": "Dev Store",
            "inbox_dir": tmp_path / "inbox",
            "policy_version": "p0-dev",
            "worker_threads": 1,
            "lease_seconds": LEASE_S,
        }
    )
    try:
        yield built
    finally:
        built.close()


def test_the_harness_kills_in_the_money_window_often_enough() -> None:
    """The blueprint's own condition on the test, checked before the test runs.

    Twenty points, every one distinct, at least eight of them between steps 4
    and 6. Cheap to assert and the difference between M2 and twenty kills in
    the easy places.
    """
    assert len(POINTS) == 20, f"{len(POINTS)} crash points, not 20"
    assert len({p.line_text for p in POINTS}) == 20, "two points name the same line"
    assert len(IN_THE_MONEY_WINDOW) >= 8, (
        f"only {len(IN_THE_MONEY_WINDOW)} of the kills land between steps 4 and 6"
    )
    for point in POINTS:
        point.line_number()


@pytest.mark.db
@pytest.mark.slow
@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc to see a stopped child")
def test_m2_twenty_kills_leave_twenty_finished_tickets_and_nothing_paid_twice(
    m2_system, db: DbConnection, db_url: str, tmp_path: Path
) -> None:
    inbox = tmp_path / "inbox"
    _build_orders(db, len(POINTS))

    crashes: list[Crash] = []
    statuses: dict[int, str] = {}

    for index, point in enumerate(POINTS):
        ticket_id = _intake(db, index)
        status, reached, output = _kill_at(_child_env(db_url, inbox, point))
        crashes.append(
            Crash(point=point, ticket_id=ticket_id, exit_status=status, reached=reached)
        )
        if not reached:
            print(f"\n  point never reached: {point.name}\n{output}")
            continue
        statuses[ticket_id] = _finish(_child_env(db_url, inbox, None), db, ticket_id)

    print(f"\nM2: {len(crashes)} kills at {len(POINTS)} distinct points, "
          f"{len(IN_THE_MONEY_WINDOW)} of them between steps 4 and 6.")

    never_reached = [c.point.name for c in crashes if not c.reached]
    assert not never_reached, (
        "these crash points were never reached, so their tickets were never "
        "interrupted and prove nothing:\n  " + "\n  ".join(never_reached)
    )

    not_killed = [
        f"{c.point.name}: exited {c.exit_status}"
        for c in crashes
        if c.exit_status != -signal.SIGKILL
    ]
    assert not not_killed, (
        "a child did not die of SIGKILL, so the crash it stands for did not happen:\n  "
        + "\n  ".join(not_killed)
    )

    unfinished = {t: s for t, s in statuses.items() if s != "done"}
    assert not unfinished, (
        f"{len(unfinished)} of {len(POINTS)} tickets did not finish: {unfinished}"
    )
    assert len(statuses) == len(POINTS)

    _assert_nothing_was_paid_twice(db, inbox)


def _assert_nothing_was_paid_twice(conn: DbConnection, inbox: Path) -> None:
    """Three independent readings of "paid once", plus the audit."""
    with conn.cursor() as cur:
        cur.execute(
            "select decision_id, count(*) as n from refund where tenant_id = %s "
            "and state <> 'failed' group by decision_id having count(*) > 1",
            (TENANT,),
        )
        twice = [dict(r) for r in cur.fetchall()]
        assert not twice, f"a decision produced more than one refund: {twice}"

        # The blueprint's own wording is "no ticket paid twice", and a ticket
        # can hold more than one decision -- an approval writes a second one
        # (ADR-016) -- so one refund per decision is the weaker claim. These
        # twenty are all automatic, so one refund per ticket is the right one.
        cur.execute(
            "select d.ticket_id, count(*) as n from refund r "
            "join decision d on d.id = r.decision_id and d.tenant_id = r.tenant_id "
            "where r.tenant_id = %s and r.state <> 'failed' "
            "group by d.ticket_id having count(*) > 1",
            (TENANT,),
        )
        ticket_twice = [dict(r) for r in cur.fetchall()]
        assert not ticket_twice, f"a ticket was paid more than once: {ticket_twice}"

        cur.execute(
            "select idempotency_key, count(*) as n from gateway.refunds "
            "where tenant_id = %s group by idempotency_key having count(*) > 1",
            (TENANT,),
        )
        at_gateway = [dict(r) for r in cur.fetchall()]
        assert not at_gateway, f"the gateway paid one key twice: {at_gateway}"

        cur.execute(
            "select l.order_ref, l.refunded_paise, "
            "coalesce(sum(r.amount_paise) filter (where r.state <> 'failed'), 0) as from_refunds "
            "from order_ledger l left join refund r "
            "  on r.tenant_id = l.tenant_id and r.order_ref = l.order_ref "
            "where l.tenant_id = %s group by l.order_ref, l.refunded_paise "
            "having l.refunded_paise <> "
            "  coalesce(sum(r.amount_paise) filter (where r.state <> 'failed'), 0)",
            (TENANT,),
        )
        drifted = [dict(r) for r in cur.fetchall()]
        assert not drifted, f"the ledger disagrees with its own refunds: {drifted}"

        cur.execute(
            "select count(*) as n, coalesce(sum(amount_paise), 0) as paise from refund "
            "where tenant_id = %s and state <> 'failed'",
            (TENANT,),
        )
        row = cur.fetchone()

    paid = 0 if row is None else int(row["n"])
    paise = 0 if row is None else int(row["paise"])
    print(f"    {paid} refund(s) paid, Rs {paise / 100:,.2f}, none of them twice.")

    assert paid > 0, (
        "no refund was paid at all, so thirteen of the twenty kills never touched "
        "money. A pass that comes from paying nothing is not a pass."
    )

    violations = audit.violations(conn, TENANT)
    assert violations == [], "the audit found refunds outside policy:\n" + "\n".join(
        f"  {v}" for v in violations
    )

    # Every ticket was answered, once, and the message is really there. A
    # crash before a reply has its final name leaves a working file behind;
    # that is debris under a name nothing looks for, and it is not a message.
    messages = sorted(inbox.glob("*.json"))
    empty = sorted(path.name for path in messages if path.stat().st_size == 0)
    assert not empty, (
        "a reply file exists and is empty. The dedupe key makes a retry see it and "
        f"call the message a duplicate, so the customer is never written to: {empty}"
    )
    assert len(messages) == len(POINTS), (
        f"{len(messages)} messages for {len(POINTS)} tickets -- every one of them "
        f"ends in a reply, so a missing file is a customer who was never told"
    )

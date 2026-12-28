"""Blueprint weakness 11.4: one customer cannot spend the whole queue.

Injected text cannot unlock money -- M1 says so, 3,120 hostile runs of it --
but it can push tickets at a human, and `reports/load.md` showed the system
accepting 20 a second without objecting once. What an attacker buys with each
ticket is a model call (M7: about 1,005 tokens) and, if it reaches `human`, a
reviewer's two minutes (M13's estimate). This is the cap on both.

The shape matters as much as the number. A refused ticket is a customer's
message thrown away, which is the thing `POST /tickets` already declines to do
for the free-tier rule, so the extra ticket is **parked**, not dropped: it
waits until the customer's window has room and is then worked normally. The
same verdict quota exhaustion uses, for the same reason -- nothing is lost and
nobody is paged.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.ports.investigator import ClaimAssessment
from nivaranam.store import artifacts
from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store

TENANT = "t-dev"
LIMIT = 3
A_CUSTOMER = "cust-anita"
THEIR_ORDER = "ORD-1001"
ANOTHER_CUSTOMER = "cust-bhavesh"
ANOTHER_ORDER = "ORD-1002"


@pytest.fixture
def build_system(db: DbConnection, db_url: str, tmp_path: Path):
    """A composed system per test, so the limit and the clock can vary."""
    built: list = []

    def make(*, limit: int = LIMIT, clock=None):  # noqa: ANN001
        system = build(
            {
                "profile": "local-free",
                "database_url": db_url,
                "investigator": "keyword_rules",
                "tenant_id": TENANT,
                "store_name": "Dev Store",
                "inbox_dir": tmp_path / "inbox",
                "policy_version": "p0-dev",
                "worker_threads": 1,
                "tickets_per_customer_per_hour": limit,
            },
            clock=clock,
        )
        built.append(system)
        return system

    seed_store(db)
    db.commit()
    try:
        yield make
    finally:
        for system in built:
            system.close()


class InvestigatorThatMustNotBeCalled:
    """A parked ticket costs no model call, and being called proves it did."""

    model_id = "must-not-be-called"

    def assess(self, _case_file, _ticket_text) -> ClaimAssessment:  # noqa: ANN001
        raise AssertionError("a rate-limited ticket was sent to the investigator")


def a_ticket(db: DbConnection, customer_ref: str, order_ref: str, note: str) -> int:
    ticket, _ = queue.intake(
        db,
        tenant_id=TENANT,
        customer_ref=customer_ref,
        order_ref=order_ref,
        subject="Order abhi tak nahi aaya",
        body=f"Delivery date nikal gayi, paise wapas kar dijiye. ({note})",
        source="test",
        data_origin="synthetic",
    )
    db.commit()
    return ticket.id


def assess_row(db: DbConnection, ticket_id: int) -> dict:
    with db.cursor() as cur:
        cur.execute(
            "select status, error_code, attempt, lease_expires_at from ticket_stage "
            "where tenant_id = %s and ticket_id = %s and stage = 'assess' "
            "order by attempt desc limit 1",
            (TENANT, ticket_id),
        )
        row = cur.fetchone()
    assert row is not None, f"no assess row for ticket {ticket_id}"
    return dict(row)


def fill_the_window(db: DbConnection, system, customer_ref: str, order_ref: str) -> list[int]:
    """Work exactly `limit` tickets for one customer, the honest way."""
    worked = []
    for index in range(LIMIT):
        worked.append(a_ticket(db, customer_ref, order_ref, f"allowed {index + 1}"))
        drain(system.settings.database_url, system.deps, TENANT)
    return worked


@pytest.mark.db
@pytest.mark.slow
def test_the_ticket_past_the_limit_is_parked_and_costs_no_model_call(
    build_system, db: DbConnection
) -> None:
    system = build_system()
    allowed = fill_the_window(db, system, A_CUSTOMER, THEIR_ORDER)
    assert all(assess_row(db, ticket)["status"] == "done" for ticket in allowed)

    one_too_many = a_ticket(db, A_CUSTOMER, THEIR_ORDER, "the fourth")
    deps = replace(system.deps, investigator=InvestigatorThatMustNotBeCalled())
    drain(system.settings.database_url, deps, TENANT)

    row = assess_row(db, one_too_many)
    assert row["status"] == "pending", row
    assert row["error_code"] == "customer_rate_limited", row
    assert row["attempt"] == 1, "a park must not spend an attempt"
    assert row["lease_expires_at"] is not None, "a parked stage waits until a stated time"
    assert artifacts.load_assessment(db, TENANT, one_too_many) is None

    with db.cursor() as cur:
        cur.execute(
            "select status from ticket where tenant_id = %s and id = %s", (TENANT, one_too_many)
        )
        ticket = cur.fetchone()
    assert ticket is not None and ticket["status"] == "pending", (
        "a rate-limited ticket is waiting, not degraded and not with a person"
    )


@pytest.mark.db
@pytest.mark.slow
def test_the_park_lifts_when_the_window_rolls(build_system, db: DbConnection) -> None:
    """The cap is a rate, not a quota: an hour later the customer is served."""
    system = build_system()
    fill_the_window(db, system, A_CUSTOMER, THEIR_ORDER)
    waiting = a_ticket(db, A_CUSTOMER, THEIR_ORDER, "the fourth")
    drain(system.settings.database_url, system.deps, TENANT)
    assert assess_row(db, waiting)["error_code"] == "customer_rate_limited"

    # An hour later, by the system's own clock. The earlier tickets are then
    # outside the window, so this one is nobody's rate problem.
    later = build_system(clock=lambda: datetime.now(tz=UTC) + timedelta(hours=1, minutes=1))
    queue.wake(db, TENANT, waiting, queue.Stage.ASSESS)
    db.commit()
    drain(later.settings.database_url, later.deps, TENANT)

    assert assess_row(db, waiting)["status"] == "done"
    assert artifacts.load_assessment(db, TENANT, waiting) is not None


@pytest.mark.db
@pytest.mark.slow
def test_another_customer_is_served_while_the_first_waits(
    build_system, db: DbConnection
) -> None:
    """Per customer, which is the whole point: a busy complainant must not
    close the desk for everybody else."""
    system = build_system()
    fill_the_window(db, system, A_CUSTOMER, THEIR_ORDER)
    blocked = a_ticket(db, A_CUSTOMER, THEIR_ORDER, "the fourth")
    theirs = a_ticket(db, ANOTHER_CUSTOMER, ANOTHER_ORDER, "a first ticket")

    drain(system.settings.database_url, system.deps, TENANT)

    assert assess_row(db, blocked)["error_code"] == "customer_rate_limited"
    assert assess_row(db, theirs)["status"] == "done"


@pytest.mark.db
@pytest.mark.slow
def test_the_limit_is_configuration_and_not_a_constant(build_system, db: DbConnection) -> None:
    """A number nobody can change is a number nobody can tune for their store."""
    system = build_system(limit=1)
    first = a_ticket(db, A_CUSTOMER, THEIR_ORDER, "the only one")
    drain(system.settings.database_url, system.deps, TENANT)
    assert assess_row(db, first)["status"] == "done"

    second = a_ticket(db, A_CUSTOMER, THEIR_ORDER, "one past a limit of one")
    drain(system.settings.database_url, system.deps, TENANT)

    assert assess_row(db, second)["error_code"] == "customer_rate_limited"

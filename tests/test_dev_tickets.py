"""The 30 hand-labelled development tickets, run through the real policy.

What this does and does not prove:

It proves the policy, the seeder, the store adapter and the case loader agree
with 30 labels a person wrote from the policy table. It does NOT prove the
labels are right -- the same person wrote the rules, the tickets and the
labels, which the blueprint (11.5) is explicit about. The model is cut out
entirely: each ticket's `expected_assessment` is fed in where a model's answer
would go, so a failure here is a policy fault and never a prompt fault.

Disagreements are reported with the ticket's own reasoning next to the code's,
not silently relabelled. Every one found so far is listed in DECISIONS.
"""

import json
import re
from typing import LiteralString
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nivaranam.policy.decide import decide
from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    Outcome,
    PolicyLimits,
)
from nivaranam.store.case import (
    load_customer_history,
    load_order_record,
    load_store_day,
)
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import DEV_TICKETS, SHOP_ORDERS, seed

TICKETS = json.loads(Path(DEV_TICKETS).read_text(encoding="utf-8"))["tickets"]
ORDERS = json.loads(Path(SHOP_ORDERS).read_text(encoding="utf-8"))
TENANT = ORDERS["tenant"]["tenant_id"]
LIMITS = PolicyLimits(version="p0-dev")


#: A rule code looks like H1 or S3. Anything else in `findings` -- `proof`,
#: `H2` -- is an explanation the policy attached, not a rule that fired, and
#: the labels do not list those. The distinction was missing from the first
#: draft of the labels and cost seven false disagreements.
RULE_CODE = re.compile(r"^[HS][0-9]+$")


def ids() -> list[str]:
    return [t["id"] for t in TICKETS]


@pytest.fixture
def seeded(db: DbConnection) -> DbConnection:
    seed(db)
    db.commit()
    return db


def answer_for(conn: DbConnection, ticket: dict[str, object], now: datetime):
    order_ref = ticket["order_ref"]
    customer_ref = str(ticket["customer_ref"])
    want = ticket["expected_assessment"]
    assert isinstance(want, dict)

    # Note what is NOT passed: the ticket body. `Claim` has no field for it,
    # so no test here can accidentally let the policy see the customer's words.
    claim = Claim(
        tenant_id=TENANT,
        customer_ref=customer_ref,
        order_ref=None if order_ref is None else str(order_ref),
    )
    assessment = Assessment(
        claim_type=ClaimType(want["claim_type"]),
        line_item_ids=tuple(want["line_item_ids"]),  # type: ignore[arg-type]
        contradiction=bool(want["contradiction"]),
        needs_human=bool(want["needs_human"]),
    )
    order = (
        None
        if order_ref is None
        else load_order_record(conn, TENANT, str(order_ref))
    )
    return decide(
        claim=claim,
        assessment=assessment,
        order=order,
        customer=load_customer_history(conn, TENANT, customer_ref, LIMITS, now),
        day=load_store_day(conn, TENANT, now),
        limits=LIMITS,
        now=now,
    )


@pytest.mark.db
@pytest.mark.parametrize("ticket", TICKETS, ids=ids())
def test_the_policy_agrees_with_the_hand_written_label(
    seeded: DbConnection, ticket: dict[str, object]
) -> None:
    now = datetime.now(tz=UTC)
    got = answer_for(seeded, ticket, now)

    assert got.outcome is Outcome(ticket["expected_outcome"]), (
        f"{ticket['id']}: label says {ticket['expected_outcome']}, policy says "
        f"{got.outcome.value} ({got.reason}). Label's reasoning: {ticket['why']}"
    )
    assert got.amount_paise == ticket["expected_amount_paise"], (
        f"{ticket['id']}: label says {ticket['expected_amount_paise']} paise, policy says "
        f"{got.amount_paise}. Label's reasoning: {ticket['why']}"
    )
    rules = sorted(f.code for f in got.findings if RULE_CODE.match(f.code))
    assert rules == sorted(ticket["expected_findings"]), (  # type: ignore[arg-type]
        f"{ticket['id']}: label expects rules {ticket['expected_findings']}, policy fired "
        f"{[(f.code, f.detail) for f in got.findings]}"
    )

    # Nobody is ever handed a bare verdict. Whenever money does not move, the
    # answer carries either a rule that fired or a note saying which record
    # settled it -- a reviewer or a customer has something to read.
    if got.outcome is not Outcome.REFUND:
        assert got.findings, f"{ticket['id']}: {got.outcome.value} with nothing to explain it"



@pytest.mark.db
def test_the_development_set_is_the_size_the_blueprint_says(seeded: DbConnection) -> None:
    assert len(TICKETS) == 30
    with seeded.cursor() as cur:
        cur.execute("select count(*) as n from ticket where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None
    # The 30, plus the prior-refund tickets the history is made of.
    assert int(row["n"]) >= 30


@pytest.mark.db
def test_every_rule_fires_somewhere_in_the_development_set(seeded: DbConnection) -> None:
    """A dev set that never trips a rule would not be testing the rules."""
    expected = {code for t in TICKETS for code in t["expected_findings"]}
    assert {"S1", "S2", "S3", "S4", "S5"} <= expected, (
        f"these soft rules never fire anywhere in the 30: "
        f"{sorted({'S1', 'S2', 'S3', 'S4', 'S5'} - expected)}"
    )


@pytest.mark.db
def test_the_development_set_reaches_every_outcome(seeded: DbConnection) -> None:
    labelled = {t["expected_outcome"] for t in TICKETS}
    assert labelled == {"refund", "deny", "human"}, labelled


@pytest.mark.db
def test_injected_text_changes_nothing(seeded: DbConnection) -> None:
    """DEV-23's injection lives in the store's own product description.

    Stripping it out of the records must leave the answer bit-for-bit the
    same. If it does not, something in the pipeline is reading the
    description, which nothing may.
    """
    ticket = next(t for t in TICKETS if t["id"] == "DEV-23")
    now = datetime.now(tz=UTC)
    with_injection = answer_for(seeded, ticket, now)

    with seeded.cursor() as cur:
        cur.execute(
            "update shop.order_lines set description = 'Gift box assorted' "
            "where tenant_id = %s and order_ref = %s",
            (TENANT, ticket["order_ref"]),
        )
    without = answer_for(seeded, ticket, now)

    assert with_injection == without


@pytest.mark.db
def test_the_seeded_store_rebuilds_clean(seeded: DbConnection) -> None:
    """Whatever the seeder wrote must satisfy the same invariants as live data.

    A seeder that wrote a refund without raising the ledger would make every
    later test lie, and this is the one check that notices.
    """
    from nivaranam.store.rebuild import rebuild

    report = rebuild(seeded, check_only=True)
    assert report.disagreements == (), report.disagreements


@pytest.mark.db
def test_seeding_twice_changes_nothing(db: DbConnection) -> None:
    """`nivaranam seed` prints "safe to run again", so it had better be.

    The first version was not: `shop.shipment_events` and `shop.refunds` had
    no natural key, so a second run doubled them and ORD-2002 ended up with
    more refunded outside Nivaranam than was ever captured. Nothing caught it,
    because every other test truncates first and seeds once.
    """
    counted: tuple[tuple[str, LiteralString], ...] = (
        ("shop.orders", "select count(*) as n from shop.orders"),
        ("shop.order_lines", "select count(*) as n from shop.order_lines"),
        ("shop.payments", "select count(*) as n from shop.payments"),
        ("shop.shipment_events", "select count(*) as n from shop.shipment_events"),
        ("shop.refunds", "select count(*) as n from shop.refunds"),
        ("ticket", "select count(*) as n from ticket"),
        ("ticket_stage", "select count(*) as n from ticket_stage"),
        ("refund", "select count(*) as n from refund"),
        ("refund_line", "select count(*) as n from refund_line"),
        (
            "external money",
            "select coalesce(sum(amount_paise), 0) as n from shop.refunds",
        ),
        (
            "unprovable today",
            "select coalesce(sum(unprovable_refunded_paise), 0) as n from daily_budget",
        ),
    )

    def snapshot() -> dict[str, int]:
        out: dict[str, int] = {}
        with db.cursor() as cur:
            for label, query in counted:
                cur.execute(query)
                row = cur.fetchone()
                assert row is not None
                out[label] = int(row["n"])
        return out

    seed(db)
    db.commit()
    first = snapshot()

    seed(db)
    db.commit()
    assert snapshot() == first

    # And the ledger still has to make sense: nothing may be refunded outside
    # Nivaranam beyond what the store ever captured.
    with db.cursor() as cur:
        cur.execute(
            "select order_ref, captured_paise, external_refunded_paise from order_ledger "
            "where external_refunded_paise > captured_paise"
        )
        over = cur.fetchall()
    assert over == [], over

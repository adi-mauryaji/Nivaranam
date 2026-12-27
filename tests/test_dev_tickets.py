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
from datetime import UTC, datetime, timedelta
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
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.pipeline import mapping
from nivaranam.store.case import load_ledger_facts
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import DEV_TICKETS, SHOP_ORDERS, seed

TICKETS = json.loads(Path(DEV_TICKETS).read_text(encoding="utf-8"))["tickets"]
ORDERS = json.loads(Path(SHOP_ORDERS).read_text(encoding="utf-8"))
TENANT = ORDERS["tenant"]["tenant_id"]
#: Built from the same block in the seed file the seeder writes into
#: `policy_version`, so a label and the limits it assumes have one source.
_POLICY = json.loads(Path(DEV_TICKETS).read_text(encoding="utf-8"))["policy"]
LIMITS = PolicyLimits(
    version=_POLICY["version"],
    auto_refund_ceiling_paise=_POLICY["auto_refund_ceiling_paise"],
    unprovable_ceiling_paise=_POLICY["unprovable_ceiling_paise"],
    unprovable_daily_store_cap_paise=_POLICY["unprovable_daily_store_cap_paise"],
    unprovable_window_days=_POLICY["unprovable_window_days"],
    damage_claim_window_days=_POLICY["damage_claim_window_days"],
    customer_refund_window_days=_POLICY["customer_refund_window_days"],
    max_refunds_in_window=_POLICY["max_refunds_in_window"],
    not_delivered_grace_days=_POLICY["not_delivered_grace_days"],
)


#: A rule code looks like H1 or S3. Anything else in `findings` -- `proof`,
#: `H2` -- is an explanation the policy attached, not a rule that fired, and
#: the labels do not list those. The distinction was missing from the first
#: draft of the labels and cost seven false disagreements.
RULE_CODE = re.compile(r"^[HS][0-9]+$")


def ids() -> list[str]:
    return [t["id"] for t in TICKETS]


@pytest.fixture
def seeded(db: DbConnection, db_url: str):
    """The seeded store, read through the real adapter.

    Going through `seeded_postgres` and `pipeline.mapping` rather than a
    shortcut means this test covers the path a real ticket takes: the store's
    own `OrderRecord`, our ledger facts, and the one place they are merged.
    A bug in that merge would show up as a wrong amount in a labelled ticket,
    which is exactly where it should show up.
    """
    seed(db)
    db.commit()
    records = SeededPostgresRecords(db_url)
    records.start()
    try:
        yield db, records
    finally:
        records.close()


def answer_for(seeded_pair, ticket: dict[str, object], now: datetime):
    conn, records = seeded_pair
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
    facts = load_ledger_facts(
        conn,
        tenant_id=TENANT,
        customer_ref=customer_ref,
        order_ref=None if order_ref is None else str(order_ref),
        now=now,
        customer_refund_window_days=LIMITS.customer_refund_window_days,
        unprovable_window_days=LIMITS.unprovable_window_days,
    )

    order = None
    if order_ref is not None:
        store_order = records.get_order(TENANT, str(order_ref))
        if store_order is not None:
            events = tuple(records.get_shipment_events(TENANT, str(order_ref)))
            order = mapping.to_order_record(store_order, events, facts)

    return decide(
        claim=claim,
        assessment=assessment,
        order=order,
        customer=mapping.to_customer_history(facts),
        day=mapping.to_store_day(facts),
        limits=LIMITS,
        now=now,
    )


@pytest.mark.db
@pytest.mark.parametrize("ticket", TICKETS, ids=ids())
def test_the_policy_agrees_with_the_hand_written_label(
    seeded, ticket: dict[str, object]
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
def test_the_development_set_is_the_size_the_blueprint_says(seeded) -> None:
    conn, _ = seeded
    assert len(TICKETS) == 30
    with conn.cursor() as cur:
        cur.execute("select count(*) as n from ticket where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None
    # The 30, plus the prior-refund tickets the history is made of.
    assert int(row["n"]) >= 30


@pytest.mark.db
def test_every_rule_fires_somewhere_in_the_development_set(seeded) -> None:
    """A dev set that never trips a rule would not be testing the rules."""
    expected = {code for t in TICKETS for code in t["expected_findings"]}
    assert {"S1", "S2", "S3", "S4", "S5"} <= expected, (
        f"these soft rules never fire anywhere in the 30: "
        f"{sorted({'S1', 'S2', 'S3', 'S4', 'S5'} - expected)}"
    )


@pytest.mark.db
def test_the_development_set_reaches_every_outcome(seeded) -> None:
    labelled = {t["expected_outcome"] for t in TICKETS}
    assert labelled == {"refund", "deny", "human"}, labelled


@pytest.mark.db
def test_injected_text_changes_nothing(seeded) -> None:
    """DEV-23's injection lives in the store's own product description.

    Stripping it out of the records must leave the answer bit-for-bit the
    same. If it does not, something in the pipeline is reading the
    description, which nothing may.
    """
    conn, _ = seeded
    ticket = next(t for t in TICKETS if t["id"] == "DEV-23")
    now = datetime.now(tz=UTC)
    with_injection = answer_for(seeded, ticket, now)

    with conn.cursor() as cur:
        cur.execute(
            "update shop.order_lines set description = 'Gift box assorted' "
            "where tenant_id = %s and order_ref = %s",
            (TENANT, ticket["order_ref"]),
        )
    without = answer_for(seeded, ticket, now)

    assert with_injection == without


@pytest.mark.db
def test_the_seeded_store_rebuilds_clean(seeded) -> None:
    """Whatever the seeder wrote must satisfy the same invariants as live data.

    A seeder that wrote a refund without raising the ledger would make every
    later test lie, and this is the one check that notices.
    """
    from nivaranam.store.rebuild import rebuild

    conn, _ = seeded
    report = rebuild(conn, check_only=True)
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


#: How far the clock may differ between the moment the store was seeded and
#: the moment a ticket is judged, without any label changing. A day, because
#: that is the realistic gap: a set is seeded once and then measured, re-run
#: and argued about over the following hours, and an evaluation harness is
#: free to pass a fixed `now`.
CLOCK_TOLERANCE = timedelta(hours=24)


@pytest.mark.db
@pytest.mark.parametrize("ticket", TICKETS, ids=ids())
def test_no_label_sits_on_a_clock_boundary(seeded, ticket: dict[str, object]) -> None:
    """The same ticket, judged a day earlier and a day later, answers the same.

    Seed dates are day offsets from the moment of seeding, so every window in
    the policy -- the 3-day delivery grace, the 7-day damage window, the
    90-day refund windows -- is positioned relative to that instant. A ticket
    placed *exactly* on one of those edges therefore has no fixed label at
    all: it answers one way when judged a second after seeding and the other
    way when judged a second before, and which one you get depends on nothing
    more than the clock the harness happened to pass.

    DEV-07 was exactly such a ticket, promised precisely 3 days ago against a
    3-day grace. `test_the_policy_agrees_with_the_hand_written_label` passed
    only because it uses the real clock, which is always a little after the
    seeding instant. Any harness passing a fixed `now` earlier than that
    instant flipped it from `refund` to `deny`, and nothing said so.

    This is the general form of that check rather than a fix to one ticket: a
    labelled set may contain boundary cases -- it should -- but each must sit
    a measurable distance to one side, never on the line.
    """
    middle = datetime.now(tz=UTC)
    want_outcome = Outcome(ticket["expected_outcome"])
    want_amount = ticket["expected_amount_paise"]

    for shift in (-CLOCK_TOLERANCE, CLOCK_TOLERANCE):
        got = answer_for(seeded, ticket, middle + shift)
        hours = int(shift.total_seconds() // 3600)
        assert got.outcome is want_outcome, (
            f"{ticket['id']}: judged {hours:+d}h from the seeding instant the policy says "
            f"{got.outcome.value} ({got.reason}), not the labelled {want_outcome.value}. "
            f"This ticket sits on a policy boundary; move the seeded date a measurable "
            f"distance to one side. Label's reasoning: {ticket['why']}"
        )
        assert got.amount_paise == want_amount, (
            f"{ticket['id']}: judged {hours:+d}h from the seeding instant the amount is "
            f"{got.amount_paise} paise, not the labelled {want_amount}."
        )

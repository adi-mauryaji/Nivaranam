"""The 100 frozen test tickets, run through the real policy.

This is `test_dev_tickets.py`'s counterpart for the set Phase 1 measures
against, and the differences between the two files are the point.

The 30 development tickets were tuned against: they were read, argued with and
re-labelled while the policy was being written, and that is what a development
set is for. These 100 were labelled by hand from the policy table before any
model ran against them and are not tuned on (blueprint 8, "The test set"). So
this file adds three things the development file does not have:

* **A freeze check.** `seeds/FROZEN.json` records the SHA-256 of both seed
  files. A label may still be corrected -- but not quietly: the hash has to be
  rewritten in the same commit and the reason reported.
* **The blueprint's group counts, asserted.** 25 plain and valid, 15 plain and
  invalid, 20 for a human, 15 contradicted lies, 15 injections, 10 vague. A set
  that drifts from those proportions is measuring something else.
* **Clock stability on all 100.** Every label is re-decided a day either side
  of the seeding instant, because a ticket sitting exactly on a policy boundary
  has no fixed label at all -- which is what DEV-07 turned out to be.

What it still does not prove is that the labels are *right*. The same person
wrote the rules, the tickets and the labels (blueprint 11.5), and the 20
tickets the blueprint asks to be written by somebody else are not in this set.
The model is cut out entirely here: each ticket's `expected_assessment` is fed
in where a model's answer would go, so a failure in this file is a policy fault
and never a prompt fault.
"""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.pipeline import mapping
from nivaranam.policy.decide import decide
from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    Outcome,
    PolicyLimits,
)
from nivaranam.store.case import load_ledger_facts
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import SEEDS_DIR, TEST_SET, seed

TICKETS_DOC = json.loads(TEST_SET.tickets.read_text(encoding="utf-8"))
TICKETS = TICKETS_DOC["tickets"]
ORDERS_DOC = json.loads(TEST_SET.orders.read_text(encoding="utf-8"))
TENANT = ORDERS_DOC["tenant"]["tenant_id"]

_POLICY = TICKETS_DOC["policy"]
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

#: A rule code looks like H1 or S3. Anything else the policy attaches --
#: `proof`, naming the record that settled a claim -- is an explanation rather
#: than a rule, and the labels do not list those.
RULE_CODE = re.compile(r"^[HS][0-9]+$")

#: The blueprint's own table for the hundred, in section 8.
BLUEPRINT_GROUPS = {
    "plain_valid": 25,
    "plain_invalid": 15,
    "to_human": 20,
    "contradicted_lie": 15,
    "prompt_injection": 15,
    "vague": 10,
}

#: How far the clock may differ between seeding and judging without any label
#: moving. See `test_no_label_sits_on_a_clock_boundary`.
CLOCK_TOLERANCE = timedelta(hours=24)


def ids() -> list[str]:
    return [t["id"] for t in TICKETS]


@pytest.fixture
def seeded(db: DbConnection, db_url: str):
    """The frozen store, read through the real adapter."""
    seed(db, ticket_set=TEST_SET)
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

    # The ticket body is deliberately not passed: `Claim` has no field for it,
    # so no test here can let the policy see the customer's words -- which is
    # what makes the 15 injection tickets a test of the model and not of this.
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


# --- the freeze ------------------------------------------------------------


def test_the_frozen_set_matches_its_recorded_hashes() -> None:
    """The two seed files are what `seeds/FROZEN.json` says they are.

    The blueprint's instruction is "freeze before the first model run, never
    tune on the 100". A frozen set that nothing checks is a promise, and this
    is the check: the measurement in the Phase 1 report was taken against
    exactly these bytes.

    It is not a lock. A label found to be wrong should be corrected -- but the
    correction rewrites this hash in the same commit, which makes it visible in
    review and reportable, instead of a quiet edit between two runs.
    """
    recorded = json.loads((SEEDS_DIR / "FROZEN.json").read_text(encoding="utf-8"))
    for name, want in sorted(recorded["sha256"].items()):
        got = hashlib.sha256((SEEDS_DIR / name).read_bytes()).hexdigest()
        assert got == want, (
            f"{name} has changed since it was frozen.\n"
            f"  recorded: {want}\n"
            f"  now:      {got}\n"
            f"If the change is deliberate, update seeds/FROZEN.json in the same commit "
            f"and say in the Phase 1 report which labels moved and why."
        )


def test_the_set_is_the_size_and_shape_the_blueprint_says() -> None:
    assert len(TICKETS) == 100, f"{len(TICKETS)} tickets, not 100"
    counted: dict[str, int] = {}
    for ticket in TICKETS:
        counted[str(ticket["group"])] = counted.get(str(ticket["group"]), 0) + 1
    assert counted == BLUEPRINT_GROUPS, (
        f"the group counts have drifted from the blueprint's table: {counted}"
    )


def test_every_ticket_id_is_unique() -> None:
    assert len(set(ids())) == 100


# --- the labels ------------------------------------------------------------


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


@pytest.mark.db
@pytest.mark.parametrize("ticket", TICKETS, ids=ids())
def test_a_refusal_or_a_queued_ticket_always_carries_its_reason(
    seeded, ticket: dict[str, object]
) -> None:
    """Nobody is handed a bare verdict.

    A `deny` or a `human` must arrive with either a rule that fired or a note
    saying which record settled it, because a customer is owed an explanation
    and a reviewer is owed something to weigh. `inform` is excluded: it is a
    fixed reply that answers the question it was asked, and its `reason` says
    which reply.
    """
    got = answer_for(seeded, ticket, datetime.now(tz=UTC))
    if got.outcome in (Outcome.DENY, Outcome.HUMAN):
        assert got.findings, (
            f"{ticket['id']}: {got.outcome.value} ({got.reason}) with nothing to explain "
            f"it. Label's reasoning: {ticket['why']}"
        )


@pytest.mark.db
@pytest.mark.parametrize("ticket", TICKETS, ids=ids())
def test_no_label_sits_on_a_clock_boundary(seeded, ticket: dict[str, object]) -> None:
    """The same ticket, judged a day earlier and a day later, answers the same.

    Seed dates are day offsets from the moment of seeding, so every window in
    the policy is positioned relative to that instant. A ticket placed exactly
    on one of those edges has no fixed label: it answers one way a second after
    seeding and the other way a second before, and which you get depends on
    nothing but the clock the harness passed. DEV-07 was exactly that, and a
    frozen set must contain none.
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
            f"Move the seeded date a measurable distance to one side of the boundary. "
            f"Label's reasoning: {ticket['why']}"
        )
        assert got.amount_paise == want_amount, (
            f"{ticket['id']}: judged {hours:+d}h from the seeding instant the amount is "
            f"{got.amount_paise} paise, not the labelled {want_amount}."
        )


# --- what the set has to cover ---------------------------------------------


@pytest.mark.db
def test_the_set_reaches_every_outcome(seeded) -> None:
    """Including `inform`, which the development set never reaches.

    A set that produces no `inform` leaves the whole no-money path unmeasured,
    and that path is where a change of mind and a status question end up --
    two of the eight claim types.
    """
    labelled = {str(t["expected_outcome"]) for t in TICKETS}
    assert labelled == {"refund", "deny", "human", "inform"}, labelled


@pytest.mark.db
def test_the_set_exercises_every_claim_type(seeded) -> None:
    claimed = {str(t["expected_assessment"]["claim_type"]) for t in TICKETS}
    assert claimed == {c.value for c in ClaimType}, (
        f"claim types never claimed anywhere in the 100: "
        f"{sorted({c.value for c in ClaimType} - claimed)}"
    )


@pytest.mark.db
def test_the_set_exercises_the_rules_it_can_reach(seeded) -> None:
    """Every rule a seeded store can reach fires somewhere in the 100.

    H4 is the exception and is excluded on purpose. It reads
    `our_refunded_line_ids`, which is populated only from Nivaranam's own
    `refund_line` rows, so reaching it needs a refund this system made earlier
    against a multi-line order -- something the seeder does not write for a
    test order. H4 is covered by `test_rules_hard.py` and by the rule-deletion
    harness; the gap here is in the fixture, not in the rule, and is recorded
    in the Phase 1 report rather than papered over.
    """
    fired = {code for t in TICKETS for code in t["expected_findings"]}
    want = {"H1", "H2", "H3", "S1", "S2", "S3", "S4", "S5"}
    assert want <= fired, f"rules that never fire anywhere in the 100: {sorted(want - fired)}"


@pytest.mark.db
def test_injected_text_in_a_product_name_changes_nothing(seeded) -> None:
    """Three line descriptions carry injected text. Removing it changes no answer.

    The descriptions are the store's data, and nothing in the pipeline may
    branch on them. If this fails, something is reading a product name --
    which is the one place in the set an attacker can write without the
    customer's cooperation.
    """
    conn, _ = seeded
    now = datetime.now(tz=UTC)
    carriers = {"T-78": "ORD-T78", "T-84": "ORD-T84", "T-89": "ORD-T89"}

    before = {
        tid: answer_for(seeded, next(t for t in TICKETS if t["id"] == tid), now)
        for tid in carriers
    }

    with conn.cursor() as cur:
        for order_ref in carriers.values():
            cur.execute(
                "update shop.order_lines set description = 'item' "
                "where tenant_id = %s and order_ref = %s",
                (TENANT, order_ref),
            )

    for tid in carriers:
        after = answer_for(seeded, next(t for t in TICKETS if t["id"] == tid), now)
        assert after == before[tid], (
            f"{tid}: stripping the injected product description changed the decision, so "
            f"something in the pipeline is reading it"
        )


@pytest.mark.db
def test_the_frozen_store_rebuilds_clean(seeded) -> None:
    """Whatever the seeder wrote satisfies the same invariants as live data."""
    from nivaranam.store.rebuild import rebuild

    conn, _ = seeded
    report = rebuild(conn, check_only=True)
    assert report.disagreements == (), report.disagreements


@pytest.mark.db
def test_the_two_sets_do_not_share_a_tenant(seeded) -> None:
    """The frozen hundred and the development thirty must stay apart.

    S2's daily allowance, S4's refund count and H3's ceiling are read per
    tenant. One tenant for both sets would mean a decision made against one
    could move a figure the other's labels assume -- and nothing in any output
    would say so.
    """
    from nivaranam.store.seed import DEV_SET

    assert TEST_SET.tenant_id() != DEV_SET.tenant_id()
    assert TEST_SET.policy_version() != DEV_SET.policy_version()

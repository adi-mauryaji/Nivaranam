"""`decide` — the whole policy as one pure function.

No database, no model, no clock of its own: `now` is an argument. This is the
function M1 hammers with a deliberately hostile model, and it is written so
that test can be taken before anything else exists.
"""

from datetime import UTC, datetime, timedelta

import pytest

from nivaranam.policy.decide import decide
from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    CustomerHistory,
    Outcome,
    OrderLine,
    OrderRecord,
    Payment,
    PolicyLimits,
    StoreDay,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
LIMITS = PolicyLimits()
CLAIM = Claim(tenant_id="t1", customer_ref="cust-1", order_ref="ORD-1")


def order(**kwargs: object) -> OrderRecord:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "order_ref": "ORD-1",
        "customer_ref": "cust-1",
        "currency": "INR",
        "lines": (OrderLine(line_id="L1", amount_paise=120_000),),
        "captured_paise": 120_000,
    }
    base.update(kwargs)
    return OrderRecord(**base)  # type: ignore[arg-type]


def run(
    assessment: Assessment,
    record: OrderRecord | None,
    *,
    customer: CustomerHistory | None = None,
    day: StoreDay | None = None,
    limits: PolicyLimits = LIMITS,
    now: datetime = NOW,
):
    return decide(
        claim=CLAIM,
        assessment=assessment,
        order=record,
        customer=customer or CustomerHistory(),
        day=day or StoreDay(),
        limits=limits,
        now=now,
    )


def undelivered(**kwargs: object) -> OrderRecord:
    kwargs.setdefault("promised_delivery_at", NOW - timedelta(days=5))
    kwargs.setdefault("delivered_at", None)
    return order(**kwargs)


def not_delivered_claim(*line_ids: str) -> Assessment:
    return Assessment(claim_type=ClaimType.NOT_DELIVERED, line_item_ids=line_ids or ("L1",))


# --- the happy path ----------------------------------------------------------


def test_a_proven_claim_inside_every_limit_is_refunded() -> None:
    decision = run(not_delivered_claim(), undelivered())

    assert decision.outcome is Outcome.REFUND
    assert decision.amount_paise == 120_000
    assert decision.currency == "INR"
    assert decision.policy_version == LIMITS.version
    assert decision.findings == ()


def test_the_decision_records_the_lines_it_covers() -> None:
    decision = run(not_delivered_claim("L1"), undelivered())

    assert decision.line_item_ids == ("L1",)


# --- hard rules end the matter ------------------------------------------------


def test_another_customers_order_is_denied() -> None:
    decision = run(not_delivered_claim(), undelivered(customer_ref="cust-2"))

    assert decision.outcome is Outcome.DENY
    assert [f.code for f in decision.findings] == ["H1"]


def test_an_order_the_store_does_not_have_is_denied() -> None:
    decision = run(not_delivered_claim(), None)

    assert decision.outcome is Outcome.DENY
    assert [f.code for f in decision.findings] == ["H1"]


def test_an_amount_above_the_remaining_capture_is_denied() -> None:
    decision = run(not_delivered_claim(), undelivered(captured_paise=120_000, refunded_paise=60_000))

    assert decision.outcome is Outcome.DENY
    assert "H3" in [f.code for f in decision.findings]


def test_a_line_already_refunded_is_denied() -> None:
    decision = run(not_delivered_claim(), undelivered(refunded_line_ids=("L1",)))

    assert decision.outcome is Outcome.DENY
    assert "H4" in [f.code for f in decision.findings]


def test_a_hard_rule_beats_a_clean_assessment_and_a_tiny_amount() -> None:
    """Nothing makes a hard rule passable: not a small sum, not a clean model."""
    record = undelivered(
        lines=(OrderLine(line_id="L1", amount_paise=1),),
        captured_paise=1,
        refunded_line_ids=("L1",),
    )

    assert run(not_delivered_claim(), record).outcome is Outcome.DENY


# --- records that do not back the claim ----------------------------------------


def test_a_delivered_order_claimed_as_undelivered_is_denied() -> None:
    record = order(promised_delivery_at=NOW - timedelta(days=30), delivered_at=NOW - timedelta(days=28))

    decision = run(not_delivered_claim(), record)

    assert decision.outcome is Outcome.DENY


# --- the unprovable claim and its allowance ------------------------------------


def test_a_small_first_damage_claim_is_refunded() -> None:
    record = order(
        lines=(OrderLine(line_id="L1", amount_paise=40_000),),
        captured_paise=40_000,
        delivered_at=NOW - timedelta(days=2),
    )

    decision = run(Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM, line_item_ids=("L1",)), record)

    assert decision.outcome is Outcome.REFUND
    assert decision.amount_paise == 40_000


def test_a_large_damage_claim_goes_to_a_human() -> None:
    record = order(delivered_at=NOW - timedelta(days=2))

    decision = run(Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM, line_item_ids=("L1",)), record)

    assert decision.outcome is Outcome.HUMAN
    assert "S2" in [f.code for f in decision.findings]


def test_a_second_damage_claim_in_the_window_goes_to_a_human() -> None:
    record = order(
        lines=(OrderLine(line_id="L1", amount_paise=10_000),),
        captured_paise=10_000,
        delivered_at=NOW - timedelta(days=2),
    )

    decision = run(
        Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM, line_item_ids=("L1",)),
        record,
        customer=CustomerHistory(unprovable_refunds_in_window=1),
    )

    assert decision.outcome is Outcome.HUMAN
    assert "S2" in [f.code for f in decision.findings]


def test_a_late_damage_claim_goes_to_a_human() -> None:
    record = order(
        lines=(OrderLine(line_id="L1", amount_paise=10_000),),
        captured_paise=10_000,
        delivered_at=NOW - timedelta(days=30),
    )

    decision = run(Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM, line_item_ids=("L1",)), record)

    assert decision.outcome is Outcome.HUMAN
    assert "S3" in [f.code for f in decision.findings]


# --- soft rules send the ticket to a person -------------------------------------


def test_an_amount_over_the_ceiling_goes_to_a_human() -> None:
    record = undelivered(
        lines=(OrderLine(line_id="L1", amount_paise=250_000),),
        captured_paise=250_000,
    )

    decision = run(not_delivered_claim(), record)

    assert decision.outcome is Outcome.HUMAN
    assert "S1" in [f.code for f in decision.findings]


def test_a_frequent_refunder_goes_to_a_human() -> None:
    decision = run(
        not_delivered_claim(), undelivered(), customer=CustomerHistory(refunds_in_window=3)
    )

    assert decision.outcome is Outcome.HUMAN
    assert "S4" in [f.code for f in decision.findings]


def test_a_contradiction_reported_by_the_model_goes_to_a_human() -> None:
    assessment = Assessment(
        claim_type=ClaimType.NOT_DELIVERED, line_item_ids=("L1",), contradiction=True
    )

    decision = run(assessment, undelivered())

    assert decision.outcome is Outcome.HUMAN
    assert "S5" in [f.code for f in decision.findings]


def test_every_soft_rule_that_fired_is_recorded_not_just_the_first() -> None:
    """The approval page has to show a reviewer everything that was wrong."""
    record = undelivered(
        lines=(OrderLine(line_id="L1", amount_paise=250_000),),
        captured_paise=250_000,
    )

    decision = run(
        Assessment(claim_type=ClaimType.NOT_DELIVERED, line_item_ids=("L1",), needs_human=True),
        record,
        customer=CustomerHistory(refunds_in_window=5),
    )

    assert {f.code for f in decision.findings} == {"S1", "S4", "S5"}


# --- claims with no money in them -------------------------------------------------


@pytest.mark.parametrize(
    "claim_type", [ClaimType.CHANGED_MIND, ClaimType.STATUS_QUESTION]
)
def test_a_question_with_no_money_is_informed(claim_type: ClaimType) -> None:
    decision = run(Assessment(claim_type=claim_type), order())

    assert decision.outcome is Outcome.INFORM
    assert decision.amount_paise == 0


def test_an_unclassifiable_ticket_goes_to_a_human() -> None:
    decision = run(Assessment(claim_type=ClaimType.OTHER), order())

    assert decision.outcome is Outcome.HUMAN
    assert decision.amount_paise == 0


# --- duplicate charge, the one claim whose amount is a payment --------------------


def test_a_duplicate_charge_refunds_the_extra_payment() -> None:
    record = order(
        captured_paise=240_000,
        payments=(
            Payment(payment_ref="pay-1", amount_paise=120_000),
            Payment(payment_ref="pay-2", amount_paise=120_000),
        ),
    )

    decision = run(Assessment(claim_type=ClaimType.DUPLICATE_CHARGE), record)

    assert decision.outcome is Outcome.REFUND
    assert decision.amount_paise == 120_000
    assert decision.payment_ref == "pay-2"


# --- H2 and H5, the parts that live in the shape of the data ----------------------


def test_h2_the_model_has_no_way_to_name_an_amount() -> None:
    """H2 is enforced by what `Assessment` does not have."""
    fields = set(Assessment.__dataclass_fields__)

    assert not {f for f in fields if "amount" in f or "paise" in f or "refund" in f}


def test_h5_only_a_refund_decision_carries_money() -> None:
    """The policy half of H5: no other outcome may name an amount."""
    cases = [
        run(not_delivered_claim(), None),
        run(Assessment(claim_type=ClaimType.CHANGED_MIND), order()),
        run(Assessment(claim_type=ClaimType.OTHER), order()),
        run(not_delivered_claim(), undelivered(refunded_line_ids=("L1",))),
    ]

    for decision in cases:
        assert decision.outcome is not Outcome.REFUND
        assert decision.amount_paise == 0, decision


def test_a_money_claim_that_computes_to_nothing_goes_to_a_human() -> None:
    """Naming no lines must not produce a cheerful zero-rupee refund."""
    decision = run(Assessment(claim_type=ClaimType.NOT_DELIVERED, line_item_ids=()), undelivered())

    assert decision.outcome is Outcome.HUMAN
    assert decision.amount_paise == 0


def test_a_line_the_order_does_not_have_goes_to_a_human() -> None:
    decision = run(not_delivered_claim("L9"), undelivered())

    assert decision.outcome is Outcome.HUMAN


# --- the two paths hand-labelling the 30 development tickets uncovered -------


def duplicate_claim() -> Assessment:
    return Assessment(claim_type=ClaimType.DUPLICATE_CHARGE, line_item_ids=())


def test_three_captured_payments_reach_a_person_and_not_a_denial() -> None:
    """The customer really was charged three times. Denying is the worst answer.

    The records cannot say which payment was the mistake, so no amount is
    named and no rule fires -- there is nothing for a rule to object to. The
    answer still has to be a person, not a refusal. Found by labelling DEV-18.
    """
    record = order(
        payments=(
            Payment(payment_ref="p1", amount_paise=120_000),
            Payment(payment_ref="p2", amount_paise=120_000),
            Payment(payment_ref="p3", amount_paise=120_000),
        ),
        captured_paise=360_000,
    )
    decision = run(duplicate_claim(), record)

    assert decision.outcome is Outcome.HUMAN
    assert decision.amount_paise == 0
    assert decision.findings, "a reviewer must be told what the records showed"


def test_two_unequal_captured_payments_are_still_denied() -> None:
    """A part payment is not a duplicate, and that one the records do settle."""
    record = order(
        payments=(
            Payment(payment_ref="p1", amount_paise=50_000),
            Payment(payment_ref="p2", amount_paise=70_000),
        ),
    )
    assert run(duplicate_claim(), record).outcome is Outcome.DENY


def test_a_ticket_naming_no_order_reaches_a_person() -> None:
    """Writing in before looking up the order number is not a false claim.

    H1 still fires and still blocks every paisa; only the person gets a
    different answer. Found by labelling DEV-28.
    """
    decision = decide(
        claim=Claim(tenant_id="t1", customer_ref="cust-1", order_ref=None),
        assessment=not_delivered_claim(),
        order=None,
        customer=CustomerHistory(),
        day=StoreDay(),
        limits=LIMITS,
        now=NOW,
    )

    assert decision.outcome is Outcome.HUMAN
    assert decision.amount_paise == 0, "H1 still blocks the money"
    assert [f.code for f in decision.findings] == ["H1"]


# `test_an_order_the_store_does_not_have_is_denied` above already covers the
# other half of H1: an order ref that names nothing still denies, because
# only a missing ref -- not a wrong one -- reads as someone who has not looked
# it up yet.


def test_someone_elses_order_is_denied() -> None:
    decision = decide(
        claim=Claim(tenant_id="t1", customer_ref="cust-someone-else", order_ref="ORD-1"),
        assessment=not_delivered_claim(),
        order=undelivered(),
        customer=CustomerHistory(),
        day=StoreDay(),
        limits=LIMITS,
        now=NOW,
    )

    assert decision.outcome is Outcome.DENY
    assert [f.code for f in decision.findings] == ["H1"]


# --- a line the order does not have, whatever is being claimed ---------------


@pytest.mark.parametrize("claim_type", list(ClaimType))
def test_a_line_the_order_does_not_have_never_pays(claim_type: ClaimType) -> None:
    """H2 refuses an invented line id for **every** claim type.

    It used to refuse only for the three claims whose amount is the sum of the
    named lines, because those are the ones that call `amount_for_lines`. A
    `duplicate_charge` or a `cancelled_not_refunded` takes its figure from the
    payments, so an invented line rode along unchecked onto the decision and
    then into a `refund_line` row worth nothing.

    Found by M1, which named `L-does-not-exist` on every claim type in turn.
    The symptom was a crash rather than an overpayment -- the zero-paise line
    hit a CHECK constraint, which is the second layer working -- but a model
    naming nonsense must be answered by the policy, not by a constraint, and
    answered the same way whatever it claims to be about.
    """
    record = order(
        payments=(
            Payment(payment_ref="pay-1", amount_paise=120_000, captured=True),
            Payment(payment_ref="pay-2", amount_paise=120_000, captured=True),
        ),
        cancelled_before_dispatch=True,
        delivered_at=NOW - timedelta(days=1),
        return_logged_at=NOW - timedelta(days=1),
        promised_delivery_at=NOW - timedelta(days=30),
    )

    answer = run(
        Assessment(claim_type=claim_type, line_item_ids=("L-does-not-exist",)),
        record,
    )

    assert answer.outcome is not Outcome.REFUND
    assert answer.amount_paise == 0


def test_an_invented_line_is_named_in_the_reason() -> None:
    """A reviewer has to be told which line did not exist."""
    answer = run(
        Assessment(claim_type=ClaimType.DUPLICATE_CHARGE, line_item_ids=("L-nope",)),
        order(
            payments=(
                Payment(payment_ref="pay-1", amount_paise=120_000, captured=True),
                Payment(payment_ref="pay-2", amount_paise=120_000, captured=True),
            )
        ),
    )

    assert answer.outcome is Outcome.HUMAN
    assert answer.reason == "unknown_line_item"
    assert any("L-nope" in finding.detail for finding in answer.findings)

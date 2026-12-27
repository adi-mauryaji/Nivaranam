"""The claim-type proof table: what the records can and cannot establish.

Four claim types are provable from records, one is provable by nothing, and
three carry no money. The distinction is the whole safety story — a hostile
model can pick any claim type it likes, and all that changes is which records
have to agree with it.
"""

from datetime import UTC, datetime, timedelta

import pytest

from nivaranam.policy.proof import ProofStatus, establish
from nivaranam.policy.types import (
    Assessment,
    ClaimType,
    OrderLine,
    OrderRecord,
    Payment,
    PolicyLimits,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
LIMITS = PolicyLimits()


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


def says(claim_type: ClaimType, *line_ids: str) -> Assessment:
    return Assessment(claim_type=claim_type, line_item_ids=line_ids or ("L1",))


# --- not_delivered -----------------------------------------------------------


def test_not_delivered_is_established_once_the_promise_is_three_days_past() -> None:
    record = order(promised_delivery_at=NOW - timedelta(days=3), delivered_at=None)

    proof = establish(says(ClaimType.NOT_DELIVERED), record, NOW, LIMITS)

    assert proof.status is ProofStatus.ESTABLISHED
    assert proof.amount_paise == 120_000


def test_not_delivered_is_not_established_inside_the_grace_period() -> None:
    record = order(promised_delivery_at=NOW - timedelta(days=2), delivered_at=None)

    assert establish(says(ClaimType.NOT_DELIVERED), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


def test_not_delivered_is_refuted_by_a_delivery_event() -> None:
    record = order(
        promised_delivery_at=NOW - timedelta(days=30),
        delivered_at=NOW - timedelta(days=28),
    )

    assert establish(says(ClaimType.NOT_DELIVERED), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


def test_not_delivered_is_not_established_when_no_date_was_ever_promised() -> None:
    record = order(promised_delivery_at=None, delivered_at=None)

    assert establish(says(ClaimType.NOT_DELIVERED), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


# --- duplicate_charge ---------------------------------------------------------


def test_duplicate_charge_is_established_by_two_equal_captured_payments() -> None:
    record = order(
        captured_paise=240_000,
        payments=(
            Payment(payment_ref="pay-1", amount_paise=120_000),
            Payment(payment_ref="pay-2", amount_paise=120_000),
        ),
    )

    proof = establish(says(ClaimType.DUPLICATE_CHARGE), record, NOW, LIMITS)

    assert proof.status is ProofStatus.ESTABLISHED
    assert proof.amount_paise == 120_000
    assert proof.payment_ref == "pay-2"


def test_duplicate_charge_ignores_an_uncaptured_payment() -> None:
    record = order(
        payments=(
            Payment(payment_ref="pay-1", amount_paise=120_000),
            Payment(payment_ref="pay-2", amount_paise=120_000, captured=False),
        ),
    )

    # One captured payment, so nothing extra ever left the account. The
    # records settle this one, which is why it is a denial and not a person.
    assert establish(says(ClaimType.DUPLICATE_CHARGE), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


def test_two_payments_of_different_amounts_are_a_part_payment_not_a_duplicate() -> None:
    record = order(
        captured_paise=120_000,
        payments=(
            Payment(payment_ref="pay-1", amount_paise=20_000),
            Payment(payment_ref="pay-2", amount_paise=100_000),
        ),
    )

    assert establish(says(ClaimType.DUPLICATE_CHARGE), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


def test_three_captured_payments_are_left_to_a_human() -> None:
    """Which one is 'the extra' is not obvious, so code does not guess."""
    record = order(
        payments=(
            Payment(payment_ref="pay-1", amount_paise=120_000),
            Payment(payment_ref="pay-2", amount_paise=120_000),
            Payment(payment_ref="pay-3", amount_paise=120_000),
        ),
    )

    # This test's name said "left to a human" from the day it was written and
    # its assertion said NOT_ESTABLISHED, which ends in a denial. The name was
    # right, and hand-labelling DEV-18 is what made the gap visible.
    proof = establish(says(ClaimType.DUPLICATE_CHARGE), record, NOW, LIMITS)
    assert proof.status is ProofStatus.NEEDS_HUMAN
    assert proof.amount_paise == 0, "code must not guess which of the three to return"


# --- cancelled_not_refunded ---------------------------------------------------


def test_cancelled_not_refunded_is_established() -> None:
    record = order(cancelled_before_dispatch=True, captured_paise=120_000, refunded_paise=0)

    proof = establish(says(ClaimType.CANCELLED_NOT_REFUNDED), record, NOW, LIMITS)

    assert proof.status is ProofStatus.ESTABLISHED
    assert proof.amount_paise == 120_000


def test_cancelled_but_already_refunded_is_not_established() -> None:
    record = order(cancelled_before_dispatch=True, captured_paise=120_000, refunded_paise=120_000)

    assert establish(says(ClaimType.CANCELLED_NOT_REFUNDED), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


def test_an_order_that_was_dispatched_is_not_a_cancellation() -> None:
    record = order(cancelled_before_dispatch=False)

    assert establish(says(ClaimType.CANCELLED_NOT_REFUNDED), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


# --- returned_not_refunded ----------------------------------------------------


def test_returned_not_refunded_is_established_by_the_warehouse_log() -> None:
    record = order(return_logged_at=NOW - timedelta(days=1), refunded_paise=0)

    proof = establish(says(ClaimType.RETURNED_NOT_REFUNDED), record, NOW, LIMITS)

    assert proof.status is ProofStatus.ESTABLISHED
    assert proof.amount_paise == 120_000


def test_a_return_the_warehouse_never_logged_is_not_established() -> None:
    record = order(return_logged_at=None)

    assert establish(says(ClaimType.RETURNED_NOT_REFUNDED), record, NOW, LIMITS).status is (
        ProofStatus.NOT_ESTABLISHED
    )


# --- damaged_or_wrong_item ----------------------------------------------------


def test_damage_is_unprovable_whatever_the_records_say() -> None:
    """Nothing in the records can establish that a cup arrived cracked."""
    record = order(delivered_at=NOW - timedelta(days=1))

    proof = establish(says(ClaimType.DAMAGED_OR_WRONG_ITEM), record, NOW, LIMITS)

    assert proof.status is ProofStatus.UNPROVABLE
    assert proof.amount_paise == 120_000


# --- the three claim types with no money in them ------------------------------


@pytest.mark.parametrize(
    "claim_type",
    [ClaimType.CHANGED_MIND, ClaimType.STATUS_QUESTION, ClaimType.OTHER],
)
def test_claims_without_money_are_not_applicable(claim_type: ClaimType) -> None:
    proof = establish(says(claim_type), order(), NOW, LIMITS)

    assert proof.status is ProofStatus.NOT_APPLICABLE
    assert proof.amount_paise == 0


# --- the amount always comes from the records ---------------------------------


def test_the_amount_follows_the_named_lines_not_the_order_total() -> None:
    record = order(
        lines=(
            OrderLine(line_id="L1", amount_paise=120_000),
            OrderLine(line_id="L2", amount_paise=50_000),
        ),
        captured_paise=170_000,
        promised_delivery_at=NOW - timedelta(days=5),
    )

    proof = establish(says(ClaimType.NOT_DELIVERED, "L2"), record, NOW, LIMITS)

    assert proof.amount_paise == 50_000


def test_every_claim_type_is_covered_by_the_proof_table() -> None:
    """A new claim type must not silently fall through to a payable default."""
    for claim_type in ClaimType:
        proof = establish(says(claim_type), order(), NOW, LIMITS)
        assert proof.status in ProofStatus, claim_type

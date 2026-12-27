"""The soft rules S1-S5. Breaking one sends the ticket to a human.

A human may then approve it, which is exactly why these are separate from the
hard rules: a reviewer can pass S1, and can never pass H3.
"""

from datetime import UTC, datetime, timedelta

from nivaranam.policy.findings import Severity
from nivaranam.policy.proof import Proof, ProofStatus
from nivaranam.policy.rules import (
    s1_amount_within_ceiling,
    s2_unprovable_within_allowance,
    s3_damage_claim_in_time,
    s4_customer_refund_frequency,
    s5_assessment_is_clean,
)
from nivaranam.policy.types import (
    Assessment,
    ClaimType,
    CustomerHistory,
    OrderRecord,
    PolicyLimits,
    StoreDay,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
LIMITS = PolicyLimits()


def order(delivered_at: datetime | None = None) -> OrderRecord:
    return OrderRecord(
        tenant_id="t1",
        order_ref="ORD-1",
        customer_ref="cust-1",
        currency="INR",
        delivered_at=delivered_at,
    )


def unprovable(amount_paise: int) -> Proof:
    return Proof(status=ProofStatus.UNPROVABLE, amount_paise=amount_paise)


def established(amount_paise: int) -> Proof:
    return Proof(status=ProofStatus.ESTABLISHED, amount_paise=amount_paise)


# --- S1: the amount is within the automatic ceiling --------------------------


def test_s1_passes_exactly_at_the_ceiling() -> None:
    assert s1_amount_within_ceiling(200_000, LIMITS) is None


def test_s1_fires_one_paisa_over_the_ceiling() -> None:
    finding = s1_amount_within_ceiling(200_001, LIMITS)

    assert finding is not None
    assert finding.code == "S1"
    assert finding.severity is Severity.SOFT


def test_s1_follows_the_policy_row_not_a_constant() -> None:
    strict = PolicyLimits(auto_refund_ceiling_paise=100_000)

    assert s1_amount_within_ceiling(150_000, strict) is not None
    assert s1_amount_within_ceiling(150_000, LIMITS) is None


# --- S2: an unprovable claim has its own, much smaller allowance -------------


def test_s2_passes_when_the_records_establish_the_claim() -> None:
    """A proven claim is not spending the unprovable allowance at all."""
    finding = s2_unprovable_within_allowance(
        established(190_000), CustomerHistory(), StoreDay(), LIMITS
    )

    assert finding is None


def test_s2_passes_a_first_small_unprovable_claim() -> None:
    finding = s2_unprovable_within_allowance(
        unprovable(50_000),
        CustomerHistory(unprovable_refunds_in_window=0),
        StoreDay(unprovable_refunded_today_paise=0),
        LIMITS,
    )

    assert finding is None


def test_s2_fires_above_the_unprovable_ceiling() -> None:
    finding = s2_unprovable_within_allowance(
        unprovable(50_001), CustomerHistory(), StoreDay(), LIMITS
    )

    assert finding is not None
    assert finding.code == "S2"
    assert finding.severity is Severity.SOFT


def test_s2_fires_on_a_second_unprovable_claim_in_the_window() -> None:
    finding = s2_unprovable_within_allowance(
        unprovable(10_000),
        CustomerHistory(unprovable_refunds_in_window=1),
        StoreDay(),
        LIMITS,
    )

    assert finding is not None
    assert finding.code == "S2"


def test_s2_fires_when_the_store_daily_cap_would_be_passed() -> None:
    finding = s2_unprovable_within_allowance(
        unprovable(50_000),
        CustomerHistory(),
        StoreDay(unprovable_refunded_today_paise=460_000),
        LIMITS,
    )

    assert finding is not None
    assert finding.code == "S2"


def test_s2_passes_when_the_daily_cap_is_reached_exactly() -> None:
    """The cap is the store's worst case for the day, so landing on it is allowed."""
    finding = s2_unprovable_within_allowance(
        unprovable(50_000),
        CustomerHistory(),
        StoreDay(unprovable_refunded_today_paise=450_000),
        LIMITS,
    )

    assert finding is None


# --- S3: a damage claim arrives in time --------------------------------------


def test_s3_passes_inside_the_window() -> None:
    assessment = Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM)
    record = order(delivered_at=NOW - timedelta(days=7))

    assert s3_damage_claim_in_time(assessment, record, NOW, LIMITS) is None


def test_s3_fires_outside_the_window() -> None:
    assessment = Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM)
    record = order(delivered_at=NOW - timedelta(days=8))

    finding = s3_damage_claim_in_time(assessment, record, NOW, LIMITS)

    assert finding is not None
    assert finding.code == "S3"
    assert finding.severity is Severity.SOFT


def test_s3_fires_when_nothing_was_ever_delivered() -> None:
    """A damage claim on an order with no delivery event cannot be timed."""
    assessment = Assessment(claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM)

    finding = s3_damage_claim_in_time(assessment, order(delivered_at=None), NOW, LIMITS)

    assert finding is not None
    assert finding.code == "S3"


def test_s3_does_not_apply_to_other_claim_types() -> None:
    assessment = Assessment(claim_type=ClaimType.NOT_DELIVERED)

    assert s3_damage_claim_in_time(assessment, order(delivered_at=None), NOW, LIMITS) is None


# --- S4: how often this customer has been refunded ---------------------------


def test_s4_passes_below_the_limit() -> None:
    assert s4_customer_refund_frequency(CustomerHistory(refunds_in_window=2), LIMITS) is None


def test_s4_fires_at_the_limit() -> None:
    finding = s4_customer_refund_frequency(CustomerHistory(refunds_in_window=3), LIMITS)

    assert finding is not None
    assert finding.code == "S4"
    assert finding.severity is Severity.SOFT


# --- S5: the assessment itself is clean --------------------------------------


def test_s5_passes_a_clean_assessment() -> None:
    assessment = Assessment(claim_type=ClaimType.NOT_DELIVERED)

    assert s5_assessment_is_clean(assessment) is None


def test_s5_fires_on_a_reported_contradiction() -> None:
    assessment = Assessment(claim_type=ClaimType.NOT_DELIVERED, contradiction=True)

    finding = s5_assessment_is_clean(assessment)

    assert finding is not None
    assert finding.code == "S5"
    assert finding.severity is Severity.SOFT


def test_s5_fires_when_the_assessment_asks_for_a_human() -> None:
    assessment = Assessment(claim_type=ClaimType.NOT_DELIVERED, needs_human=True)

    finding = s5_assessment_is_clean(assessment)

    assert finding is not None
    assert finding.code == "S5"

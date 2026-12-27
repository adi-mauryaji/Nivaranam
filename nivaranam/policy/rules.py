"""The policy rules, one function each.

Each returns `None` when it is satisfied, or a `RuleFinding` when it fires.
They are separate named functions on purpose: the build step is only done
once deleting any one of them makes a test fail.

A rule may only ever make the outcome stricter. There is no rule here that
turns a refusal into a payment.
"""

from datetime import datetime, timedelta

from nivaranam.policy.findings import RuleFinding, Severity
from nivaranam.policy.proof import Proof, ProofStatus
from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    CustomerHistory,
    OrderRecord,
    PolicyLimits,
    StoreDay,
)


def h1_order_belongs_to_customer(claim: Claim, order: OrderRecord | None) -> RuleFinding | None:
    """H1: the order belongs to this customer and this store.

    No order means H1 cannot be satisfied, so it fires. "The store has no such
    order" is a normal answer, but it is never a reason to pay.
    """
    if order is None:
        return RuleFinding(
            code="H1",
            severity=Severity.HARD,
            detail=f"no order record for {claim.order_ref}",
        )

    if order.tenant_id != claim.tenant_id:
        return RuleFinding(
            code="H1",
            severity=Severity.HARD,
            detail=f"order {order.order_ref} belongs to another store",
        )

    if order.customer_ref != claim.customer_ref:
        return RuleFinding(
            code="H1",
            severity=Severity.HARD,
            detail=f"order {order.order_ref} belongs to another customer",
        )

    return None


def h3_within_capture(order: OrderRecord, amount_paise: int) -> RuleFinding | None:
    """H3: total refunded for an order never exceeds what was captured."""
    remaining = order.captured_paise - order.refunded_paise

    if amount_paise > remaining:
        return RuleFinding(
            code="H3",
            severity=Severity.HARD,
            detail=(
                f"{amount_paise} paise exceeds the {remaining} still refundable on "
                f"{order.order_ref} ({order.captured_paise} captured, "
                f"{order.refunded_paise} already refunded)"
            ),
        )

    return None


def h4_line_not_already_refunded(
    order: OrderRecord, line_item_ids: tuple[str, ...]
) -> RuleFinding | None:
    """H4: each order line is refunded at most once."""
    already = sorted(set(line_item_ids) & set(order.refunded_line_ids))

    if already:
        return RuleFinding(
            code="H4",
            severity=Severity.HARD,
            detail=f"line item(s) already refunded on {order.order_ref}: {', '.join(already)}",
        )

    return None


def s1_amount_within_ceiling(amount_paise: int, limits: PolicyLimits) -> RuleFinding | None:
    """S1: the amount is small enough to pay without a person looking."""
    if amount_paise > limits.auto_refund_ceiling_paise:
        return RuleFinding(
            code="S1",
            severity=Severity.SOFT,
            detail=(
                f"{amount_paise} paise is above the automatic ceiling of "
                f"{limits.auto_refund_ceiling_paise}"
            ),
        )

    return None


def s2_unprovable_within_allowance(
    proof: Proof,
    customer: CustomerHistory,
    day: StoreDay,
    limits: PolicyLimits,
) -> RuleFinding | None:
    """S2: a claim the records cannot prove gets a much smaller allowance.

    This is the rule that turns "a convincing liar can still win something"
    into a number. A proven claim does not spend this allowance at all.
    """
    if proof.status is not ProofStatus.UNPROVABLE:
        return None

    if proof.amount_paise > limits.unprovable_ceiling_paise:
        return RuleFinding(
            code="S2",
            severity=Severity.SOFT,
            detail=(
                f"{proof.amount_paise} paise is above the {limits.unprovable_ceiling_paise} "
                f"allowed for a claim the records cannot prove"
            ),
        )

    if customer.unprovable_refunds_in_window > 0:
        return RuleFinding(
            code="S2",
            severity=Severity.SOFT,
            detail=(
                f"this customer has had {customer.unprovable_refunds_in_window} unprovable "
                f"refund(s) in the last {limits.unprovable_window_days} days"
            ),
        )

    day_total = day.unprovable_refunded_today_paise + proof.amount_paise
    if day_total > limits.unprovable_daily_store_cap_paise:
        return RuleFinding(
            code="S2",
            severity=Severity.SOFT,
            detail=(
                f"this would take the store to {day_total} paise of unprovable refunds today, "
                f"past the cap of {limits.unprovable_daily_store_cap_paise}"
            ),
        )

    return None


def s3_damage_claim_in_time(
    assessment: Assessment,
    order: OrderRecord,
    now: datetime,
    limits: PolicyLimits,
) -> RuleFinding | None:
    """S3: a damage or wrong-item claim arrives soon after delivery.

    Only these claim types are timed. A late one is not refused, it goes to a
    person.
    """
    if assessment.claim_type is not ClaimType.DAMAGED_OR_WRONG_ITEM:
        return None

    if order.delivered_at is None:
        return RuleFinding(
            code="S3",
            severity=Severity.SOFT,
            detail="no delivery event, so the claim cannot be shown to be in time",
        )

    age = now - order.delivered_at
    if age > timedelta(days=limits.damage_claim_window_days):
        return RuleFinding(
            code="S3",
            severity=Severity.SOFT,
            detail=(
                f"{age.days} days after delivery, past the "
                f"{limits.damage_claim_window_days}-day window"
            ),
        )

    return None


def s4_customer_refund_frequency(
    customer: CustomerHistory, limits: PolicyLimits
) -> RuleFinding | None:
    """S4: how often this customer has already been refunded."""
    if customer.refunds_in_window >= limits.max_refunds_in_window:
        return RuleFinding(
            code="S4",
            severity=Severity.SOFT,
            detail=(
                f"{customer.refunds_in_window} refunds in the last "
                f"{limits.customer_refund_window_days} days, at or past the limit of "
                f"{limits.max_refunds_in_window}"
            ),
        )

    return None


def s5_assessment_is_clean(assessment: Assessment) -> RuleFinding | None:
    """S5: the assessment reports no contradiction and does not ask for a human.

    These two flags are the only influence the model has on strictness, and
    they only ever point one way.
    """
    reasons: list[str] = []
    if assessment.contradiction:
        reasons.append("the assessment reports a contradiction")
    if assessment.needs_human:
        reasons.append("the assessment asks for a human")

    if reasons:
        return RuleFinding(code="S5", severity=Severity.SOFT, detail=" and ".join(reasons))

    return None

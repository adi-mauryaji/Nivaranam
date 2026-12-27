"""What the store's records can establish about a claim.

This module is the reason a hostile model is survivable. The model chooses a
claim type freely; all that choice decides is *which records have to agree*.
Four claim types can be established from records, one can be established by
nothing at all, and three carry no money.

Nothing here reads the model's `summary`, and nothing here takes an amount
from the model. The figure always comes from the order record (H2).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from nivaranam.policy.amounts import amount_for_lines
from nivaranam.policy.types import Assessment, ClaimType, OrderRecord, PolicyLimits


class ProofStatus(Enum):
    """How the records answered."""

    ESTABLISHED = "established"
    NOT_ESTABLISHED = "not_established"
    UNPROVABLE = "unprovable"
    NOT_APPLICABLE = "not_applicable"
    #: The records agree something is wrong but do not say by how much. This
    #: is NOT the same as `NOT_ESTABLISHED`, which means the records refute
    #: the claim: that ends in a denial, and this must not. Found by
    #: hand-labelling DEV-18, where a customer charged three times was being
    #: auto-denied, the worst answer available.
    NEEDS_HUMAN = "needs_human"


@dataclass(frozen=True, slots=True)
class Proof:
    """The records' answer, with the figure they support."""

    status: ProofStatus
    amount_paise: int = 0
    payment_ref: str | None = None
    detail: str = ""


def establish(
    assessment: Assessment,
    order: OrderRecord,
    now: datetime,
    limits: PolicyLimits,
) -> Proof:
    """Ask the records whether this claim holds, and for how much."""
    match assessment.claim_type:
        case ClaimType.NOT_DELIVERED:
            return _not_delivered(assessment, order, now, limits)
        case ClaimType.DUPLICATE_CHARGE:
            return _duplicate_charge(order)
        case ClaimType.CANCELLED_NOT_REFUNDED:
            return _cancelled_not_refunded(order)
        case ClaimType.RETURNED_NOT_REFUNDED:
            return _returned_not_refunded(assessment, order)
        case ClaimType.DAMAGED_OR_WRONG_ITEM:
            return Proof(
                status=ProofStatus.UNPROVABLE,
                amount_paise=amount_for_lines(order, assessment.line_item_ids),
                detail="no record can show the condition an item arrived in",
            )
        case ClaimType.CHANGED_MIND | ClaimType.STATUS_QUESTION | ClaimType.OTHER:
            return Proof(
                status=ProofStatus.NOT_APPLICABLE,
                detail=f"{assessment.claim_type.value} moves no money",
            )


def _not_delivered(
    assessment: Assessment,
    order: OrderRecord,
    now: datetime,
    limits: PolicyLimits,
) -> Proof:
    if order.delivered_at is not None:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail=f"a delivery was recorded at {order.delivered_at.isoformat()}",
        )

    if order.promised_delivery_at is None:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail="no delivery date was ever promised, so lateness cannot be shown",
        )

    grace = timedelta(days=limits.not_delivered_grace_days)
    if now - order.promised_delivery_at < grace:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail=(
                f"the promised date {order.promised_delivery_at.isoformat()} is less than "
                f"{limits.not_delivered_grace_days} days past"
            ),
        )

    return Proof(
        status=ProofStatus.ESTABLISHED,
        amount_paise=amount_for_lines(order, assessment.line_item_ids),
        detail=(
            f"no delivery event, and the promised date passed "
            f"{(now - order.promised_delivery_at).days} days ago"
        ),
    )


def _duplicate_charge(order: OrderRecord) -> Proof:
    """Exactly two captured payments of equal size, as the blueprint states it.

    Two captured payments of *different* amounts are far more likely a part
    payment than a duplicate, so that is not established. Code does not guess
    which payment to return.

    Three or more equal captured payments are a different thing again. The
    records plainly show a problem -- nobody pays three times on purpose --
    but they do not say whether one, two or all three were the mistake, so
    there is no figure to pay. That is `NEEDS_HUMAN`, not `NOT_ESTABLISHED`:
    denying a customer who really was charged three times would be the worst
    answer this function can give.
    """
    captured = [payment for payment in order.payments if payment.captured]

    if len(captured) > 2:
        return Proof(
            status=ProofStatus.NEEDS_HUMAN,
            detail=(
                f"{len(captured)} captured payments on this order. Something is wrong, "
                f"but the records do not say which of them was the mistake"
            ),
        )

    if len(captured) != 2:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail=f"{len(captured)} captured payment(s) on this order, not 2",
        )

    first, second = captured
    if first.amount_paise != second.amount_paise:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail=(
                f"the two captured payments differ ({first.amount_paise} and "
                f"{second.amount_paise} paise), which reads as a part payment"
            ),
        )

    return Proof(
        status=ProofStatus.ESTABLISHED,
        amount_paise=second.amount_paise,
        payment_ref=second.payment_ref,
        detail=f"two captured payments of {second.amount_paise} paise on one order",
    )


def _cancelled_not_refunded(order: OrderRecord) -> Proof:
    if not order.cancelled_before_dispatch:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail="the records do not show a cancellation before dispatch",
        )

    outstanding = order.captured_paise - order.refunded_paise
    if outstanding <= 0:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail=f"nothing outstanding: {order.refunded_paise} of {order.captured_paise} refunded",
        )

    return Proof(
        status=ProofStatus.ESTABLISHED,
        amount_paise=outstanding,
        detail=f"cancelled before dispatch with {outstanding} paise captured and unrefunded",
    )


def _returned_not_refunded(assessment: Assessment, order: OrderRecord) -> Proof:
    if order.return_logged_at is None:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail="the warehouse logged no return for this order",
        )

    if order.refunded_paise >= order.captured_paise > 0:
        return Proof(
            status=ProofStatus.NOT_ESTABLISHED,
            detail=f"the return was already refunded in full ({order.refunded_paise} paise)",
        )

    return Proof(
        status=ProofStatus.ESTABLISHED,
        amount_paise=amount_for_lines(order, assessment.line_item_ids),
        detail=f"return logged at {order.return_logged_at.isoformat()} and not yet refunded",
    )

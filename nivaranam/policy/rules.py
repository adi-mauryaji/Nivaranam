"""The policy rules, one function each.

Each returns `None` when it is satisfied, or a `RuleFinding` when it fires.
They are separate named functions on purpose: the build step is only done
once deleting any one of them makes a test fail.

A rule may only ever make the outcome stricter. There is no rule here that
turns a refusal into a payment.
"""

from nivaranam.policy.findings import RuleFinding, Severity
from nivaranam.policy.types import Claim, OrderRecord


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

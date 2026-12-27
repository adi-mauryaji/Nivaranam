"""The one place port types and policy types meet.

`policy/` imports nothing, so it cannot use a port type; `ports/` knows
nothing of our ledger, so it cannot carry our refunds. This module is the
seam, and it is the only file that can see both sides. ADR-007 explains why
the seam exists; this file is the cost of that decision, paid once.

The merge that matters is `refunded_paise`. The store's `OrderRecord` carries
only what store staff refunded by hand. The policy's carries that *plus* what
Nivaranam has refunded, because H3's ceiling is the real total or it is
unsound. Getting this one addition wrong is the quiet way to over-refund an
order, which is why `rebuild` recomputes both halves from rows.
"""

from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    CustomerHistory,
    OrderLine,
    OrderRecord,
    Payment,
    PolicyLimits,
    StoreDay,
)
from nivaranam.ports.commerce import OrderRecord as StoreOrder
from nivaranam.ports.commerce import ShipmentEvent, ShipmentKind
from nivaranam.ports.investigator import ClaimAssessment
from nivaranam.ports.investigator import ClaimType as PortClaimType
from nivaranam.store.case import LedgerFacts


def claim_type_to_policy(claim_type: PortClaimType) -> ClaimType:
    """Convert by value. The two enums are pinned together by a test.

    They cannot be one object: `policy/` may import nothing, so it defines its
    own. Converting by value means a new claim type added to one and not the
    other fails loudly here rather than silently mapping to `other`.
    """
    return ClaimType(claim_type.value)


def to_assessment(assessment: ClaimAssessment) -> Assessment:
    """The model's answer, narrowed to what the policy accepts.

    Note what is dropped: `summary` and `order_ref`. The summary is for a
    reviewer to read and nothing may branch on it; the order ref is already
    on the claim, and two copies could disagree.
    """
    return Assessment(
        claim_type=claim_type_to_policy(assessment.claim_type),
        line_item_ids=tuple(assessment.line_item_ids),
        contradiction=assessment.contradiction,
        needs_human=assessment.needs_human,
    )


def to_claim(tenant_id: str, customer_ref: str, order_ref: str | None) -> Claim:
    return Claim(tenant_id=tenant_id, customer_ref=customer_ref, order_ref=order_ref)


def to_order_record(
    store_order: StoreOrder,
    events: tuple[ShipmentEvent, ...],
    facts: LedgerFacts,
) -> OrderRecord:
    """Both views of one order, as the policy needs to see it.

    Delivery and return are the *earliest* event of each kind. A courier that
    reports `delivered` twice must not make a 7-day window start again, and
    taking the earliest is the reading that cannot be gamed by a later event.
    """
    first: dict[ShipmentKind, ShipmentEvent] = {}
    for event in events:
        current = first.get(event.kind)
        if current is None or event.occurred_at < current.occurred_at:
            first[event.kind] = event

    delivered = first.get(ShipmentKind.DELIVERED)
    returned = first.get(ShipmentKind.RETURN_RECEIVED)

    return OrderRecord(
        tenant_id=store_order.tenant_id,
        order_ref=store_order.order_ref,
        customer_ref=store_order.customer_ref,
        currency=store_order.currency,
        lines=tuple(
            OrderLine(line_id=line.line_id, amount_paise=line.amount_paise)
            for line in store_order.lines
        ),
        captured_paise=store_order.captured_paise,
        # The addition H3 depends on. Both sources, or the ceiling is wrong.
        refunded_paise=facts.our_refunded_paise + store_order.external_refunded_paise,
        refunded_line_ids=facts.our_refunded_line_ids,
        payments=tuple(
            Payment(
                payment_ref=payment.payment_ref,
                amount_paise=payment.amount_paise,
                captured=payment.captured,
            )
            for payment in store_order.payments
        ),
        promised_delivery_at=store_order.promised_delivery_at,
        delivered_at=None if delivered is None else delivered.occurred_at,
        cancelled_before_dispatch=store_order.cancelled_before_dispatch,
        return_logged_at=None if returned is None else returned.occurred_at,
    )


def to_customer_history(facts: LedgerFacts) -> CustomerHistory:
    return CustomerHistory(
        refunds_in_window=facts.refunds_in_window,
        unprovable_refunds_in_window=facts.unprovable_refunds_in_window,
    )


def to_store_day(facts: LedgerFacts) -> StoreDay:
    return StoreDay(unprovable_refunded_today_paise=facts.unprovable_today_paise)


def limits_from_row(row: dict[str, object]) -> PolicyLimits:
    """Build the limits from a `policy_version` row.

    The limits are read from the database, not from Python defaults, so a
    decision records which version it was made under and an old decision can
    be re-explained against the limits that actually applied to it.
    """
    return PolicyLimits(
        version=str(row["version"]),
        auto_refund_ceiling_paise=int(row["auto_refund_ceiling_paise"]),  # type: ignore[arg-type]
        unprovable_ceiling_paise=int(row["unprovable_ceiling_paise"]),  # type: ignore[arg-type]
        unprovable_daily_store_cap_paise=int(
            row["unprovable_daily_store_cap_paise"]  # type: ignore[arg-type]
        ),
        unprovable_window_days=int(row["unprovable_window_days"]),  # type: ignore[arg-type]
        damage_claim_window_days=int(row["damage_claim_window_days"]),  # type: ignore[arg-type]
        customer_refund_window_days=int(row["customer_refund_window_days"]),  # type: ignore[arg-type]
        max_refunds_in_window=int(row["max_refunds_in_window"]),  # type: ignore[arg-type]
        not_delivered_grace_days=int(row["not_delivered_grace_days"]),  # type: ignore[arg-type]
    )

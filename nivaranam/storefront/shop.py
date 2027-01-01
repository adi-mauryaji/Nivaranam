"""Booking an order the way a store would, into the store's own tables.

This writes `shop.orders`, `shop.order_lines`, `shop.payments` and
`shop.shipment_events` and nothing else. It is the other side of the
`CommerceRecords` port: these are the records Nivaranam later reads back
through `seeded_postgres` and judges a claim against. Keeping the writer here
rather than in `store/` is the point -- `store/` holds our truth, and a
merchant's order book is not ours.

Why a fulfilment *outcome* rather than a status: a status on its own goes
stale against the events. An order that says `delivered` with no delivery
event makes H3 and `s3_damage_claim_in_time` read differently from the same
order with one, and a generator that sets the two independently produces
records no courier could have produced. So the caller picks an outcome and
this module writes the status and the events that agree with it, together.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from nivaranam.store.db import DbConnection

from .catalogue import Item

__all__ = ["Booked", "OUTCOMES", "Outcome", "book"]

Outcome = Literal["delivered", "in_transit", "dispatched", "cancelled", "returned"]

#: Every fulfilment outcome this store can produce, and roughly how often.
#: Delivered dominates, because in a real order book it does; the rest exist
#: so each claim type has an order it could honestly be about.
OUTCOMES: tuple[tuple[Outcome, int], ...] = (
    ("delivered", 60),
    ("in_transit", 16),
    ("dispatched", 6),
    ("cancelled", 10),
    ("returned", 8),
)

#: What each outcome puts in `shop.orders.status`, and which shipment events
#: it implies in order. A tuple of day offsets after dispatch runs alongside,
#: so the events land apart in time rather than all at once.
_SHAPE: dict[str, tuple[str, tuple[tuple[str, float], ...]]] = {
    "delivered": (
        "delivered",
        (("dispatched", 1.0), ("out_for_delivery", 3.0), ("delivered", 3.5)),
    ),
    "in_transit": ("in_transit", (("dispatched", 1.0),)),
    "dispatched": ("dispatched", (("dispatched", 0.5),)),
    "cancelled": ("cancelled", ()),
    "returned": (
        "returned",
        (
            ("dispatched", 1.0),
            ("out_for_delivery", 3.0),
            ("delivered", 3.5),
            ("return_received", 9.0),
        ),
    ),
}


@dataclass(frozen=True, slots=True)
class Booked:
    """One order as it now stands in the store's own records."""

    order_ref: str
    customer_ref: str
    outcome: Outcome
    status: str
    placed_at: datetime
    delivered_at: datetime | None
    total_paise: int
    lines: tuple[tuple[str, Item], ...]

    @property
    def line_ids(self) -> tuple[str, ...]:
        return tuple(line_id for line_id, _ in self.lines)


def book(
    conn: DbConnection,
    *,
    tenant_id: str,
    order_ref: str,
    customer_ref: str,
    items: tuple[Item, ...],
    placed_at: datetime,
    outcome: Outcome,
    payment_ref: str | None = None,
) -> Booked:
    """Write one order, its lines, its captured payment and its shipment events.

    Safe to run again with the same `order_ref`: every insert is an upsert on
    the store's own key, which is also what makes a courier webhook arriving
    twice harmless in the real thing.

    The payment is captured at `placed_at` even when the order was cancelled.
    That is deliberate and not a bug: money taken for an order that was then
    cancelled before dispatch is exactly what a `cancelled_not_refunded` claim
    is about, and an order book where cancelling un-captures the payment could
    never produce that case.

    `payment_ref` is the store's own id for the payment, and it defaults to one
    derived from the order reference, which is all a generated order can have.
    The showcase shop passes the provider's id instead, because that is the
    field a refund is aimed at: `adapters/razorpay.py` puts it straight into
    the URL path. An invented reference there is a refund with nowhere to go.
    """
    status, events = _SHAPE[outcome]
    cancelled_before_dispatch = outcome == "cancelled"
    lines = tuple(
        (f"{order_ref}-L{index}", item) for index, item in enumerate(items, start=1)
    )
    total = sum(item.amount_paise for _, item in lines)
    promised = placed_at + timedelta(days=5)

    delivered_at: datetime | None = None
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "insert into customer (tenant_id, customer_ref) values (%s, %s) "
                "on conflict do nothing",
                (tenant_id, customer_ref),
            )
            cur.execute(
                "insert into shop.orders (tenant_id, order_ref, customer_ref, placed_at, "
                "promised_delivery_at, cancelled_before_dispatch, status) "
                "values (%s, %s, %s, %s, %s, %s, %s) "
                "on conflict (tenant_id, order_ref) do update set "
                "status = excluded.status, "
                "cancelled_before_dispatch = excluded.cancelled_before_dispatch",
                (
                    tenant_id,
                    order_ref,
                    customer_ref,
                    placed_at,
                    promised,
                    cancelled_before_dispatch,
                    status,
                ),
            )

            for line_id, item in lines:
                cur.execute(
                    "insert into shop.order_lines (tenant_id, order_ref, line_id, "
                    "description, amount_paise) values (%s, %s, %s, %s, %s) "
                    "on conflict (tenant_id, order_ref, line_id) do nothing",
                    (tenant_id, order_ref, line_id, item.description, item.amount_paise),
                )

            cur.execute(
                "insert into shop.payments (tenant_id, order_ref, payment_ref, "
                "amount_paise, captured, captured_at) values (%s, %s, %s, %s, true, %s) "
                "on conflict (tenant_id, payment_ref) do nothing",
                (
                    tenant_id,
                    order_ref,
                    payment_ref or f"PAY-{order_ref}",
                    total,
                    placed_at,
                ),
            )

            for kind, after_days in events:
                occurred = placed_at + timedelta(days=after_days)
                if kind == "delivered":
                    delivered_at = occurred
                cur.execute(
                    "insert into shop.shipment_events (tenant_id, event_ref, order_ref, "
                    "kind, occurred_at) values (%s, %s, %s, %s, %s) "
                    "on conflict (tenant_id, event_ref) do nothing",
                    (tenant_id, f"EVT-{order_ref}-{kind}", order_ref, kind, occurred),
                )

    return Booked(
        order_ref=order_ref,
        customer_ref=customer_ref,
        outcome=outcome,
        status=status,
        placed_at=placed_at,
        delivered_at=delivered_at,
        total_paise=total,
        lines=lines,
    )

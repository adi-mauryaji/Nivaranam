"""Reading the store's own records. The `seeded_postgres` side of CommerceRecords.

This module is the only thing in the project allowed to touch the `shop`
schema. It returns the store's facts and nothing else -- not our ledger, not
our refunds -- because a real store's API would not know about those either.
Merging the two views is `case.py`'s job.

The distinction the blueprint insists on (R10) starts here: `None` means the
store answered and there is no such order; a failure to reach the store is an
exception, never `None`. If those looked alike, an outage would produce a
stream of polite denials to customers who were right.
"""

from dataclasses import dataclass, field
from datetime import datetime

from nivaranam.store.db import DbConnection


class RecordsUnavailable(Exception):
    """The store did not answer. Never raised for 'no such order'."""


@dataclass(frozen=True, slots=True)
class ShopLine:
    line_id: str
    description: str
    amount_paise: int


@dataclass(frozen=True, slots=True)
class ShopPayment:
    payment_ref: str
    amount_paise: int
    captured: bool


@dataclass(frozen=True, slots=True)
class ShopOrder:
    """What the store knows, in the store's own terms."""

    tenant_id: str
    order_ref: str
    customer_ref: str
    currency: str
    status: str
    placed_at: datetime
    promised_delivery_at: datetime | None
    cancelled_before_dispatch: bool
    lines: tuple[ShopLine, ...] = field(default=())
    payments: tuple[ShopPayment, ...] = field(default=())
    delivered_at: datetime | None = None
    return_received_at: datetime | None = None
    external_refunded_paise: int = 0

    @property
    def captured_paise(self) -> int:
        return sum(p.amount_paise for p in self.payments if p.captured)


def get_order(conn: DbConnection, tenant_id: str, order_ref: str) -> ShopOrder | None:
    with conn.cursor() as cur:
        cur.execute(
            "select order_ref, customer_ref, currency, status, placed_at, "
            "promised_delivery_at, cancelled_before_dispatch "
            "from shop.orders where tenant_id = %s and order_ref = %s",
            (tenant_id, order_ref),
        )
        order = cur.fetchone()
        if order is None:
            return None

        cur.execute(
            "select line_id, description, amount_paise from shop.order_lines "
            "where tenant_id = %s and order_ref = %s order by line_id",
            (tenant_id, order_ref),
        )
        lines = tuple(
            ShopLine(
                line_id=row["line_id"],
                description=row["description"],
                amount_paise=int(row["amount_paise"]),
            )
            for row in cur.fetchall()
        )

        cur.execute(
            "select payment_ref, amount_paise, captured from shop.payments "
            "where tenant_id = %s and order_ref = %s order by captured_at nulls last, payment_ref",
            (tenant_id, order_ref),
        )
        payments = tuple(
            ShopPayment(
                payment_ref=row["payment_ref"],
                amount_paise=int(row["amount_paise"]),
                captured=bool(row["captured"]),
            )
            for row in cur.fetchall()
        )

        cur.execute(
            "select kind, min(occurred_at) as first_at from shop.shipment_events "
            "where tenant_id = %s and order_ref = %s and kind in ('delivered', 'return_received') "
            "group by kind",
            (tenant_id, order_ref),
        )
        events = {row["kind"]: row["first_at"] for row in cur.fetchall()}

        cur.execute(
            "select coalesce(sum(amount_paise), 0) as total from shop.refunds "
            "where tenant_id = %s and order_ref = %s",
            (tenant_id, order_ref),
        )
        refunds = cur.fetchone()

    return ShopOrder(
        tenant_id=tenant_id,
        order_ref=order["order_ref"],
        customer_ref=order["customer_ref"],
        currency=order["currency"],
        status=order["status"],
        placed_at=order["placed_at"],
        promised_delivery_at=order["promised_delivery_at"],
        cancelled_before_dispatch=bool(order["cancelled_before_dispatch"]),
        lines=lines,
        payments=payments,
        delivered_at=events.get("delivered"),
        return_received_at=events.get("return_received"),
        external_refunded_paise=int(refunds["total"]) if refunds else 0,
    )

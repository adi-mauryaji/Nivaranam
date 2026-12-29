"""`seeded_postgres`: CommerceRecords over the invented `shop` schema.

This is the only thing in the project allowed to touch `shop`. It returns the
store's facts and nothing else -- not our ledger, not our refunds -- because a
real store's API would not know about those either. Merging the two views is
`pipeline/mapping.py`'s job, and keeping it out of here is what lets
`shopify_admin` be written later without touching our tables.

It holds its own connection (R11). Sharing `store/`'s would make the swap to
an HTTP adapter a change to the worker rather than a change to one line of
configuration, and would let a careless query join across `shop` and `public`
inside one transaction -- a join that cannot exist once the store is a
different company's server.

The distinction the blueprint insists on (R10) is the whole reason this file
is careful: `None` means the store answered and has no such order; a failure
to reach the store raises. If those looked alike, an outage would produce a
stream of polite denials to customers who were right.
"""

from datetime import datetime

import psycopg
from psycopg.rows import DictRow, dict_row

from nivaranam.ports.commerce import (
    OrderLine,
    OrderRecord,
    OrderSummary,
    Payment,
    ShipmentEvent,
    ShipmentKind,
)
from nivaranam.ports.errors import RecordsUnavailable
from nivaranam.ports.health import Health

NAME = "seeded_postgres"


class SeededPostgresRecords:
    """Reads `shop`. Satisfies `CommerceRecords`."""

    def __init__(self, database_url: str) -> None:
        self._url = database_url
        self._conn: psycopg.Connection[DictRow] | None = None

    # --- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._conn = psycopg.Connection[DictRow].connect(
            self._url, autocommit=True, row_factory=dict_row
        )

    def health(self) -> Health:
        try:
            with self._open().cursor() as cur:
                cur.execute("select count(*) as n from shop.orders")
                row = cur.fetchone()
            orders = int(row["n"]) if row else 0
        except (psycopg.Error, RecordsUnavailable) as exc:
            return Health(name=NAME, ok=False, detail=exc.__class__.__name__)
        # Not "invented": since Phase 3 these rows can be a seller's own,
        # imported from their CSV export into a store the seeder is not
        # allowed to touch. The adapter cannot tell the two apart, so it says
        # what it can count instead of guessing where the rows came from.
        return Health(name=NAME, ok=True, detail=f"{orders} order(s) in the store")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _open(self) -> psycopg.Connection[DictRow]:
        if self._conn is None or self._conn.closed:
            raise RecordsUnavailable("the records adapter is not started")
        return self._conn

    # --- reads ---------------------------------------------------------------

    def get_order(self, tenant_id: str, order_ref: str) -> OrderRecord | None:
        conn = self._open()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "select order_ref, customer_ref, currency, status, placed_at, "
                    "promised_delivery_at, cancelled_before_dispatch "
                    "from shop.orders where tenant_id = %s and order_ref = %s",
                    (tenant_id, order_ref),
                )
                order = cur.fetchone()
                # The store answered. There is no such order, which is normal.
                if order is None:
                    return None

                cur.execute(
                    "select line_id, description, amount_paise from shop.order_lines "
                    "where tenant_id = %s and order_ref = %s order by line_id",
                    (tenant_id, order_ref),
                )
                lines = tuple(
                    OrderLine(
                        line_id=row["line_id"],
                        description=row["description"],
                        amount_paise=int(row["amount_paise"]),
                    )
                    for row in cur.fetchall()
                )

                cur.execute(
                    "select payment_ref, amount_paise, captured, captured_at "
                    "from shop.payments where tenant_id = %s and order_ref = %s "
                    "order by captured_at nulls last, payment_ref",
                    (tenant_id, order_ref),
                )
                payments = tuple(
                    Payment(
                        payment_ref=row["payment_ref"],
                        amount_paise=int(row["amount_paise"]),
                        captured=bool(row["captured"]),
                        captured_at=row["captured_at"],
                    )
                    for row in cur.fetchall()
                )

                cur.execute(
                    "select coalesce(sum(amount_paise), 0) as total from shop.refunds "
                    "where tenant_id = %s and order_ref = %s",
                    (tenant_id, order_ref),
                )
                refunds = cur.fetchone()
        except psycopg.Error as exc:
            raise RecordsUnavailable(f"{NAME}: {exc.__class__.__name__}") from exc

        return OrderRecord(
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
            external_refunded_paise=int(refunds["total"]) if refunds else 0,
        )

    def list_orders(
        self, tenant_id: str, customer_ref: str, since: datetime
    ) -> list[OrderSummary]:
        conn = self._open()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "select o.order_ref, o.status, o.placed_at, "
                    "       coalesce(sum(l.amount_paise), 0) as total "
                    "from shop.orders o "
                    "left join shop.order_lines l "
                    "  on l.tenant_id = o.tenant_id and l.order_ref = o.order_ref "
                    "where o.tenant_id = %s and o.customer_ref = %s and o.placed_at >= %s "
                    "group by o.order_ref, o.status, o.placed_at "
                    "order by o.placed_at desc",
                    (tenant_id, customer_ref, since),
                )
                rows = cur.fetchall()
        except psycopg.Error as exc:
            raise RecordsUnavailable(f"{NAME}: {exc.__class__.__name__}") from exc

        return [
            OrderSummary(
                order_ref=row["order_ref"],
                status=row["status"],
                placed_at=row["placed_at"],
                total_paise=int(row["total"]),
            )
            for row in rows
        ]

    def get_shipment_events(self, tenant_id: str, order_ref: str) -> list[ShipmentEvent]:
        conn = self._open()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "select kind, occurred_at from shop.shipment_events "
                    "where tenant_id = %s and order_ref = %s order by occurred_at, kind",
                    (tenant_id, order_ref),
                )
                rows = cur.fetchall()
        except psycopg.Error as exc:
            raise RecordsUnavailable(f"{NAME}: {exc.__class__.__name__}") from exc

        return [
            ShipmentEvent(kind=ShipmentKind(row["kind"]), occurred_at=row["occurred_at"])
            for row in rows
        ]

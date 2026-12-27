"""Assembling the case file: the store's view plus our own money record.

`gather` runs this. The store knows what was ordered, charged, shipped and
refunded by hand; we know what Nivaranam itself has refunded. Policy needs
both, and `policy.types.OrderRecord` is where they meet -- its
`refunded_paise` is the total from *both* sources, which is what makes H3's
ceiling the real one.

Keeping the two reads in separate modules is not ceremony. In `live-shopify`
the first becomes an HTTP call to a store that has never heard of our tables,
and anything that had quietly joined across the two would have to be rewritten.
"""

from datetime import datetime, timedelta

from nivaranam.policy.types import (
    CustomerHistory,
    OrderLine,
    OrderRecord,
    Payment,
    PolicyLimits,
    StoreDay,
)
from nivaranam.store.commerce import ShopOrder, get_order
from nivaranam.store.db import DbConnection
from nivaranam.store.rebuild import COUNTED_STATES


def ensure_ledger(conn: DbConnection, order: ShopOrder) -> None:
    """Make sure our money record for this order exists and mirrors the store.

    `captured_paise` and `external_refunded_paise` are the store's facts, so
    they are refreshed from the store on every gather. `refunded_paise` is
    ours and is never touched here -- only `reserve_refund` raises it and only
    `rebuild` recomputes it.
    """
    with conn.cursor() as cur:
        cur.execute(
            "insert into customer (tenant_id, customer_ref) values (%s, %s) "
            "on conflict do nothing",
            (order.tenant_id, order.customer_ref),
        )
        cur.execute(
            "insert into order_ledger (tenant_id, order_ref, customer_ref, currency, "
            "captured_paise, external_refunded_paise) values (%s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, order_ref) do update set "
            "captured_paise = excluded.captured_paise, "
            "external_refunded_paise = excluded.external_refunded_paise, "
            "updated_at = now()",
            (
                order.tenant_id,
                order.order_ref,
                order.customer_ref,
                order.currency,
                order.captured_paise,
                order.external_refunded_paise,
            ),
        )


def our_refunds(conn: DbConnection, tenant_id: str, order_ref: str) -> tuple[int, tuple[str, ...]]:
    """What Nivaranam itself has refunded on this order: amount, and which lines."""
    with conn.cursor() as cur:
        cur.execute(
            "select coalesce(refunded_paise, 0) as total from order_ledger "
            "where tenant_id = %s and order_ref = %s",
            (tenant_id, order_ref),
        )
        row = cur.fetchone()
        total = int(row["total"]) if row else 0

        cur.execute(
            "select line_id from refund_line where tenant_id = %s and order_ref = %s "
            "order by line_id",
            (tenant_id, order_ref),
        )
        lines = tuple(r["line_id"] for r in cur.fetchall())

    return total, lines


def load_order_record(
    conn: DbConnection, tenant_id: str, order_ref: str
) -> OrderRecord | None:
    """The policy's view of one order. `None` means the store has no such order."""
    order = get_order(conn, tenant_id, order_ref)
    if order is None:
        return None

    ensure_ledger(conn, order)
    ours, our_lines = our_refunds(conn, tenant_id, order_ref)

    return OrderRecord(
        tenant_id=order.tenant_id,
        order_ref=order.order_ref,
        customer_ref=order.customer_ref,
        currency=order.currency,
        lines=tuple(
            OrderLine(line_id=line.line_id, amount_paise=line.amount_paise)
            for line in order.lines
        ),
        captured_paise=order.captured_paise,
        # Both sources. This is the number H3 divides by.
        refunded_paise=ours + order.external_refunded_paise,
        refunded_line_ids=our_lines,
        payments=tuple(
            Payment(
                payment_ref=p.payment_ref,
                amount_paise=p.amount_paise,
                captured=p.captured,
            )
            for p in order.payments
        ),
        promised_delivery_at=order.promised_delivery_at,
        delivered_at=order.delivered_at,
        cancelled_before_dispatch=order.cancelled_before_dispatch,
        return_logged_at=order.return_received_at,
    )


def load_customer_history(
    conn: DbConnection, tenant_id: str, customer_ref: str, limits: PolicyLimits, now: datetime
) -> CustomerHistory:
    """What this customer has already been refunded, for S4 and S2.

    Counted from `refund` rows and nothing else, so there is no second place
    where a count could drift. `order_ledger` is joined only to find out whose
    order each refund was on -- `refund` deliberately does not carry
    `customer_ref`, because then it could disagree with the ledger.

    Only refunds that count as money out are counted, the same three states
    `rebuild` uses. A refund the gateway definitely refused never happened and
    must not hold a later claim against the customer.
    """
    states = list(COUNTED_STATES)
    with conn.cursor() as cur:
        cur.execute(
            "select "
            "  count(*) filter (where r.created_at >= %s) as refunds, "
            "  count(*) filter (where r.unprovable and r.created_at >= %s) as unprovable "
            "from refund r "
            "join order_ledger o on o.tenant_id = r.tenant_id and o.order_ref = r.order_ref "
            "where r.tenant_id = %s and o.customer_ref = %s and r.state = any(%s)",
            (
                now - timedelta(days=limits.customer_refund_window_days),
                now - timedelta(days=limits.unprovable_window_days),
                tenant_id,
                customer_ref,
                states,
            ),
        )
        row = cur.fetchone()

    if row is None:  # pragma: no cover - an aggregate always returns a row
        return CustomerHistory()

    return CustomerHistory(
        refunds_in_window=int(row["refunds"]),
        unprovable_refunds_in_window=int(row["unprovable"]),
    )


def load_store_day(conn: DbConnection, tenant_id: str, now: datetime) -> StoreDay:
    """How much unprovable money this store has already paid out today.

    The day is UTC, matching `rebuild`. A store spanning midnight in its own
    timezone would need its own column; one timezone for every store is a
    simplification this phase makes on purpose, and `rebuild` would catch it
    the moment the two disagreed.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select unprovable_refunded_paise as spent from daily_budget "
            "where tenant_id = %s and day = (%s at time zone 'UTC')::date",
            (tenant_id, now),
        )
        row = cur.fetchone()

    return StoreDay(unprovable_refunded_today_paise=int(row["spent"]) if row else 0)

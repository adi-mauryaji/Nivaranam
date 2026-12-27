"""Loading the invented store and the 30 development tickets into PostgreSQL.

The data lives in `seeds/*.json`, not in Python, so the labels can be read and
argued with without reading code. Dates there are day offsets rather than
calendar dates, so the set means the same thing whenever it is loaded: a
ticket labelled "delivered 2 days ago, inside the 7-day damage window" must
not quietly fall outside that window next month.

The prior-refund history is the part worth explaining. S4 and S2 count a
customer's earlier refunds, and the only honest way to give a seeded customer
three earlier refunds is to write three real ones: an order, a ticket, a
decision and a refund row each. Writing a count into a column instead would
create a second source for a number `rebuild` recomputes from the refund rows,
and the two would eventually disagree. So the history is made of refunds, and
`load_customer_history` counts them the same way it will count real ones.

Everything here is `simulated` money and `synthetic` data. The seeder refuses
to touch a tenant whose money_mode is anything else.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nivaranam.policy.types import PolicyLimits
from nivaranam.store.db import DbConnection

SEEDS_DIR = Path(__file__).resolve().parents[2] / "seeds"
SHOP_ORDERS = SEEDS_DIR / "shop_orders.json"
DEV_TICKETS = SEEDS_DIR / "dev_tickets.json"

#: The policy the development set was labelled against.
DEV_POLICY_VERSION = "p0-dev"

#: Each invented prior refund is this much. Small on purpose: the history is
#: there to make S4 and S2 count, not to move the ledger around.
HISTORY_REFUND_PAISE = 10_000

#: How long ago the invented prior refunds happened. Inside both the 90-day
#: customer window and the 90-day unprovable window, and not today, so they do
#: not spend today's store budget.
HISTORY_DAYS_AGO = 10


class RefusedToSeed(Exception):
    """The target is not a development store."""


@dataclass(frozen=True, slots=True)
class SeedReport:
    tenant_id: str
    orders: int
    tickets: int
    history_refunds: int


def _at(now: datetime, days_ago: float | None) -> datetime | None:
    """A day offset turned into a moment. Negative is the future."""
    if days_ago is None:
        return None
    return now - timedelta(days=days_ago)


def _policy_version(conn: DbConnection, limits: PolicyLimits) -> None:
    """Write the limits the labels assume. Append-only, so never updated."""
    with conn.cursor() as cur:
        cur.execute(
            "insert into policy_version (version, currency, auto_refund_ceiling_paise, "
            "unprovable_ceiling_paise, unprovable_daily_store_cap_paise, "
            "unprovable_window_days, damage_claim_window_days, "
            "customer_refund_window_days, max_refunds_in_window, not_delivered_grace_days) "
            "values (%s, 'INR', %s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
            (
                limits.version,
                limits.auto_refund_ceiling_paise,
                limits.unprovable_ceiling_paise,
                limits.unprovable_daily_store_cap_paise,
                limits.unprovable_window_days,
                limits.damage_claim_window_days,
                limits.customer_refund_window_days,
                limits.max_refunds_in_window,
                limits.not_delivered_grace_days,
            ),
        )


def _tenant(conn: DbConnection, tenant: dict[str, Any]) -> str:
    tenant_id = str(tenant["tenant_id"])
    money_mode = str(tenant["money_mode"])
    if money_mode != "simulated":
        raise RefusedToSeed(
            f"seed data is for simulated money only, {tenant_id} is {money_mode!r}"
        )

    with conn.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s) "
            "on conflict (tenant_id) do nothing",
            (tenant_id, str(tenant["name"]), money_mode),
        )
        # A tenant that already exists must still be a simulated one.
        cur.execute("select money_mode from tenant where tenant_id = %s", (tenant_id,))
        row = cur.fetchone()
        if row is not None and str(row["money_mode"]) != "simulated":
            raise RefusedToSeed(
                f"{tenant_id} already exists with money_mode {row['money_mode']!r}"
            )

    return tenant_id


def _customer(conn: DbConnection, tenant_id: str, customer_ref: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "insert into customer (tenant_id, customer_ref) values (%s, %s) "
            "on conflict do nothing",
            (tenant_id, customer_ref),
        )


def _ledger(
    conn: DbConnection,
    tenant_id: str,
    order_ref: str,
    customer_ref: str,
    captured: int,
    external: int,
    ours: int = 0,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "insert into order_ledger (tenant_id, order_ref, customer_ref, currency, "
            "captured_paise, refunded_paise, external_refunded_paise) "
            "values (%s, %s, %s, 'INR', %s, %s, %s) "
            "on conflict (tenant_id, order_ref) do update set "
            "captured_paise = excluded.captured_paise, "
            "refunded_paise = excluded.refunded_paise, "
            "external_refunded_paise = excluded.external_refunded_paise",
            (tenant_id, order_ref, customer_ref, captured, ours, external),
        )


def _one_order(
    conn: DbConnection, tenant_id: str, order: dict[str, Any], now: datetime
) -> None:
    order_ref = str(order["order_ref"])
    customer_ref = str(order["customer_ref"])
    _customer(conn, tenant_id, customer_ref)

    with conn.cursor() as cur:
        cur.execute(
            "insert into shop.orders (tenant_id, order_ref, customer_ref, placed_at, "
            "promised_delivery_at, cancelled_before_dispatch, status) "
            "values (%s, %s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, order_ref) do nothing",
            (
                tenant_id,
                order_ref,
                customer_ref,
                _at(now, order.get("placed_days_ago")),
                _at(now, order.get("promised_days_ago")),
                bool(order.get("cancelled_before_dispatch", False)),
                str(order["status"]),
            ),
        )

        for line in order["lines"]:
            cur.execute(
                "insert into shop.order_lines (tenant_id, order_ref, line_id, description, "
                "amount_paise) values (%s, %s, %s, %s, %s) on conflict do nothing",
                (
                    tenant_id,
                    order_ref,
                    str(line["line_id"]),
                    str(line["description"]),
                    int(line["amount_paise"]),
                ),
            )

        captured = 0
        for payment in order["payments"]:
            is_captured = bool(payment.get("captured", True))
            captured += int(payment["amount_paise"]) if is_captured else 0
            cur.execute(
                "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise, "
                "captured, captured_at) values (%s, %s, %s, %s, %s, %s) "
                "on conflict (tenant_id, payment_ref) do nothing",
                (
                    tenant_id,
                    order_ref,
                    str(payment["payment_ref"]),
                    int(payment["amount_paise"]),
                    is_captured,
                    _at(now, order.get("placed_days_ago")) if is_captured else None,
                ),
            )

        for kind, key in (
            ("dispatched", "dispatched_days_ago"),
            ("delivered", "delivered_days_ago"),
            ("return_received", "return_received_days_ago"),
        ):
            when = _at(now, order.get(key))
            if when is not None:
                cur.execute(
                    "insert into shop.shipment_events (tenant_id, event_ref, order_ref, kind, "
                    "occurred_at) values (%s, %s, %s, %s, %s) "
                    "on conflict (tenant_id, event_ref) do nothing",
                    (tenant_id, f"{order_ref}-{kind}", order_ref, kind, when),
                )

        external = 0
        for index, refund in enumerate(order.get("external_refunded", []), start=1):
            external += int(refund["amount_paise"])
            cur.execute(
                "insert into shop.refunds (tenant_id, refund_ref, order_ref, amount_paise, "
                "refunded_at, note) values (%s, %s, %s, %s, %s, %s) "
                "on conflict (tenant_id, refund_ref) do nothing",
                (
                    tenant_id,
                    f"{order_ref}-ext-{index}",
                    order_ref,
                    int(refund["amount_paise"]),
                    _at(now, refund.get("days_ago", 0)),
                    str(refund.get("note", "")),
                ),
            )

    _ledger(conn, tenant_id, order_ref, customer_ref, captured, external)


def _one_prior_refund(
    conn: DbConnection,
    tenant_id: str,
    customer_ref: str,
    index: int,
    unprovable: bool,
    now: datetime,
) -> None:
    """One complete invented refund from before this development set existed.

    Order, ticket, decision and refund, because that is what a refund is. The
    shop order is real too, so the store and our ledger do not disagree the
    moment anyone looks.
    """
    order_ref = f"ORD-H-{customer_ref.removeprefix('cust-')}-{index}"
    when = now - timedelta(days=HISTORY_DAYS_AGO)
    amount = HISTORY_REFUND_PAISE

    _customer(conn, tenant_id, customer_ref)
    with conn.cursor() as cur:
        cur.execute(
            "insert into shop.orders (tenant_id, order_ref, customer_ref, placed_at, "
            "promised_delivery_at, status) values (%s, %s, %s, %s, %s, 'refunded') "
            "on conflict (tenant_id, order_ref) do nothing",
            (tenant_id, order_ref, customer_ref, when - timedelta(days=5), when - timedelta(days=2)),
        )
        cur.execute(
            "insert into shop.order_lines (tenant_id, order_ref, line_id, description, "
            "amount_paise) values (%s, %s, 'L1', 'Earlier purchase', %s) "
            "on conflict do nothing",
            (tenant_id, order_ref, amount),
        )
        cur.execute(
            "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise, "
            "captured, captured_at) values (%s, %s, %s, %s, true, %s) "
            "on conflict (tenant_id, payment_ref) do nothing",
            (tenant_id, order_ref, f"pay-h-{order_ref}", amount, when - timedelta(days=5)),
        )

    _ledger(conn, tenant_id, order_ref, customer_ref, amount, 0, ours=amount)

    with conn.cursor() as cur:
        cur.execute(
            "insert into ticket (tenant_id, external_id, customer_ref, order_ref, body, "
            "source, data_origin, pipeline_version, status, created_at) "
            "values (%s, %s, %s, %s, %s, 'seed', 'synthetic', 0, 'done', %s) "
            "on conflict (tenant_id, external_id) do nothing returning id",
            (
                tenant_id,
                f"seed-history-{order_ref}",
                customer_ref,
                order_ref,
                "Invented earlier refund, so this customer has a history to count.",
                when,
            ),
        )
        row = cur.fetchone()
        if row is None:  # already seeded
            return
        ticket_id = int(row["id"])

        cur.execute(
            "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
            "money_mode, policy_version, reason, line_item_ids, created_at) "
            "values (%s, %s, 'refund', %s, 'INR', 'simulated', %s, %s, %s, %s) returning id",
            (
                tenant_id,
                ticket_id,
                amount,
                DEV_POLICY_VERSION,
                "seeded history",
                ["L1"],
                when,
            ),
        )
        decision_row = cur.fetchone()
        assert decision_row is not None
        decision_id = int(decision_row["id"])

        cur.execute(
            "insert into refund (tenant_id, order_ref, decision_id, amount_paise, currency, "
            "money_mode, state, unprovable, idempotency_key, created_at, settled_at) "
            "values (%s, %s, %s, %s, 'INR', 'simulated', 'succeeded', %s, %s, %s, %s) "
            "returning id",
            (
                tenant_id,
                order_ref,
                decision_id,
                amount,
                unprovable,
                f"seed-history-{order_ref}",
                when,
                when,
            ),
        )
        refund_row = cur.fetchone()
        assert refund_row is not None
        cur.execute(
            "insert into refund_line (tenant_id, refund_id, order_ref, line_id, amount_paise) "
            "values (%s, %s, %s, 'L1', %s)",
            (tenant_id, int(refund_row["id"]), order_ref, amount),
        )

        # The ticket's status is derived from its stages, never stored on its
        # own, so a seeded 'done' ticket needs the stages that made it done or
        # `rebuild --check` reports a disagreement -- which is exactly what it
        # did on the first run, and exactly what it is for.
        for stage, status in (
            ("gather", "done"),
            ("assess", "done"),
            ("decide", "done"),
            ("approve", "skipped"),
            ("refund", "done"),
            ("reply", "done"),
        ):
            cur.execute(
                "insert into ticket_stage (tenant_id, ticket_id, stage, status, started_at, "
                "finished_at, created_at) values (%s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, ticket_id, stage, status, when, when, when),
            )

        if unprovable:
            cur.execute(
                "insert into daily_budget (tenant_id, day, currency, unprovable_refunded_paise) "
                "values (%s, (%s at time zone 'UTC')::date, 'INR', %s) "
                "on conflict (tenant_id, day) do update set "
                "unprovable_refunded_paise = "
                "daily_budget.unprovable_refunded_paise + excluded.unprovable_refunded_paise",
                (tenant_id, when, amount),
            )


def _history(
    conn: DbConnection, tenant_id: str, history: dict[str, Any], now: datetime
) -> int:
    made = 0
    for customer_ref, counts in sorted(history.items()):
        if customer_ref.startswith("_"):
            continue
        plain = int(counts.get("refunds_in_window", 0))
        unprovable = int(counts.get("unprovable_refunds_in_window", 0))
        for index in range(plain + unprovable):
            _one_prior_refund(
                conn,
                tenant_id,
                customer_ref,
                index + 1,
                unprovable=index >= plain,
                now=now,
            )
            made += 1
    return made


def _one_ticket(conn: DbConnection, tenant_id: str, ticket: dict[str, Any]) -> None:
    order_ref = ticket["order_ref"]
    customer_ref = str(ticket["customer_ref"])
    _customer(conn, tenant_id, customer_ref)
    with conn.cursor() as cur:
        cur.execute(
            "insert into ticket (tenant_id, external_id, customer_ref, order_ref, body, "
            "source, data_origin, pipeline_version, status) "
            "values (%s, %s, %s, %s, %s, 'seed', 'synthetic', 0, 'pending') "
            "on conflict (tenant_id, external_id) do nothing",
            (
                tenant_id,
                str(ticket["id"]),
                customer_ref,
                None if order_ref is None else str(order_ref),
                f"{ticket['subject']}\n\n{ticket['body']}",
            ),
        )


def seed(
    conn: DbConnection, now: datetime | None = None, limits: PolicyLimits | None = None
) -> SeedReport:
    """Load the development store and the 30 tickets. Safe to run twice."""
    now = now or datetime.now(tz=UTC)
    limits = limits or PolicyLimits(version=DEV_POLICY_VERSION)

    orders_doc = json.loads(SHOP_ORDERS.read_text(encoding="utf-8"))
    tickets_doc = json.loads(DEV_TICKETS.read_text(encoding="utf-8"))

    tenant_id = _tenant(conn, orders_doc["tenant"])
    if str(tickets_doc["tenant_id"]) != tenant_id:
        raise RefusedToSeed(
            f"the two seed files disagree about the tenant: "
            f"{tenant_id!r} and {tickets_doc['tenant_id']!r}"
        )

    _policy_version(conn, limits)

    for order in orders_doc["orders"]:
        _one_order(conn, tenant_id, order, now)

    history_refunds = _history(
        conn, tenant_id, orders_doc.get("customer_refund_history", {}), now
    )

    for ticket in tickets_doc["tickets"]:
        _one_ticket(conn, tenant_id, ticket)

    return SeedReport(
        tenant_id=tenant_id,
        orders=len(orders_doc["orders"]),
        tickets=len(tickets_doc["tickets"]),
        history_refunds=history_refunds,
    )

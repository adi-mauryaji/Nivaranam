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
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from psycopg import sql

from nivaranam.store.db import DbConnection
from nivaranam.store import artifacts, tickets

SEEDS_DIR = Path(__file__).resolve().parents[2] / "seeds"
SHOP_ORDERS = SEEDS_DIR / "shop_orders.json"
DEV_TICKETS = SEEDS_DIR / "dev_tickets.json"
TEST_ORDERS = SEEDS_DIR / "test_orders.json"
TEST_TICKETS = SEEDS_DIR / "test_tickets.json"

#: The policy the development set was labelled against.
DEV_POLICY_VERSION = "p0-dev"


@dataclass(frozen=True, slots=True)
class TicketSet:
    """One labelled set: the records, the tickets, and nothing else.

    There are two, and keeping them apart is the whole point of this type.
    The 30 **development** tickets are tuned against: they were read, argued
    with and re-labelled while the policy was being written. The 100 **test**
    tickets are frozen before the first model run and never tuned on
    (blueprint 8, "The test set"), so anything that can quietly mix them --
    one tenant, one pair of files, one default -- is a way for the frozen set
    to stop meaning what it claims to mean.

    They live in different tenants, which is what actually keeps them apart in
    the database: S2's daily allowance, S4's refund count and H3's ceiling are
    all read per tenant, so a decision made against one set cannot move a
    figure the other set's labels assume.
    """

    name: str
    orders: Path
    tickets: Path

    def tenant_id(self) -> str:
        """The tenant, read from the orders file, which is where it is stated."""
        return str(json.loads(self.orders.read_text(encoding="utf-8"))["tenant"]["tenant_id"])

    def policy_version(self) -> str:
        """The `policy_version` row these labels were written against."""
        doc = json.loads(self.tickets.read_text(encoding="utf-8"))
        return str(doc["policy"]["version"])


DEV_SET = TicketSet(name="dev", orders=SHOP_ORDERS, tickets=DEV_TICKETS)
TEST_SET = TicketSet(name="test", orders=TEST_ORDERS, tickets=TEST_TICKETS)

#: By name, for the `--set` argument. `dev` is first because it is the default
#: everywhere: a command that seeds or scores the frozen hundred has to say so.
SETS: dict[str, TicketSet] = {s.name: s for s in (DEV_SET, TEST_SET)}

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
    #: Which set was loaded. Printed, because "seeded 28 orders" reads the
    #: same for either set and the two must never be confused.
    set_name: str = "dev"


def _at(now: datetime, days_ago: float | None) -> datetime | None:
    """A day offset turned into a moment. Negative is the future."""
    if days_ago is None:
        return None
    return now - timedelta(days=days_ago)


#: The limit columns, in the order the insert below writes them. Listed once
#: so the seed file and the table cannot drift apart silently: a missing key
#: is a KeyError naming the column, not a default quietly substituted.
POLICY_COLUMNS = (
    "currency",
    "auto_refund_ceiling_paise",
    "unprovable_ceiling_paise",
    "unprovable_daily_store_cap_paise",
    "unprovable_window_days",
    "damage_claim_window_days",
    "customer_refund_window_days",
    "max_refunds_in_window",
    "not_delivered_grace_days",
)


def _policy_version(conn: DbConnection, policy: dict[str, Any]) -> str:
    """Write the limits the labels assume. Append-only, so never updated.

    The numbers come from the seed file rather than from `PolicyLimits`,
    because `store/` may not import `policy/` -- and because a label and the
    `policy_version` row it assumes should have exactly one source.
    """
    version = str(policy["version"])
    # Composed with `sql.Identifier` rather than f-strings. The column names
    # come from a constant here, but the habit is the point: psycopg types
    # `execute` to refuse a plain `str` exactly so this question gets asked.
    statement = sql.SQL(
        "insert into policy_version (version, {columns}) values ({places}) "
        "on conflict do nothing"
    ).format(
        columns=sql.SQL(", ").join(sql.Identifier(c) for c in POLICY_COLUMNS),
        places=sql.SQL(", ").join(sql.Placeholder() * (len(POLICY_COLUMNS) + 1)),
    )
    with conn.cursor() as cur:
        cur.execute(statement, (version, *(policy[column] for column in POLICY_COLUMNS)))

        # **`on conflict do nothing` is silent about disagreement, and now
        # there are two seed files.** If a second set claims the same version
        # name with different numbers, the first one seeded wins and every
        # label in the second is being scored against limits it was not
        # written for -- with nothing in any output to say so. The row is
        # append-only, so the only safe answer is to refuse.
        cur.execute(
            sql.SQL("select {columns} from policy_version where version = %s").format(
                columns=sql.SQL(", ").join(sql.Identifier(c) for c in POLICY_COLUMNS)
            ),
            (version,),
        )
        stored = cur.fetchone()

    if stored is not None:
        differs = {
            column: (stored[column], policy[column])
            for column in POLICY_COLUMNS
            if str(stored[column]) != str(policy[column])
        }
        if differs:
            detail = ", ".join(
                f"{column}: stored {was!r}, this file says {wants!r}"
                for column, (was, wants) in sorted(differs.items())
            )
            raise RefusedToSeed(
                f"policy_version {version!r} already exists with different limits ({detail}). "
                f"A labelled set must be scored against the limits it was written for, so "
                f"give this set its own version name rather than reusing one."
            )

    return version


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
    policy_version: str,
) -> None:
    """One complete invented refund from before this development set existed.

    Order, ticket, **case file, assessment**, decision, refund and stages,
    because that is what a refund is. The shop order is real too, so the store
    and our ledger do not disagree the moment anyone looks.

    The case file and the assessment were missing from the first version, and
    the audit query found it: four seeded refunds came back as
    `unauditable_refund`, which is the check for a refund with no record of
    what it was for. ADR-015 claims this history is written as complete chains
    so the same queries work on it, and until now that claim was not quite
    true -- it held for the queries that count refunds and not for the one
    that asks whether each was allowed.

    The two kinds need different records, because the claim each one makes has
    to survive the audit's own re-derivation of the proof table:

    * provable -> `not_delivered`, so the order must have **no** delivery
      event and a promised date well past the grace period.
    * unprovable -> `damaged_or_wrong_item`, so the order must have a
      delivery event *inside* the damage window, or S3 fires.
    """
    order_ref = f"ORD-H-{customer_ref.removeprefix('cust-')}-{index}"
    when = now - timedelta(days=HISTORY_DAYS_AGO)
    amount = HISTORY_REFUND_PAISE
    claim_type = "damaged_or_wrong_item" if unprovable else "not_delivered"
    delivered_at = when - timedelta(days=2) if unprovable else None
    # Comfortably past the 3-day grace, so a non-delivery claim holds.
    promised_at = when - timedelta(days=10)

    _customer(conn, tenant_id, customer_ref)
    with conn.cursor() as cur:
        cur.execute(
            "insert into shop.orders (tenant_id, order_ref, customer_ref, placed_at, "
            "promised_delivery_at, status) values (%s, %s, %s, %s, %s, 'refunded') "
            "on conflict (tenant_id, order_ref) do nothing",
            (tenant_id, order_ref, customer_ref, when - timedelta(days=15), promised_at),
        )
        if delivered_at is not None:
            cur.execute(
                "insert into shop.shipment_events (tenant_id, event_ref, order_ref, kind, "
                "occurred_at) values (%s, %s, %s, 'delivered', %s) "
                "on conflict (tenant_id, event_ref) do nothing",
                (tenant_id, f"evt-h-{order_ref}-delivered", order_ref, delivered_at),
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

    # The records as a gather stage would have stored them, so the audit can
    # re-derive this refund the same way it re-derives a real one.
    artifacts.save_case_file(
        conn,
        tenant_id,
        ticket_id,
        {
            "order_ref": order_ref,
            "order": {
                "tenant_id": tenant_id,
                "order_ref": order_ref,
                "customer_ref": customer_ref,
                "currency": "INR",
                "status": "refunded",
                "placed_at": (when - timedelta(days=15)).isoformat(),
                "promised_delivery_at": promised_at.isoformat(),
                "cancelled_before_dispatch": False,
                "lines": [
                    {"line_id": "L1", "description": "Earlier purchase", "amount_paise": amount}
                ],
                "payments": [
                    {
                        "payment_ref": f"pay-h-{order_ref}",
                        "amount_paise": amount,
                        "captured": True,
                        "captured_at": (when - timedelta(days=15)).isoformat(),
                    }
                ],
                "external_refunded_paise": 0,
            },
            "shipment_events": (
                []
                if delivered_at is None
                else [{"kind": "delivered", "occurred_at": delivered_at.isoformat()}]
            ),
            "records_unavailable": False,
            "seen_at": when.isoformat(),
        },
    )
    artifacts.save_assessment(
        conn,
        tenant_id,
        ticket_id,
        claim_type=claim_type,
        line_item_ids=("L1",),
        contradiction=False,
        needs_human=False,
        summary="seeded history",
        model_id="seed",
        prompt_version="seed",
    )

    with conn.cursor() as cur:
        cur.execute(
            "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
            "money_mode, policy_version, reason, line_item_ids, created_at) "
            "values (%s, %s, 'refund', %s, 'INR', 'simulated', %s, %s, %s, %s) returning id",
            (
                tenant_id,
                ticket_id,
                amount,
                policy_version,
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
    conn: DbConnection,
    tenant_id: str,
    history: dict[str, Any],
    now: datetime,
    policy_version: str,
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
                policy_version=policy_version,
            )
            made += 1
    return made


def _one_ticket(conn: DbConnection, tenant_id: str, ticket: dict[str, Any]) -> None:
    """Create one development ticket exactly the way `POST /tickets` would.

    Through `intake`, not with its own insert. Two reasons, and the second is
    the one that bit: there is one definition of what a new ticket is, so the
    seeder cannot drift from the API -- and `intake` creates the six stage
    rows. The first version wrote the ticket alone, which made all 30 of them
    invisible to the worker: `nivaranam check` said "work waiting 0 stages"
    with thirty pending tickets sitting in the table.
    """
    order_ref = ticket["order_ref"]
    tickets.intake(
        conn,
        tenant_id=tenant_id,
        customer_ref=str(ticket["customer_ref"]),
        order_ref=None if order_ref is None else str(order_ref),
        subject=str(ticket["subject"]),
        body=str(ticket["body"]),
        source="seed",
        data_origin="synthetic",
        external_id=str(ticket["id"]),
    )


def seed_store(
    conn: DbConnection,
    now: datetime | None = None,
    *,
    ticket_set: TicketSet = DEV_SET,
) -> SeedReport:
    """The records a ticket is judged against, and nothing that is judged.

    Tenant, policy limits, the `shop` orders, and the prior refunds that give
    some customers a history. No tickets, so the queue stays empty.

    This is split from `seed_tickets` because the two are wanted separately
    far more often than together. A test that needs ORD-1001 to exist needs
    the records; handing it thirty other tickets as well puts thirty pieces of
    live work in the queue, and anything that then drains the queue acts on
    all of them. That is what happened: once `_one_ticket` started going
    through `intake`, the five end-to-end tests that assert "this produced
    exactly one reply" were reading twenty, because the drain had quietly
    worked the whole development set as well as the ticket under test.
    """
    now = now or datetime.now(tz=UTC)

    orders_doc = json.loads(ticket_set.orders.read_text(encoding="utf-8"))
    tickets_doc = json.loads(ticket_set.tickets.read_text(encoding="utf-8"))

    tenant_id = _tenant(conn, orders_doc["tenant"])
    if str(tickets_doc["tenant_id"]) != tenant_id:
        raise RefusedToSeed(
            f"the two seed files disagree about the tenant: "
            f"{tenant_id!r} and {tickets_doc['tenant_id']!r}"
        )

    policy_version = _policy_version(conn, tickets_doc["policy"])

    for order in orders_doc["orders"]:
        _one_order(conn, tenant_id, order, now)

    history_refunds = _history(
        conn, tenant_id, orders_doc.get("customer_refund_history", {}), now, policy_version
    )

    return SeedReport(
        tenant_id=tenant_id,
        orders=len(orders_doc["orders"]),
        tickets=0,
        history_refunds=history_refunds,
        set_name=ticket_set.name,
    )


def seed_tickets(conn: DbConnection, *, ticket_set: TicketSet = DEV_SET) -> int:
    """One set's labelled tickets, as live work. Safe to run twice.

    Each goes in through `intake`, so each arrives with its six pending stage
    rows and the worker can pick it up -- which is the point of seeding them.
    Needs `seed_store` to have run: the tickets name orders and customers.
    """
    tickets_doc = json.loads(ticket_set.tickets.read_text(encoding="utf-8"))
    tenant_id = str(tickets_doc["tenant_id"])
    for ticket in tickets_doc["tickets"]:
        _one_ticket(conn, tenant_id, ticket)
    return len(tickets_doc["tickets"])


def seed(
    conn: DbConnection,
    now: datetime | None = None,
    *,
    ticket_set: TicketSet = DEV_SET,
) -> SeedReport:
    """Load one set's store and its tickets. Safe to run twice.

    What `nivaranam seed` runs: a database someone can start the app against
    and immediately see the set being worked. The default is the development
    set, so every existing caller and test means what it meant before.
    """
    report = seed_store(conn, now, ticket_set=ticket_set)
    return replace(report, tickets=seed_tickets(conn, ticket_set=ticket_set))

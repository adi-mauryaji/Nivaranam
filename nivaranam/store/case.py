"""Our own side of a case: what Nivaranam has already refunded.

The store knows what was ordered, charged, shipped and refunded by hand. We
know what Nivaranam itself refunded. Policy needs both, and they meet in
`pipeline/mapping.py` -- not here, and not in the records adapter.

Keeping the two apart is not ceremony. In `live-shopify` the store's side
becomes an HTTP call to a company that has never heard of our tables, and
anything that had quietly joined across the two would have to be rewritten
under time pressure, with money moving.

Nothing in this module imports `policy/`. The blueprint's import table says
`store/` may use `ports` and psycopg only, and a test walks the source to
check it. So these functions return plain counts, and the policy's value
types are built one layer up.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from nivaranam.store.db import DbConnection
from nivaranam.store.rebuild import COUNTED_STATES


@dataclass(frozen=True, slots=True)
class LedgerFacts:
    """Everything our own tables contribute to one decision.

    Gathered in one place so the mapping layer makes a single call and cannot
    read half of it. Every field here is counted from rows, never stored as a
    running total, so `rebuild` stays the single arbiter of each number.
    """

    #: What Nivaranam has refunded on this order.
    our_refunded_paise: int = 0
    #: Which of its lines we have already paid for. H4 reads this.
    our_refunded_line_ids: tuple[str, ...] = ()
    #: This customer's refunds inside the policy's window. S4 reads this.
    refunds_in_window: int = 0
    #: Of those, the ones that spent the unprovable allowance. S2 reads this.
    unprovable_refunds_in_window: int = 0
    #: The store's unprovable spend today, UTC. S2 reads this too.
    unprovable_today_paise: int = 0


def ensure_ledger(
    conn: DbConnection,
    *,
    tenant_id: str,
    order_ref: str,
    customer_ref: str,
    currency: str,
    captured_paise: int,
    external_refunded_paise: int,
) -> None:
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
            (tenant_id, customer_ref),
        )
        cur.execute(
            "insert into order_ledger (tenant_id, order_ref, customer_ref, currency, "
            "captured_paise, external_refunded_paise) values (%s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, order_ref) do update set "
            "captured_paise = excluded.captured_paise, "
            "external_refunded_paise = excluded.external_refunded_paise, "
            "updated_at = now()",
            (
                tenant_id,
                order_ref,
                customer_ref,
                currency,
                captured_paise,
                external_refunded_paise,
            ),
        )


def load_ledger_facts(
    conn: DbConnection,
    *,
    tenant_id: str,
    customer_ref: str,
    order_ref: str | None,
    now: datetime,
    customer_refund_window_days: int,
    unprovable_window_days: int,
) -> LedgerFacts:
    """Every number our tables contribute, read fresh.

    Deliberately not cached. A stale refund count is how a fourth refund gets
    through S4, and the read costs three indexed queries.
    """
    states = list(COUNTED_STATES)

    with conn.cursor() as cur:
        ours = 0
        our_lines: tuple[str, ...] = ()

        if order_ref is not None:
            cur.execute(
                "select coalesce(refunded_paise, 0) as total from order_ledger "
                "where tenant_id = %s and order_ref = %s",
                (tenant_id, order_ref),
            )
            row = cur.fetchone()
            ours = int(row["total"]) if row else 0

            # No state filter, and that is deliberate: `refund_line` holds a
            # row only while the refund's money counts. `refunds.release`
            # deletes the rows of a refund the gateway definitely refused, in
            # the same transaction as the state change, and `rebuild` removes
            # any that an older version left behind. One mechanism, named
            # here so the missing filter does not read like an oversight.
            cur.execute(
                "select line_id from refund_line where tenant_id = %s and order_ref = %s "
                "order by line_id",
                (tenant_id, order_ref),
            )
            our_lines = tuple(r["line_id"] for r in cur.fetchall())

        # Counted from `refund` rows and nothing else, so there is no second
        # place a count could drift. `order_ledger` is joined only to find out
        # whose order each refund was on -- `refund` deliberately does not
        # carry `customer_ref`, because then it could disagree with the ledger.
        #
        # Only refunds that count as money out are counted, the same three
        # states `rebuild` uses. A refund the gateway definitely refused never
        # happened and must not hold a later claim against the customer.
        cur.execute(
            "select "
            "  count(*) filter (where r.created_at >= %s) as refunds, "
            "  count(*) filter (where r.unprovable and r.created_at >= %s) as unprovable "
            "from refund r "
            "join order_ledger o on o.tenant_id = r.tenant_id and o.order_ref = r.order_ref "
            "where r.tenant_id = %s and o.customer_ref = %s and r.state = any(%s)",
            (
                now - timedelta(days=customer_refund_window_days),
                now - timedelta(days=unprovable_window_days),
                tenant_id,
                customer_ref,
                states,
            ),
        )
        history = cur.fetchone()

        # The day is UTC, matching `rebuild`. A store spanning midnight in its
        # own timezone would need its own column; one timezone for every store
        # is a simplification this phase makes on purpose, and `rebuild` would
        # catch it the moment the two disagreed.
        cur.execute(
            "select unprovable_refunded_paise as spent from daily_budget "
            "where tenant_id = %s and day = (%s at time zone 'UTC')::date",
            (tenant_id, now),
        )
        day = cur.fetchone()

    return LedgerFacts(
        our_refunded_paise=ours,
        our_refunded_line_ids=our_lines,
        refunds_in_window=int(history["refunds"]) if history else 0,
        unprovable_refunds_in_window=int(history["unprovable"]) if history else 0,
        unprovable_today_paise=int(day["spent"]) if day else 0,
    )

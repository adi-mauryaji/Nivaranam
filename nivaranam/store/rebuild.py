"""Rebuilding derived state from the rows it was derived from.

Three counters are derived, and two of them guard money:

  * `order_ledger.refunded_paise` -- the counter behind H3
  * `daily_budget.unprovable_refunded_paise` -- the counter behind S2
  * `ticket.status` -- for listing only, nothing depends on it

Run the rebuild with the worker stopped. The first two counters are read
inside the refund transaction, and recomputing them under a running worker
would race the thing they protect.

`--check` changes nothing and reports disagreements. A disagreement is not a
cosmetic drift: it means the counter that decides whether a refund fits no
longer matches the refunds that exist.

Which refund states count as money out: everything but `failed`. Only a
definite `failed` releases a reservation, so only `failed` is excluded. A
timeout is `unknown`, and `unknown` money is treated as spent until a gateway
lookup says otherwise; `accepted` money has certainly left, the gateway simply
has not finished with it.
"""

from dataclasses import dataclass, field

import psycopg

from nivaranam.store.db import DbConnection

COUNTED_STATES = ("reserved", "accepted", "succeeded", "unknown")


@dataclass(frozen=True, slots=True)
class Disagreement:
    counter: str
    key: str
    stored: int | str
    computed: int | str

    def __str__(self) -> str:
        return f"{self.counter} {self.key}: stored {self.stored}, rows say {self.computed}"


@dataclass(frozen=True, slots=True)
class RebuildReport:
    disagreements: tuple[Disagreement, ...] = field(default=())
    repaired: int = 0

    @property
    def agrees(self) -> bool:
        return not self.disagreements


def rebuild(conn: DbConnection, *, check_only: bool = False) -> RebuildReport:
    """Recompute every derived counter. With `check_only`, write nothing."""
    found: list[Disagreement] = []
    repaired = 0

    for recompute in (_order_ledger, _daily_budget, _ticket_status):
        disagreements, fixed = recompute(conn, check_only=check_only)
        found.extend(disagreements)
        repaired += fixed

    if check_only:
        conn.rollback()
    else:
        conn.commit()

    return RebuildReport(disagreements=tuple(found), repaired=repaired)


def _order_ledger(
    conn: DbConnection, *, check_only: bool
) -> tuple[list[Disagreement], int]:
    """H3's counter, from refund rows. `external_refunded_paise` is not derived
    from anything here -- it comes from the store's own order record and is
    refreshed by the records adapter, not by this command."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select l.tenant_id,
                   l.order_ref,
                   l.refunded_paise as stored,
                   coalesce(sum(r.amount_paise) filter (where r.state = any(%s)), 0) as computed
            from order_ledger l
            left join refund r
              on r.tenant_id = l.tenant_id and r.order_ref = l.order_ref
            group by l.tenant_id, l.order_ref, l.refunded_paise
            having l.refunded_paise
                   <> coalesce(sum(r.amount_paise) filter (where r.state = any(%s)), 0)
            """,
            (list(COUNTED_STATES), list(COUNTED_STATES)),
        )
        rows = cur.fetchall()

        disagreements = [
            Disagreement(
                counter="order_ledger.refunded_paise",
                key=f"{row['tenant_id']}/{row['order_ref']}",
                stored=int(row["stored"]),
                computed=int(row["computed"]),
            )
            for row in rows
        ]

        if check_only or not rows:
            return disagreements, 0

        for row in rows:
            cur.execute(
                "update order_ledger set refunded_paise = %s, updated_at = now() "
                "where tenant_id = %s and order_ref = %s",
                (int(row["computed"]), row["tenant_id"], row["order_ref"]),
            )

    return disagreements, len(rows)


def _daily_budget(
    conn: DbConnection, *, check_only: bool
) -> tuple[list[Disagreement], int]:
    """S2's counter, from refund rows marked unprovable.

    The day is taken in UTC, matching the container's TZ, so a refund does not
    land in two different days depending on who asks.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            select b.tenant_id,
                   b.day,
                   b.unprovable_refunded_paise as stored,
                   coalesce((
                       select sum(r.amount_paise)
                       from refund r
                       where r.tenant_id = b.tenant_id
                         and r.unprovable
                         and r.state = any(%s)
                         and (r.created_at at time zone 'UTC')::date = b.day
                   ), 0) as computed
            from daily_budget b
            """,
            (list(COUNTED_STATES),),
        )
        rows = [r for r in cur.fetchall() if int(r["stored"]) != int(r["computed"])]

        disagreements = [
            Disagreement(
                counter="daily_budget.unprovable_refunded_paise",
                key=f"{row['tenant_id']}/{row['day']}",
                stored=int(row["stored"]),
                computed=int(row["computed"]),
            )
            for row in rows
        ]

        if check_only or not rows:
            return disagreements, 0

        for row in rows:
            cur.execute(
                "update daily_budget set unprovable_refunded_paise = %s, updated_at = now() "
                "where tenant_id = %s and day = %s",
                (int(row["computed"]), row["tenant_id"], row["day"]),
            )

    return disagreements, len(rows)


# Derived purely for listing. Ordered so the first matching case wins.
#: `ticket.status` is derived from `ticket_stage` and cached on the ticket so
#: a listing needs no join. This is the single definition of that derivation:
#: the worker calls `store.tickets.refresh_status` to keep the cache fresh
#: after every stage, and `rebuild` uses the same expression to check it. Two
#: copies of this `case` would be two answers to "is this ticket done?", and
#: the whole truth-vs-derived section of the blueprint exists to stop that.
STATUS_EXPRESSION = """
      case
        when count(s.id) = 0 then 'pending'
        when count(*) filter (where s.status = 'failed') > 0 then 'failed'
        when count(*) filter (where s.status not in ('done', 'skipped')) = 0 then 'done'
        when count(*) filter (where s.stage = 'approve' and s.status = 'pending') > 0
             and count(*) filter (where s.stage = 'decide' and s.status = 'done') > 0
             then 'awaiting_approval'
        when count(*) filter (where s.status = 'running') > 0 then 'running'
        else 'pending'
      end
"""

_STATUS_SQL = f"""
select t.tenant_id,
       t.id,
       t.status as stored,
       {STATUS_EXPRESSION} as computed
from ticket t
left join ticket_stage s on s.tenant_id = t.tenant_id and s.ticket_id = t.id
group by t.tenant_id, t.id, t.status
"""


def _ticket_status(
    conn: DbConnection, *, check_only: bool
) -> tuple[list[Disagreement], int]:
    with conn.cursor() as cur:
        cur.execute(_STATUS_SQL)
        rows = [r for r in cur.fetchall() if r["stored"] != r["computed"]]

        disagreements = [
            Disagreement(
                counter="ticket.status",
                key=f"{row['tenant_id']}/{row['id']}",
                stored=str(row["stored"]),
                computed=str(row["computed"]),
            )
            for row in rows
        ]

        if check_only or not rows:
            return disagreements, 0

        for row in rows:
            cur.execute(
                "update ticket set status = %s where tenant_id = %s and id = %s",
                (row["computed"], row["tenant_id"], row["id"]),
            )

    return disagreements, len(rows)

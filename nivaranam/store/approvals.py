"""Who is waiting for a person, asked in one place.

Three doors ask this question now -- the JSON API, the desk, and Phase 4's
read-only MCP server -- and it has already been answered two ways in this
repository. `reports/m13.py` counted decisions whose `outcome` is `human` and
reported twelve cases where the desk showed eleven, because **a ticket that
names no order reaches a person (ADR-014) and has no `approve` stage to
answer**: its approve stage is skipped, so there is nothing on the desk to
press a button on.

Waiting therefore means both conditions at once: a `human` decision that
nobody has answered, **and** a `pending` approve stage to answer it on. The
query lives here so the next door cannot invent a third version of it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nivaranam.store.db import DbConnection


@dataclass(frozen=True, slots=True)
class Waiting:
    """One case the desk is holding, as the queue knows it."""

    decision_id: int
    ticket_id: int
    customer_ref: str
    order_ref: str | None
    #: What the person is being asked to release. `decision.amount_paise` is
    #: zero on a `human` outcome (H5), so the proposed figure is the only one
    #: that can be shown.
    proposed_amount_paise: int
    reason: str
    findings: list[dict[str, Any]]
    line_item_ids: list[str]
    body: str


def waiting_for_a_person(conn: DbConnection, tenant_id: str) -> list[Waiting]:
    """Oldest ticket first, which is the order the desk answers them in."""
    with conn.cursor() as cur:
        cur.execute(
            "select d.id as decision_id, d.ticket_id, d.proposed_amount_paise, d.reason, "
            "       d.findings, d.line_item_ids, t.customer_ref, t.order_ref, t.body "
            "from decision d "
            "join ticket t on t.tenant_id = d.tenant_id and t.id = d.ticket_id "
            "join ticket_stage s on s.tenant_id = d.tenant_id and s.ticket_id = d.ticket_id "
            "     and s.stage = 'approve' "
            "left join approval a on a.tenant_id = d.tenant_id and a.decision_id = d.id "
            "where d.tenant_id = %s and d.outcome = 'human' and a.id is null "
            "  and s.status = 'pending' "
            "order by t.created_at",
            (tenant_id,),
        )
        rows = cur.fetchall()

    return [
        Waiting(
            decision_id=int(row["decision_id"]),
            ticket_id=int(row["ticket_id"]),
            customer_ref=row["customer_ref"],
            order_ref=row["order_ref"],
            proposed_amount_paise=int(row["proposed_amount_paise"]),
            reason=row["reason"],
            findings=list(row["findings"] or []),
            line_item_ids=list(row["line_item_ids"]),
            body=row["body"],
        )
        for row in rows
    ]

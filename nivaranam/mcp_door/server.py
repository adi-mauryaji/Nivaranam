"""Phase 4: a read-only door for outside clients. It cannot spend anything.

The blueprint's ADR-6 is the whole shape of this package: *MCP appears only as
an optional read-only door*, because Nivaranam's own code can call its own
functions directly, and a protocol between two parts of one program only
widens what an attacker can reach. So this server has three tools, all reads,
and **no approve and no refund tool** -- `READ_ONLY_TOOLS` names the surface
and `tests/test_mcp.py` fails if anything is added to it.

The three reads are the ones the HTTP API already serves, through the same
store functions rather than through HTTP: a case, the explanation behind a
decision, and the queue waiting for a person. An outside client therefore sees
exactly what the desk sees and can do none of what the desk can do.

What it is not: a second place where policy lives. Nothing here computes an
amount or decides anything -- every figure it returns was written by the
pipeline when the decision was made.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from nivaranam.store import artifacts
from nivaranam.store import tickets as queue
from nivaranam.store.approvals import waiting_for_a_person
from nivaranam.store.db import connection
from nivaranam.store.tickets import StageStatus

#: The entire tool surface. Phase 4 is read-only by decision (blueprint
#: ADR-6), and this tuple is what the test asserts against, so a write tool
#: cannot arrive quietly.
READ_ONLY_TOOLS = ("get_case", "explain_decision", "list_approvals")

#: Both hints are true of every tool here: nothing is written, and asking
#: twice returns the same answer unless the pipeline moved on in between.
READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True)


class StageState(BaseModel):
    """One of the six stages, as the queue recorded it."""

    stage: str
    status: str
    attempt: int
    error_code: str | None


class Case(BaseModel):
    """A ticket and what the pipeline did with it."""

    ticket_id: int
    status: str
    customer_ref: str
    order_ref: str | None
    subject: str
    created_at: datetime
    stages: list[StageState]
    #: Stages that failed, named rather than left out -- a quiet omission
    #: reads as "nothing went wrong", which is a different claim.
    degraded: list[StageState]
    outcome: str | None
    amount_paise: int | None


class Explanation(BaseModel):
    """Why a ticket ended the way it did, with the gaps named."""

    ticket_id: int
    #: Artefacts the store does not have. An explanation with a silently
    #: absent case file reads as "there was nothing to see" rather than
    #: "we did not keep it".
    missing: list[str]
    case_file: dict[str, Any] | None
    assessment: dict[str, Any] | None
    decision: dict[str, Any] | None
    versions: dict[str, Any]


class WaitingCase(BaseModel):
    """One case on the desk, and what it is waiting on."""

    decision_id: int
    ticket_id: int
    customer_ref: str
    order_ref: str | None
    #: What a person is being asked to release. Zero never appears here as an
    #: amount a rule allowed: a `human` decision carries no amount (H5), so
    #: this is the figure the policy proposed.
    proposed_amount_paise: int
    reason: str
    waiting_because: list[str]
    line_item_ids: list[str]


class Queue(BaseModel):
    """Everything waiting for a person, oldest first."""

    waiting: int
    cases: list[WaitingCase]


def build_server(system: Any) -> MCPServer:
    """Build the door around one already-composed system.

    `system` is whatever `bootstrap.build()` returned and is typed `Any` for
    the same reason `web/create_app` types it that way: this package must not
    import the composition root, and a default of `build()` would reverse the
    arrow. A tool that composed its own system could answer about a different
    profile than the worker is running under.
    """
    resolved = system
    settings = resolved.settings

    mcp = MCPServer(
        name="nivaranam",
        title="Nivaranam refund desk (read-only)",
        version="0.1.0",
        instructions=(
            "Read-only access to one Nivaranam store: "
            f"profile {settings.profile}, money mode {settings.money_mode.value}, "
            f"tenant {settings.tenant_id}. "
            "Three tools, all reads: get_case, explain_decision, list_approvals. "
            "There is deliberately no tool that approves a refund, sends money, "
            "creates a ticket or writes anything -- approving is a person's job on "
            "the desk, and this door exists so outside clients can read the record "
            "without being able to change it. Every amount returned was computed by "
            "the policy when the decision was made; nothing here recomputes one."
        ),
    )

    def _stages(conn: Any, ticket_id: int) -> list[StageState]:
        return [
            StageState(
                stage=s.stage.value,
                status=s.status.value,
                attempt=s.attempt,
                error_code=s.error_code,
            )
            for s in queue.stages_of(conn, settings.tenant_id, ticket_id)
        ]

    @mcp.tool(
        title="Get a case",
        description=(
            "The ticket, its six stages and the decision, if one was reached. "
            "`degraded` is empty when nothing failed."
        ),
        annotations=READ_ONLY,
    )
    def get_case(ticket_id: int) -> Case:
        with connection(settings.database_url) as conn:
            ticket = queue.get_ticket(conn, settings.tenant_id, ticket_id)
            if ticket is None:
                raise ValueError(f"no such ticket: {ticket_id}")

            stages = _stages(conn, ticket_id)
            decision = artifacts.load_decision(conn, settings.tenant_id, ticket_id)

        return Case(
            ticket_id=ticket.id,
            status=ticket.status,
            customer_ref=ticket.customer_ref,
            order_ref=ticket.order_ref,
            subject=ticket.subject,
            created_at=ticket.created_at,
            stages=stages,
            degraded=[s for s in stages if s.status == StageStatus.FAILED.value],
            outcome=None if decision is None else decision.outcome,
            amount_paise=None if decision is None else decision.amount_paise,
        )

    @mcp.tool(
        title="Explain a decision",
        description=(
            "What the records said, what the investigator returned and which "
            "rules decided it. Parts the store does not have are listed in "
            "`missing` rather than omitted."
        ),
        annotations=READ_ONLY,
    )
    def explain_decision(ticket_id: int) -> Explanation:
        with connection(settings.database_url) as conn:
            tenant = settings.tenant_id
            if queue.get_ticket(conn, tenant, ticket_id) is None:
                raise ValueError(f"no such ticket: {ticket_id}")

            case_file = artifacts.load_case_file(conn, tenant, ticket_id)
            assessment = artifacts.load_assessment(conn, tenant, ticket_id)
            decision = artifacts.load_decision(conn, tenant, ticket_id)

        return Explanation(
            ticket_id=ticket_id,
            missing=[
                name
                for name, value in (
                    ("case_file", case_file),
                    ("assessment", assessment),
                    ("decision", decision),
                )
                if value is None
            ],
            case_file=case_file,
            assessment=None if assessment is None else asdict(assessment),
            decision=None
            if decision is None
            else {
                "outcome": decision.outcome,
                "amount_paise": decision.amount_paise,
                "reason": decision.reason,
                "findings": decision.findings,
                "line_item_ids": list(decision.line_item_ids),
                "policy_version": decision.policy_version,
            },
            versions={
                "policy": resolved.limits.version,
                "pipeline": queue.PIPELINE_VERSION,
                "investigator": settings.investigator,
                "model": settings.llm_model,
            },
        )

    @mcp.tool(
        title="List approvals waiting",
        description=(
            "Cases waiting for a person, oldest first: a `human` decision "
            "nobody has answered and a pending approve stage to answer it on. "
            "Reading this changes nothing -- answering happens on the desk."
        ),
        annotations=READ_ONLY,
    )
    def list_approvals() -> Queue:
        with connection(settings.database_url) as conn:
            rows = waiting_for_a_person(conn, settings.tenant_id)

        cases = [
            WaitingCase(
                decision_id=row.decision_id,
                ticket_id=row.ticket_id,
                customer_ref=row.customer_ref,
                order_ref=row.order_ref,
                proposed_amount_paise=row.proposed_amount_paise,
                reason=row.reason,
                waiting_because=[str(f["code"]) for f in row.findings],
                line_item_ids=row.line_item_ids,
            )
            for row in rows
        ]
        return Queue(waiting=len(cases), cases=cases)

    return mcp

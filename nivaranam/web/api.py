"""The HTTP surface. Intake, the read path, and health.

Four things are deliberately absent and worth naming, because their absence
is the design:

- **No route moves money.** `POST /tickets` creates a ticket; the worker does
  everything else. An HTTP request cannot reach `reserve_refund`, so a flood
  of requests costs database rows and nothing more.
- **No route takes an amount.** There is no field for one anywhere in this
  file, which is the same property the `RefundGateway` port has.
- **No route takes a destination.** A refund can only go back to the payment
  it came from.
- **No login, and therefore no listening on a public address.** Phase 0 has
  no reviewer login, so `bootstrap.py` refuses to bind `local-free` to
  anything but 127.0.0.1. The approval route exists and is reachable only
  from this machine.

The read path shows failures rather than hiding them: `degraded` lists every
stage that failed with its error code, and `/explain` names the parts it
could not find instead of leaving them out.
"""

from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, TypeAlias

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from nivaranam.store import artifacts
from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection, connection
from nivaranam.store.tickets import Stage, StageStatus


class NewTicket(BaseModel):
    """What intake accepts. Note what is not here: any amount, any outcome.

    `data_origin` decides whether this ticket may ever be sent to a free-tier
    model at all, so it is required rather than defaulted -- a caller that
    forgets gets an error, not permission.
    """

    model_config = ConfigDict(extra="forbid")

    customer_ref: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20_000)
    subject: str = Field(default="", max_length=500)
    order_ref: str | None = Field(default=None, max_length=200)
    source: str = Field(default="api", max_length=50)
    data_origin: Literal["synthetic", "real"]
    #: A repeated external id returns the first ticket rather than making a
    #: second one, so a webhook delivered twice cannot become two refunds.
    external_id: str | None = Field(default=None, max_length=200)


class TicketCreated(BaseModel):
    ticket_id: int
    status: str
    created: bool


class Degraded(BaseModel):
    stage: str
    error_code: str


def _current(request: Request) -> Any:
    """The system this app was built around. Never a newly composed one."""
    return request.app.state.system


def _db(request: Request) -> Iterator[DbConnection]:
    """One connection per request, closed when the request ends."""
    with connection(request.app.state.system.settings.database_url) as conn:
        yield conn


#: Route parameter aliases. Module level rather than inside `create_app`,
#: because a name bound inside a function is a variable and not a type, and
#: annotating with one is invisible to a type checker -- eleven routes were
#: being read as untyped.
Db: TypeAlias = Annotated[DbConnection, Depends(_db)]
Sys: TypeAlias = Annotated[Any, Depends(_current)]


def create_app(system: Any) -> FastAPI:
    """Build the app around one already-composed system.

    `system` is whatever `bootstrap.build()` returned, and is typed `Any`
    on purpose: `web/` must not import the composition root. The arrow runs
    one way -- bootstrap builds the app, the app never builds a system -- and
    a default of `build()` here would reverse it, so there is no default. A
    route that composed its own would open a connection per request and could
    resolve a different profile than the worker is running under.
    """
    resolved = system

    app = FastAPI(
        title="Nivaranam",
        summary="Refund and dispute tickets, decided inside limits the model cannot change.",
        version="0.1.0",
    )
    app.state.system = resolved


    @app.post("/tickets", status_code=201)
    def post_ticket(payload: Annotated[NewTicket, Body()], conn: Db, system: Sys) -> TicketCreated:
        """Create a ticket and its six stage rows. One insert, one transaction."""
        if payload.data_origin == "real" and not system.settings.llm_allows_real_data:
            # The blueprint's §11 restriction. A real complaint is accepted,
            # but it must be investigated by `keyword_rules`, which sends
            # nothing to any provider. Refusing the ticket outright would lose
            # a real customer's message to protect a free tier.
            if system.settings.investigator != "keyword_rules":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "this profile may not send real customer text to a model; "
                        "set investigator = keyword_rules to accept real tickets"
                    ),
                )

        ticket, created = queue.intake(
            conn,
            tenant_id=system.settings.tenant_id,
            customer_ref=payload.customer_ref,
            order_ref=payload.order_ref,
            subject=payload.subject,
            body=payload.body,
            source=payload.source,
            data_origin=payload.data_origin,
            external_id=payload.external_id,
        )
        conn.commit()
        return TicketCreated(ticket_id=ticket.id, status=ticket.status, created=created)

    @app.get("/tickets/{ticket_id}")
    def get_ticket(ticket_id: int, conn: Db, system: Sys) -> dict[str, Any]:
        """The ticket and its stages. `degraded` empty means nothing failed."""
        tenant = system.settings.tenant_id
        ticket = queue.get_ticket(conn, tenant, ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="no such ticket")

        stages = queue.stages_of(conn, tenant, ticket_id)
        decision = artifacts.load_decision(conn, tenant, ticket_id)

        return {
            "ticket_id": ticket.id,
            "status": ticket.status,
            "customer_ref": ticket.customer_ref,
            "order_ref": ticket.order_ref,
            "created_at": ticket.created_at,
            "stages": [
                {
                    "stage": s.stage.value,
                    "status": s.status.value,
                    "attempt": s.attempt,
                    "error_code": s.error_code,
                }
                for s in stages
            ],
            "degraded": [
                Degraded(stage=s.stage.value, error_code=s.error_code or "unknown").model_dump()
                for s in stages
                if s.status is StageStatus.FAILED
            ],
            "outcome": None if decision is None else decision.outcome,
            "amount_paise": None if decision is None else decision.amount_paise,
        }

    @app.get("/tickets/{ticket_id}/explain")
    def explain(ticket_id: int, conn: Db, system: Sys) -> dict[str, Any]:
        """Why this happened. Missing parts are named, not left out.

        An explanation with a silently absent case file reads as "there was
        nothing to see", which is a different and much more comforting claim
        than "we did not keep it".
        """
        tenant = system.settings.tenant_id
        ticket = queue.get_ticket(conn, tenant, ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="no such ticket")

        case_file = artifacts.load_case_file(conn, tenant, ticket_id)
        assessment = artifacts.load_assessment(conn, tenant, ticket_id)
        decision = artifacts.load_decision(conn, tenant, ticket_id)

        missing = [
            name
            for name, value in (
                ("case_file", case_file),
                ("assessment", assessment),
                ("decision", decision),
            )
            if value is None
        ]

        return {
            "ticket_id": ticket_id,
            "missing": missing,
            "case_file": case_file,
            "assessment": None if assessment is None else asdict(assessment),
            "decision": None
            if decision is None
            else {
                "outcome": decision.outcome,
                "amount_paise": decision.amount_paise,
                "reason": decision.reason,
                "findings": decision.findings,
                "line_item_ids": list(decision.line_item_ids),
                "policy_version": decision.policy_version,
            },
            "versions": {
                "policy": system.limits.version,
                "pipeline": queue.PIPELINE_VERSION,
                "investigator": system.settings.investigator,
                "model": system.settings.llm_model,
            },
        }

    @app.get("/approvals")
    def approvals(conn: Db, system: Sys) -> list[dict[str, Any]]:
        """Tickets waiting for a person, with the reason each one is waiting."""
        tenant = system.settings.tenant_id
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
                (tenant,),
            )
            rows = cur.fetchall()

        return [
            {
                "decision_id": int(row["decision_id"]),
                "ticket_id": int(row["ticket_id"]),
                "customer_ref": row["customer_ref"],
                "order_ref": row["order_ref"],
                # What they are being asked about. `amount_paise` is zero on a
                # `human` decision (H5) and could not be shown here.
                "amount_paise": int(row["proposed_amount_paise"]),
                "reason": row["reason"],
                "waiting_because": [f["code"] for f in (row["findings"] or [])],
                "findings": row["findings"],
                "line_item_ids": list(row["line_item_ids"]),
            }
            for row in rows
        ]

    @app.post("/approvals/{decision_id}")
    def answer_approval(
        decision_id: int,
        payload: Annotated[dict[str, Any], Body()],
        conn: Db,
        system: Sys,
    ) -> dict[str, Any]:
        """Record a reviewer's answer. Does not move money: the worker does.

        A reviewer can only waive the soft rules they were shown. The refund
        stage re-runs the whole policy on fresh records before paying, and a
        hard rule or a changed record voids the approval -- which is why this
        route can afford to be this small.
        """
        approved = bool(payload.get("approved"))
        reviewer = str(payload.get("reviewer") or "unnamed")
        note = str(payload.get("note") or "")

        tenant = system.settings.tenant_id
        recorded = artifacts.save_approval(
            conn, tenant, decision_id, reviewer=reviewer, approved=approved, note=note
        )

        if recorded:
            # The `approve` stage is parked, waiting to look again. An answer
            # arriving is the event it was waiting for, so wake it rather
            # than leaving a reviewer watching a page for the rest of the park.
            with conn.cursor() as cur:
                cur.execute(
                    "select ticket_id from decision where tenant_id = %s and id = %s",
                    (tenant, decision_id),
                )
                row = cur.fetchone()
            if row is not None:
                queue.wake(conn, tenant, int(row["ticket_id"]), Stage.APPROVE)

        conn.commit()

        if not recorded:
            # `approval_one_per_decision` refused. Two reviewers clicking at
            # once is ordinary, and which of them won must not decide whether
            # money moves.
            raise HTTPException(status_code=409, detail="this decision already has an answer")

        return {"decision_id": decision_id, "approved": approved, "reviewer": reviewer}

    @app.get("/health")
    def health(system: Sys) -> dict[str, Any]:
        """One line per adapter, plus the resolved profile with secrets masked."""
        checks = system.health()
        return {
            "ok": all(check.ok for check in checks),
            "profile": system.settings.profile,
            "money_mode": system.settings.money_mode.value,
            "database": system.settings.masked_database_url(),
            "checked_at": datetime.now(tz=UTC),
            "adapters": [check.model_dump() for check in checks],
        }

    return app

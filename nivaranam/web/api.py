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
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias
from urllib.parse import parse_qsl, quote

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from nivaranam.store import artifacts
from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection, connection
from nivaranam.store.import_csv import SHAPES, RefusedToImport, import_text
from nivaranam.store.tickets import Stage, StageStatus

#: Where the desk's templates live. Beside this module, not configurable: a
#: template path that could be pointed somewhere else is a way to turn
#: autoescape off by accident.
TEMPLATES = Path(__file__).parent / "templates"

#: **Autoescape is on, and this is the line that matters.** The blueprint
#: accepts jinja2 on the condition that the approval page escapes HTML
#: (section 12's dependency table says so in as many words), because that page
#: is where the customer's own words, the shop's own line descriptions and the
#: model's summary are finally shown to a person. `select_autoescape` is given
#: the extensions rather than `autoescape=True` so a future `.txt` template
#: for a reply body is not escaped into nonsense.
#:
#: A form field is **urlencoded, read as a raw body**, not a FastAPI `Form()`:
#: FastAPI requires `python-multipart` for any form parameter at all, and
#: adding a dependency for one textarea is a capability-registry decision
#: (ADR-003) rather than a convenience. Reading the body keeps every route in
#: this file synchronous, which is the other reason.
JINJA = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=select_autoescape(["html", "xml"]),
    undefined=__import__("jinja2").StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def rupees(paise: int | None) -> str:
    """Paise as rupees, for a person to read. Display only.

    Every amount in this system is whole paise in an integer, and this is the
    only place one is divided. It returns a string for that reason: a float
    rupee value that could travel back into a calculation is exactly the bug
    the integer discipline exists to prevent.
    """
    if paise is None:
        return ""
    sign = "-" if paise < 0 else ""
    whole, part = divmod(abs(int(paise)), 100)
    return f"{sign}\u20b9{whole:,}.{part:02d}"


def _form(body: bytes) -> dict[str, str]:
    """An urlencoded form body as a plain mapping. Last value of a repeat wins."""
    return dict(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))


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


def _record_answer(
    conn: DbConnection,
    system: Any,
    decision_id: int,
    *,
    approved: bool,
    reviewer: str,
    note: str,
) -> bool:
    """Record a reviewer's answer and wake the stage waiting on it.

    Shared by the JSON route and the desk page on purpose. Two code paths to a
    money-adjacent row is one path too many: the second would be the one that
    forgot to wake the stage, or forgot that `approval_one_per_decision` can
    refuse. False means the decision already had an answer.
    """
    tenant = system.settings.tenant_id
    recorded = artifacts.save_approval(
        conn, tenant, decision_id, reviewer=reviewer, approved=approved, note=note
    )

    if recorded:
        # The `approve` stage is parked, waiting to look again. An answer
        # arriving is the event it was waiting for, so wake it rather than
        # leaving a reviewer watching a page for the rest of the park.
        with conn.cursor() as cur:
            cur.execute(
                "select ticket_id from decision where tenant_id = %s and id = %s",
                (tenant, decision_id),
            )
            row = cur.fetchone()
        if row is not None:
            queue.wake(conn, tenant, int(row["ticket_id"]), Stage.APPROVE)

    conn.commit()
    return recorded


def _waiting_cases(conn: DbConnection, system: Any) -> list[dict[str, Any]]:
    """Everything the desk shows, with the store's records read first.

    One query for the queue, then the case file and assessment per ticket.
    The case file is what `gather` actually saw, not a fresh read: a reviewer
    must be shown the records the decision was made on, or they are answering
    a different question than the one the policy asked.
    """
    tenant = system.settings.tenant_id
    with conn.cursor() as cur:
        cur.execute(
            "select d.id as decision_id, d.ticket_id, d.proposed_amount_paise, d.reason, "
            "       d.findings, d.line_item_ids, t.customer_ref, t.order_ref "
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
        queued = cur.fetchall()

    cases: list[dict[str, Any]] = []
    for row in queued:
        ticket_id = int(row["ticket_id"])
        # Through `get_ticket` rather than off the row: there is no `subject`
        # column -- it is the body's first paragraph, and `store/tickets.py` is
        # the one place that knows it. A second splitter here would be a second
        # convention, disagreeing the first time either changed.
        ticket = queue.get_ticket(conn, tenant, ticket_id)
        records = artifacts.load_case_file(conn, tenant, ticket_id) or {}
        assessment = artifacts.load_assessment(conn, tenant, ticket_id)
        order = records.get("order") or None

        lines = [
            {
                "line_id": str(line.get("line_id", "")),
                "description": str(line.get("description", "")),
                "rupees": rupees(line.get("amount_paise")),
            }
            for line in (order or {}).get("lines", [])
        ]
        captured = sum(
            int(payment.get("amount_paise", 0))
            for payment in (order or {}).get("payments", [])
            if payment.get("captured")
        )

        cases.append(
            {
                "decision_id": int(row["decision_id"]),
                "ticket_id": ticket_id,
                "customer_ref": row["customer_ref"],
                "order_ref": row["order_ref"],
                "subject": "" if ticket is None else ticket.subject,
                "body": "" if ticket is None else ticket.body,
                "order": order,
                "lines": lines,
                "captured_rupees": rupees(captured),
                "external_refunded_rupees": (
                    rupees((order or {}).get("external_refunded_paise") or 0)
                    if (order or {}).get("external_refunded_paise")
                    else ""
                ),
                "shipment_events": records.get("shipment_events") or [],
                "records_unavailable": bool(records.get("records_unavailable")),
                "findings": row["findings"] or [],
                "reason": row["reason"],
                "line_item_ids": list(row["line_item_ids"]),
                # Zero on a `human` decision (H5), so it is only shown when the
                # policy did propose a figure.
                "proposed_rupees": (
                    rupees(row["proposed_amount_paise"]) if row["proposed_amount_paise"] else ""
                ),
                "summary": None if assessment is None else assessment.summary,
                "model_id": None if assessment is None else assessment.model_id,
            }
        )
    return cases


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
        if payload.data_origin == "real" and not system.deps.may_assess_real_text:
            # The blueprint's section 9 restriction. A real complaint is
            # accepted, but it must be investigated by `keyword_rules`, which
            # sends nothing to any provider. Refusing the ticket outright
            # would lose a real customer's message to protect a free tier.
            #
            # The answer comes off the composed system rather than being
            # worked out here: the `assess` stage enforces the same rule on a
            # ticket already in the queue, and two copies of one condition is
            # how the two enforcement points drift apart.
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

        recorded = _record_answer(
            conn, system, decision_id, approved=approved, reviewer=reviewer, note=note
        )

        if not recorded:
            # `approval_one_per_decision` refused. Two reviewers clicking at
            # once is ordinary, and which of them won must not decide whether
            # money moves.
            raise HTTPException(status_code=409, detail="this decision already has an answer")

        return {"decision_id": decision_id, "approved": approved, "reviewer": reviewer}

    # --- the desk ---------------------------------------------------------
    #
    # Build step 8's done-condition: a person can clear the human queue in a
    # browser. These are the only HTML routes in the project, and they add no
    # power -- every one of them goes through a function the JSON API already
    # used. A page that could do something `POST /approvals/{id}` cannot would
    # be a second way to touch an approval, and the second way is always the
    # one that forgets something.

    def _page(name: str, **context: Any) -> HTMLResponse:
        return HTMLResponse(
            JINJA.get_template(name).render(
                profile=resolved.settings.profile,
                money_mode=resolved.settings.money_mode.value,
                **context,
            )
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        """A seller who opens the port gets the desk, not a 404.

        Phase 0 is a decision desk someone runs on their own laptop, so the
        thing at the address they typed should be the thing they came for.
        307 rather than 303: this is not the result of anything, and a
        permanent redirect would be cached past any future change of mind.
        """
        return RedirectResponse("/desk", status_code=307)

    @app.get("/desk", response_class=HTMLResponse, include_in_schema=False)
    def desk(
        conn: Db,
        system: Sys,
        reviewer: str = "",
        answered: int | None = None,
        approved: int = 0,
        problem: str = "",
    ) -> HTMLResponse:
        """The queue. Order facts first, the model's summary last and labelled.

        The query parameters carry the result of the last answer, because this
        is a POST-redirect-GET: a reviewer who refreshes after approving must
        not be asked to approve again, and `approval_one_per_decision` would
        refuse the second anyway -- but being told "already answered" for your
        own refresh reads as a bug.
        """
        return _page(
            "desk.html",
            cases=_waiting_cases(conn, system),
            reviewer=reviewer,
            problem=problem,
            answered=(
                None
                if answered is None
                else {
                    "decision_id": answered,
                    "approved": bool(approved),
                    "reviewer": reviewer or "unnamed",
                }
            ),
        )

    # **Declared before `/desk/{decision_id}`, and that order is load-bearing.**
    # FastAPI matches in declaration order, so with the parameterised route
    # first a POST to /desk/import arrives as decision_id="import" and is
    # rejected as an unparseable integer.
    @app.get("/desk/import", response_class=HTMLResponse, include_in_schema=False)
    def import_page(problem: str = "", wrote: str = "") -> HTMLResponse:
        return _page("import.html", shapes=SHAPES, report=None, problem=problem, pasted="")

    @app.post("/desk/import", response_class=HTMLResponse, include_in_schema=False)
    def import_pasted(
        form: Annotated[bytes, Body(media_type="application/x-www-form-urlencoded")],
        conn: Db,
        system: Sys,
    ) -> HTMLResponse:
        """Import pasted CSV, or show why it was refused, with the text kept.

        Not a redirect, unlike the approval answer: a refusal has to come back
        with what was pasted still in the box, and a seller who refreshes an
        import is re-importing rows that are idempotent anyway.
        """
        pasted = _form(form).get("csv", "")
        try:
            report = import_text(conn, system.settings.tenant_id, pasted)
        except RefusedToImport as exc:
            conn.rollback()
            return _page(
                "import.html", shapes=SHAPES, report=None, problem=str(exc), pasted=pasted
            )
        conn.commit()
        return _page("import.html", shapes=SHAPES, report=report, problem="", pasted="")

    @app.post("/desk/{decision_id}", include_in_schema=False)
    def answer_on_the_desk(
        decision_id: int,
        form: Annotated[bytes, Body(media_type="application/x-www-form-urlencoded")],
        conn: Db,
        system: Sys,
    ) -> RedirectResponse:
        """Approve or refuse from the page, then redirect back to it.

        The two buttons share a name, so which one was pressed arrives as a
        value. Anything that is not exactly `approve` is treated as a refusal:
        a malformed answer must never be read as permission.
        """
        fields = _form(form)
        answer = fields.get("answer", "")
        if answer not in ("approve", "refuse"):
            return RedirectResponse(
                "/desk?problem=" + quote("that answer was neither approve nor refuse"),
                status_code=303,
            )

        reviewer = (fields.get("reviewer") or "").strip() or "unnamed"
        recorded = _record_answer(
            conn,
            system,
            decision_id,
            approved=answer == "approve",
            reviewer=reviewer,
            note=(fields.get("note") or "").strip(),
        )

        if not recorded:
            return RedirectResponse(
                "/desk?problem=" + quote(f"decision {decision_id} already had an answer"),
                status_code=303,
            )
        return RedirectResponse(
            f"/desk?answered={decision_id}&approved={int(answer == 'approve')}"
            f"&reviewer={quote(reviewer)}",
            status_code=303,
        )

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

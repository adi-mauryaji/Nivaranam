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
- **No route trusts a caller about who they are.** There is a login now
  (ADR-082): the signature on an approval is copied off the signed-in
  account, and `ReviewerAnswer` has no field for a name, so a body that
  supplies one is refused rather than overridden. `bootstrap.py` still
  refuses to bind `local-free` anywhere but 127.0.0.1 -- not for want of a
  login any more, but for want of TLS: this process serves plain HTTP, and a
  password crossing a network in the clear is worse than no password.

Open without a session: intake (`POST /tickets`), `GET /health`, the login
route itself, and the bundle -- the page has to load before anybody can sign
in through it. Everything else needs one, including the read-only routes,
because the queue carries customers' own messages and their order records.

The read path shows failures rather than hiding them: `degraded` lists every
stage that failed with its error code, and `/explain` names the parts it
could not find instead of leaving them out.

The desk a reviewer uses is a compiled client, served from `static/` by this
same process. There is no server-rendered page left: the routes at the bottom
hand out one built file and the client reads the same JSON anyone else can.
That is the point of the arrangement -- the desk has no private door into the
queue, so anything it can do, `curl` can do, and a test of the API is a test
of the desk's powers as well as its own.
"""

from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from nivaranam.store import artifacts, reviewers
from nivaranam.store import tickets as queue
from nivaranam.store.approvals import waiting_for_a_person
from nivaranam.store.db import DbConnection, connection
from nivaranam.store.import_csv import SHAPES, RefusedToImport, import_text
from nivaranam.store.tickets import Stage, StageStatus

#: Where `npm run build` puts the desk. Beside this module, not configurable:
#: a directory that could be pointed somewhere else is a way to serve a
#: different build than the one that was reviewed.
#:
#: It is **build output and git ignores it**, so a fresh clone serves
#: `_NO_BUNDLE` below until someone runs the build. That is deliberate: a
#: checked-in bundle is a second copy of the UI that nobody rebuilds.
STATIC = Path(__file__).parent / "static"

#: The session cookie's name. `HttpOnly` so an injected script cannot read it
#: -- this desk renders a customer's own words and a shop's own line
#: descriptions, which ADR-036 calls untrusted text -- and `SameSite=Lax` so
#: another site cannot make a reviewer's browser answer a case. Lax is the
#: defence for the POST; the JSON content type is a second one, since an HTML
#: form on another site cannot send it.
#:
#: Not `Secure`, because there is no TLS here. That is not a shortcut taken
#: and forgotten: it is the reason `bootstrap.py` still refuses to bind this
#: profile anywhere but 127.0.0.1, and the refusal says so.
SESSION_COOKIE = "nivaranam_session"

#: **Escaping is React's job now, and this is the line that replaces
#: autoescape.** The blueprint accepted jinja2 on the condition that the
#: approval page escapes HTML (section 12's dependency table says so in as
#: many words), because that page is where the customer's own words, the
#: shop's own line descriptions and the model's summary are finally shown to a
#: person. React escapes every text child by construction; the only way out is
#: `dangerouslySetInnerHTML`, so the condition is now "the desk's source
#: contains no such call", which a test greps for. jinja2 is gone from
#: `pyproject.toml` with it -- the move to a client cost a Node toolchain and
#: returned a Python dependency.
#:
#: The one string this module still writes as HTML is the constant below. It
#: interpolates nothing, so there is nothing in it to escape.
_NO_BUNDLE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nivaranam desk</title>
<style>
 body { font: 16px/1.6 system-ui, sans-serif; margin: 0; padding: 3rem 1.5rem;
        background: #f3f4f1; color: #10232b; }
 main { max-width: 34rem; margin: 0 auto; }
 h1 { font-size: 1.3rem; margin: 0 0 .75rem; }
 code { background: #fff; padding: .15rem .4rem; border: 1px solid #e3e6e2; }
 pre { background: #fff; border: 1px solid #e3e6e2; padding: .8rem 1rem;
       overflow-x: auto; }
 p { max-width: 60ch; }
</style></head><body><main>
<h1>The desk has not been built yet</h1>
<p>The API is running. The page a reviewer uses is compiled from
<code>frontend/</code>, and git does not carry the compiled output, so a fresh
clone has to build it once:</p>
<pre>cd frontend
npm install
npm run build</pre>
<p>Then reload. Nothing else needs restarting &mdash; the files are read from
disk as they are requested.</p>
<p>The JSON API does not depend on any of this:
<code>GET /approvals</code> serves the same queue, and
<code>GET /health</code> still answers.</p>
</main></body></html>
"""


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


class ReviewerAnswer(BaseModel):
    """What a reviewer sends. Note what is not here: an amount, or a name.

    Strict on purpose, in both directions. `approved` has no default, so a
    truncated or hand-written body is a 422 rather than an answer -- it used
    to be read as a refusal, which is safe for the money but spends the one
    answer `approval_one_per_decision` allows. And `extra="forbid"` means a
    body carrying `amount_paise` is refused out loud instead of having the
    field quietly ignored: the ignoring was correct, but silence about it
    leaves a caller believing they set a figure.

    **`reviewer` left with migration 0007 and this is the same rule applied to
    it.** The signature is copied off the signed-in account, so a body naming
    its own reviewer is now refused for the same reason an amount is: ignoring
    it is safe for the money and leaves the caller believing they signed as
    somebody.
    """

    model_config = ConfigDict(extra="forbid")

    approved: bool
    note: str = Field(default="", max_length=2_000)


class SignIn(BaseModel):
    """An email and a password, and nothing that could stand in for them.

    No "remember me", no session length, no redirect target: each of those is
    a field a caller sets to change what the server does afterwards, and this
    route has one job. The password's ceiling is generous rather than tight --
    a passphrase is a good password -- but it is a ceiling, because scrypt is
    asked to hash whatever arrives here.
    """

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1_024)


class SignedIn(BaseModel):
    """Who is at the desk. The session token is not in here.

    Deliberately: a body is logged, pasted into a bug report and read out of a
    browser's network tab, and the cookie already carries the token to the one
    place that needs it.
    """

    email: str
    display_name: str


class PastedCsv(BaseModel):
    """One CSV table, pasted into the desk rather than uploaded.

    Paste, not upload. FastAPI needs `python-multipart` for any form field,
    including a plain file input, and that is a capability-registry decision
    (ADR-003) rather than something to add for one textarea. `nivaranam import
    FILE.csv` is the path for a real export; this is for the quick case.
    """

    model_config = ConfigDict(extra="forbid")

    csv: str = Field(min_length=1, max_length=2_000_000)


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


def _signed_in(request: Request, conn: Db, system: Sys) -> reviewers.Reviewer:
    """The account behind this request's cookie, or a 401.

    Written as a dependency rather than a middleware so that which routes are
    open is visible in each route's own signature. A middleware with a list of
    exempt paths is a second place to keep in step with the routes, and the
    failure it produces is a route quietly becoming public when it is renamed.

    The same 401 for every way of not being signed in, and it names the fix
    rather than the cause: there is nothing a caller does differently on
    "expired" than on "never had one".
    """
    who = reviewers.whoever_holds(
        conn, system.settings.tenant_id, request.cookies.get(SESSION_COOKIE, "")
    )
    if who is None:
        raise HTTPException(status_code=401, detail="sign in to use the desk")
    return who


#: A route that needs a reviewer. Reading the annotation is how you tell.
Who: TypeAlias = Annotated[reviewers.Reviewer, Depends(_signed_in)]


def _record_answer(
    conn: DbConnection,
    system: Any,
    decision_id: int,
    *,
    approved: bool,
    reviewer: str,
    note: str,
    reviewer_id: int | None = None,
) -> bool:
    """Record a reviewer's answer and wake the stage waiting on it.

    Its own function rather than inlined into the route, because what it does
    is the money-adjacent part and the route is the part that can change. Two
    code paths to a row like this is one path too many: the second would be
    the one that forgot to wake the stage, or forgot that
    `approval_one_per_decision` can refuse. The desk used to be the second
    caller and now goes through `POST /approvals/{id}` like anything else.
    False means the decision already had an answer.
    """
    tenant = system.settings.tenant_id
    recorded = artifacts.save_approval(
        conn,
        tenant,
        decision_id,
        reviewer=reviewer,
        approved=approved,
        note=note,
        reviewer_id=reviewer_id,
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


def _waiting_detail(conn: DbConnection, system: Any) -> list[dict[str, Any]]:
    """Every waiting case, with the records it was decided on, in raw units.

    One query for the queue, then the case file and assessment per ticket.
    The case file is what `gather` actually saw, not a fresh read: a reviewer
    must be shown the records the decision was made on, or they are answering
    a different question than the one the policy asked.

    Amounts here are whole paise and moments are as the case file stored them.
    Nothing is formatted, because this is what both doors onto the queue
    return -- `GET /approvals` and the desk -- and the one place two doors
    could disagree about a case is the place where one of them rounds it.
    `store/approvals.py` already made "who is waiting" a single answer; this
    does the same for "what is the case".
    """
    tenant = system.settings.tenant_id

    cases: list[dict[str, Any]] = []
    for row in waiting_for_a_person(conn, tenant):
        ticket_id = row.ticket_id
        # Through `get_ticket` rather than off the row: there is no `subject`
        # column -- it is the body's first paragraph, and `store/tickets.py` is
        # the one place that knows it. A second splitter here would be a second
        # convention, disagreeing the first time either changed.
        ticket = queue.get_ticket(conn, tenant, ticket_id)
        records = artifacts.load_case_file(conn, tenant, ticket_id) or {}
        assessment = artifacts.load_assessment(conn, tenant, ticket_id)
        order = records.get("order") or None

        cases.append(
            {
                "decision_id": row.decision_id,
                "ticket_id": ticket_id,
                "customer_ref": row.customer_ref,
                "order_ref": row.order_ref,
                "subject": "" if ticket is None else ticket.subject,
                "body": "" if ticket is None else ticket.body,
                "order": order,
                "lines": [
                    {
                        "line_id": str(line.get("line_id", "")),
                        "description": str(line.get("description", "")),
                        "amount_paise": int(line.get("amount_paise", 0)),
                    }
                    for line in (order or {}).get("lines", [])
                ],
                "captured_paise": sum(
                    int(payment.get("amount_paise", 0))
                    for payment in (order or {}).get("payments", [])
                    if payment.get("captured")
                ),
                "external_refunded_paise": int(
                    (order or {}).get("external_refunded_paise") or 0
                ),
                "shipment_events": records.get("shipment_events") or [],
                "records_unavailable": bool(records.get("records_unavailable")),
                "findings": row.findings,
                "reason": row.reason,
                "line_item_ids": row.line_item_ids,
                # Zero on a `human` decision (H5), so a reader can tell "the
                # policy proposed nothing" from "the policy proposed nothing
                # yet".
                "proposed_amount_paise": row.proposed_amount_paise,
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

    # --- the door ---------------------------------------------------------
    #
    # Three routes, and the first thing in the file after the app itself,
    # because the door comes before the rooms. The signature on an approval is
    # the record of who released money the policy refused to release by
    # itself; until migration 0007 it was a name typed into a box, and the
    # page admitted as much.
    #
    # What is not here: no registration route, no password-reset route, no
    # "forgot password" mail. Accounts are made with `nivaranam reviewer add`
    # by somebody with a shell on the machine, which is the same person who
    # can read the database anyway. A reset-by-email flow would add an outward
    # channel to a process whose whole claim is that it has three of them.

    @app.post("/login")
    def login(payload: Annotated[SignIn, Body()], conn: Db, system: Sys, response: Response) -> SignedIn:
        """Exchange a password for a session cookie.

        One refusal for every way of failing -- no such address, wrong
        password, disabled account -- because a login form that distinguishes
        them is a list of who works here, checkable from outside.

        The exception is having no accounts at all, which is not a failed
        sign-in but an unfinished setup, and gets a 503 naming the command
        that finishes it. Same idiom as `/desk` answering 503 with the three
        build commands: somebody who has just cloned this has done nothing
        wrong, and the reply should be a sentence they can act on.
        """
        tenant = system.settings.tenant_id
        if not reviewers.anybody(conn, tenant):
            raise HTTPException(
                status_code=503,
                detail=(
                    f"no reviewer account exists for {tenant}, so nobody can sign in yet. "
                    f"Make one with `nivaranam reviewer add <email>`."
                ),
            )

        opened = reviewers.sign_in(
            conn, tenant, email=payload.email, password=payload.password
        )
        if opened is None:
            # The attempt is recorded, and the password is not. There is no
            # lockout here -- it is a way to put a reviewer out of their own
            # desk from outside -- so these rows are what is left to notice a
            # guesser by, and the guess itself is often a real password of
            # that person's somewhere else.
            artifacts.record_event(
                conn,
                tenant,
                kind="reviewer_sign_in_refused",
                payload={"email": payload.email.strip().lower()},
            )
            conn.commit()
            raise HTTPException(status_code=401, detail="that email and password do not match")

        # Successes too, or the log only ever shows failures and a quiet one
        # reads as all-clear rather than as nobody having tried.
        artifacts.record_event(
            conn,
            tenant,
            kind="reviewer_signed_in",
            payload={"email": opened.reviewer.email, "reviewer_id": opened.reviewer.id},
        )
        conn.commit()
        response.set_cookie(
            SESSION_COOKIE,
            opened.token,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=reviewers.SESSION_HOURS * 3600,
        )
        return SignedIn(email=opened.reviewer.email, display_name=opened.reviewer.display_name)

    @app.post("/logout")
    def logout(request: Request, conn: Db, system: Sys, response: Response) -> dict[str, bool]:
        """End this session. Succeeds whatever state it was in.

        Not gated behind `Who` on purpose: a reviewer whose session has
        already expired must still be able to press Sign out and have the
        cookie go away, and "could not sign out" is a sentence that makes
        somebody walk away from a desk believing the opposite of the truth.
        """
        reviewers.sign_out(
            conn, system.settings.tenant_id, request.cookies.get(SESSION_COOKIE, "")
        )
        conn.commit()
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"signed_out": True}

    @app.get("/me")
    def me(who: Who) -> SignedIn:
        """Who is signed in. The desk asks this before drawing anything.

        A 401 here is the ordinary answer on a fresh page load, not an error:
        it is how the client decides between a login screen and a queue.
        """
        return SignedIn(email=who.email, display_name=who.display_name)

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
    def get_ticket(ticket_id: int, conn: Db, system: Sys, who: Who) -> dict[str, Any]:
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
    def explain(ticket_id: int, conn: Db, system: Sys, who: Who) -> dict[str, Any]:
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
    def approvals(conn: Db, system: Sys, who: Who) -> list[dict[str, Any]]:
        """Tickets waiting for a person, with the case each one is waiting on.

        This carries the records too -- the order, its lines, what the courier
        logged, the customer's own message and the model's summary -- because
        the desk is a client of this route and a reviewer cannot answer from a
        reason code. The two fields below `amount_paise` are kept as they
        were: callers that only wanted the codes still read `waiting_because`.
        """
        return [
            {
                **case,
                # What they are being asked about. Zero on a `human` decision
                # (H5), which is why the policy's proposal is its own field.
                "amount_paise": case["proposed_amount_paise"],
                "waiting_because": [f["code"] for f in case["findings"]],
            }
            for case in _waiting_detail(conn, system)
        ]

    @app.post("/approvals/{decision_id}")
    def answer_approval(
        decision_id: int,
        payload: Annotated[ReviewerAnswer, Body()],
        conn: Db,
        system: Sys,
        who: Who,
    ) -> dict[str, Any]:
        """Record a reviewer's answer. Does not move money: the worker does.

        A reviewer can only waive the soft rules they were shown. The refund
        stage re-runs the whole policy on fresh records before paying, and a
        hard rule or a changed record voids the approval -- which is why this
        route can afford to be this small.

        The name on the row comes from `who` and the body has no field for
        one, so the approval record cannot disagree with the session that
        produced it. That is the whole of what migration 0007 bought.
        """
        recorded = _record_answer(
            conn,
            system,
            decision_id,
            approved=payload.approved,
            reviewer=who.display_name,
            note=payload.note.strip(),
            reviewer_id=who.id,
        )

        if not recorded:
            # `approval_one_per_decision` refused. Two reviewers clicking at
            # once is ordinary, and which of them won must not decide whether
            # money moves.
            raise HTTPException(status_code=409, detail="this decision already has an answer")

        return {
            "decision_id": decision_id,
            "approved": payload.approved,
            "reviewer": who.display_name,
        }

    # --- what the desk needs to draw itself -------------------------------
    #
    # The desk is a compiled client now, so everything it shows has to arrive
    # as JSON. These three add no power: two are read-only, and the third does
    # exactly what `nivaranam import` already does from the command line.

    @app.get("/limits")
    def limits(system: Sys, who: Who) -> dict[str, Any]:
        """The numbers the policy runs on, and which profile is running.

        A desk that says "decides inside limits it cannot raise" without
        naming one is a slogan. These come from the `policy_version` row the
        system was built with, not from Python defaults, so what a reviewer
        reads here is what the rules actually used.
        """
        return {
            "profile": system.settings.profile,
            "money_mode": system.settings.money_mode.value,
            "investigator": system.settings.investigator,
            "pipeline": queue.PIPELINE_VERSION,
            "policy": asdict(system.limits),
        }

    @app.get("/imports")
    def import_shapes(who: Who) -> dict[str, Any]:
        """The five CSV layouts, so the page can list them rather than hardcode them.

        A header matching none of them is refused rather than guessed at, and
        a seller who is shown the five in the browser does not have to read
        the source to find out which five.
        """
        return {
            "shapes": [
                {
                    "name": shape.name,
                    "table": shape.table,
                    "required": list(shape.required),
                    "optional": list(shape.optional),
                }
                for shape in SHAPES
            ]
        }

    @app.post("/imports")
    def import_csv(
        payload: Annotated[PastedCsv, Body()], conn: Db, system: Sys, who: Who
    ) -> dict[str, Any]:
        """Import one pasted CSV table. Everything or nothing.

        A refusal is a 422 carrying the reason, and the page keeps the pasted
        text itself -- a seller who has to re-type their paste will paste it
        somewhere else. The rollback is what makes "everything or nothing"
        true: a bad row anywhere leaves the store exactly as it was.
        """
        try:
            report = import_text(conn, system.settings.tenant_id, payload.csv)
        except RefusedToImport as exc:
            conn.rollback()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        conn.commit()
        return {
            "files": [
                {"shape": shape, "written": written, "skipped": skipped}
                for _, shape, written, skipped in report.files
            ],
            "unknown_orders": report.unknown_orders,
        }

    # --- serving the desk -------------------------------------------------
    #
    # Build step 8's done-condition: a person can clear the human queue in a
    # browser. The page that does it is compiled from `frontend/` and served
    # from this same process, so a seller still runs one thing. What it cannot
    # do is anything `POST /approvals/{id}` cannot: there is no route below
    # that touches an approval, which is the property the two HTML form routes
    # used to threaten -- a second way to record an answer is always the one
    # that forgets something.

    if (STATIC / "assets").is_dir():
        # Mounted rather than routed one file at a time: Vite fingerprints
        # every asset, so their names are not knowable here. Guarded because
        # `StaticFiles` refuses to be constructed on a missing directory, and
        # a fresh clone has no build -- the API must still come up.
        app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    def _bundle() -> Response:
        """The built page, or an explanation of how to build it.

        Not a 404 and not a traceback. Someone who has just cloned this and
        run `nivaranam serve` has done nothing wrong, and "the desk has not
        been built yet" is a sentence they can act on.

        `no-store` on the document and nothing on `/assets`, and the asymmetry
        is the point. Vite fingerprints every asset, so their names already
        carry their content and a browser may keep them forever. The document
        is the one file whose name never changes, and a cached copy of it
        names a stylesheet the next build deleted -- which loads as an
        unstyled desk with no error anywhere saying why. That happened while
        this line was being written: Chrome held an `index.html` pointing at
        `index-Bndy8ZEl.css` while the package on disk had `index-D3zKNt_m`.
        """
        index = STATIC / "index.html"
        if not index.is_file():
            return HTMLResponse(_NO_BUNDLE, status_code=503)
        return FileResponse(
            index, media_type="text/html", headers={"Cache-Control": "no-store"}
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

    @app.get("/desk", include_in_schema=False)
    def desk() -> Response:
        return _bundle()

    @app.get("/desk/{path:path}", include_in_schema=False)
    def desk_view(path: str) -> Response:
        """Every desk address serves the same page; the client picks the view.

        `/desk/import` is a view inside the bundle, not a document on disk, so
        a reviewer who reloads there or bookmarks it has to land on something.
        `path` is read and discarded on purpose -- it is never joined to a
        filesystem path, which is how a catch-all like this becomes a way to
        read files outside `static/`.
        """
        return _bundle()

    # Both names, one file. `index.html` links the first; browsers ask for the
    # second unprompted whether anything links it or not, and an error in the
    # log on every page load trains a reader to ignore the log.
    @app.get("/favicon.svg", include_in_schema=False)
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        icon = STATIC / "favicon.svg"
        if icon.is_file():
            return FileResponse(icon, media_type="image/svg+xml")
        return Response(status_code=204)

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

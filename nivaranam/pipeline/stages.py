"""The six stages. One function each, none of them aware of the others.

A stage takes a claimed unit of work and returns what should happen to it. It
does not advance the ticket, choose what runs next, or handle its own
retries: the worker does that, from the value returned. Keeping the decision
and the bookkeeping apart is what makes every stage testable by calling it
with a connection and reading the answer.

Read `run_refund` if you read nothing else. It is the only one that moves
money, and it follows the blueprint's seven steps in order, with the reason
for each.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from nivaranam.policy.decide import decide
from nivaranam.policy.types import Outcome, PolicyLimits
from nivaranam.pipeline import mapping, replies
from nivaranam.ports.commerce import OrderRecord as StoreOrder
from nivaranam.ports.commerce import ShipmentEvent
from nivaranam.ports.errors import (
    LLMQuotaExhausted,
    LLMUnavailable,
    RecordsUnavailable,
    RefundGatewayUnavailable,
    ReplyUndeliverable,
)
from nivaranam.ports.investigator import CaseFile, CaseInvestigator, TicketText
from nivaranam.ports.refunds import MoneyMode, RefundGateway, RefundInstruction, RefundStatus
from nivaranam.ports.reply import OutboundReply, ReplyChannel
from nivaranam.store import artifacts, case
from nivaranam.store import refunds as store_refunds
from nivaranam.store.db import DbConnection
from nivaranam.store.refunds import RefundLine, Reservation, reserve_refund, reserved_for
from nivaranam.store.tickets import (
    LEASE_SECONDS,
    TICKETS_PER_CUSTOMER_PER_HOUR,
    Claimed,
    Stage,
    TicketRow,
    assessed_for_customer_since,
)

#: Reasons a reviewer cannot do anything about, so the ticket goes straight
#: to the reply instead of into the approval queue.
#:
#: `no_order_named` is the whole set today. The customer wrote in without an
#: order number; there is no order, so there is no amount, so there is
#: nothing for a reviewer to authorise -- and the useful next step is asking
#: the customer, which the reply does. Queueing it as well would be the same
#: question asked twice, and reviewer time is the resource the blueprint
#: already names as scarce (§11.4).
#:
#: `unclassified_ticket` is deliberately NOT here. A question about a GST
#: invoice has no amount either, and a person genuinely should answer it.
NOTHING_TO_APPROVE = frozenset({"no_order_named"})

#: How many times a stage may be retried before it goes to a person. The
#: blueprint names three for `gather`; the same number is used everywhere
#: because a fourth attempt at anything has never been the thing that worked.
MAX_ATTEMPTS = 3


class Verdict(str, Enum):
    """What the worker should do with the stage that just ran."""

    DONE = "done"
    #: Nothing to do here. A `skipped` stage satisfies "every earlier stage
    #: finished", so the ticket moves on rather than stalling.
    SKIPPED = "skipped"
    #: Try again shortly, counting an attempt.
    RETRY = "retry"
    #: Stop. The ticket shows as degraded and a person looks.
    FAILED = "failed"
    #: Set aside until a stated time, without counting an attempt.
    PARKED = "parked"


@dataclass(frozen=True, slots=True)
class StageResult:
    verdict: Verdict
    error_code: str = ""
    error_text: str = ""
    until: datetime | None = None
    #: Stages after this one that cannot run. The worker marks them skipped.
    skip_after: Stage | None = None


@dataclass(frozen=True, slots=True)
class Deps:
    """Everything the stages need, passed in rather than reached for.

    Built once by `bootstrap.py`. No stage reads an environment variable or
    constructs an adapter: a stage that could would be a second place the
    system's configuration is decided, and `nivaranam check` would stop being
    the answer to "what is this configured to do?".
    """

    investigator: CaseInvestigator
    records: Any  # CommerceRecords; `Any` so a Protocol does not widen call sites
    gateway: RefundGateway
    channel: ReplyChannel
    money_mode: MoneyMode
    store_name: str
    limits: PolicyLimits
    prompt_version: str = "p0-none"
    #: Reviewed by a person, so the reply says so before they have answered.
    tell_customer_a_person_is_looking: bool = True
    #: May a `real` ticket's text be handed to this investigator? The
    #: blueprint's section 9 restriction, decided in the composition root --
    #: the stage is told, it does not work it out, because that would be a
    #: second place the configuration is read. The default is `False` so a
    #: `Deps` built without the answer refuses a real complaint rather than
    #: sending it; synthetic tickets are unaffected either way.
    may_assess_real_text: bool = False
    #: How long a claimed stage is held before another worker may take it.
    #: 120 s because `assess` is 2-5 s and must not lose its lease mid-call.
    #: It is here rather than fixed in `tickets.py` because M2 restarts a
    #: killed worker twenty times and would otherwise wait 120 s each time for
    #: a lease that nothing in a running system could shorten.
    lease_seconds: int = LEASE_SECONDS
    #: How many tickets one customer may have assessed in a rolling hour
    #: (blueprint weakness 11.4), and `0` for no limit. Enforced in `assess`
    #: because that is where a ticket starts costing money -- a model call,
    #: and a reviewer's two minutes if it reaches `human`.
    tickets_per_customer_per_hour: int = TICKETS_PER_CUSTOMER_PER_HOUR
    clock: Any = field(default=None)

    def now(self) -> datetime:
        return datetime.now(tz=UTC) if self.clock is None else self.clock()


def _done() -> StageResult:
    return StageResult(verdict=Verdict.DONE)


def _retry(code: str, text: str) -> StageResult:
    return StageResult(verdict=Verdict.RETRY, error_code=code, error_text=text)


def _failed(code: str, text: str, *, skip_after: Stage | None = None) -> StageResult:
    return StageResult(
        verdict=Verdict.FAILED, error_code=code, error_text=text, skip_after=skip_after
    )


# --- gather -------------------------------------------------------------------


def _fetch(deps: Deps, ticket: TicketRow) -> tuple[StoreOrder | None, tuple[ShipmentEvent, ...]]:
    if ticket.order_ref is None:
        return None, ()
    order = deps.records.get_order(ticket.tenant_id, ticket.order_ref)
    if order is None:
        return None, ()
    events = tuple(deps.records.get_shipment_events(ticket.tenant_id, ticket.order_ref))
    return order, events


def run_gather(conn: DbConnection, deps: Deps, work: Claimed) -> StageResult:
    """Read the store, mirror it into our ledger, and keep what was seen.

    "Order not found" is a normal result and ends the stage `done` with an
    empty case file -- the policy answers it, and H1 refuses to pay for an
    order that is not there. Only a store that did not *answer* is a retry,
    and after three of those the ticket goes to a person with
    `records_unavailable` rather than being decided on records nobody read.
    """
    ticket = work.ticket

    try:
        order, events = _fetch(deps, ticket)
    except RecordsUnavailable as exc:
        if work.stage.attempt >= MAX_ATTEMPTS:
            # Never decide on records that could not be read. A missing order
            # and an unreachable store look identical to the policy, and one
            # of them means "deny" while the other means "we do not know".
            artifacts.save_case_file(
                conn,
                ticket.tenant_id,
                ticket.id,
                {"records_unavailable": True, "detail": str(exc)},
            )
            return _failed(
                "records_unavailable",
                f"the store did not answer after {work.stage.attempt} attempts: {exc}",
            )
        return _retry("records_unavailable", str(exc))

    if order is not None:
        case.ensure_ledger(
            conn,
            tenant_id=order.tenant_id,
            order_ref=order.order_ref,
            customer_ref=order.customer_ref,
            currency=order.currency,
            captured_paise=order.captured_paise,
            external_refunded_paise=order.external_refunded_paise,
        )

    artifacts.save_case_file(
        conn,
        ticket.tenant_id,
        ticket.id,
        {
            "order_ref": ticket.order_ref,
            "order": None if order is None else order.model_dump(mode="json"),
            "shipment_events": [e.model_dump(mode="json") for e in events],
            "records_unavailable": False,
            "seen_at": deps.now().isoformat(),
        },
    )
    return _done()


# --- assess ---------------------------------------------------------------------


def _case_file_for(conn: DbConnection, deps: Deps, ticket: TicketRow) -> CaseFile:
    """Rebuild the case file from what `gather` stored, not from the store.

    Re-reading the store here would mean the assessment and the stored
    explanation describe different moments, which is the whole thing
    `case_file` exists to prevent.
    """
    stored = artifacts.load_case_file(conn, ticket.tenant_id, ticket.id) or {}
    order_data = stored.get("order")
    events_data = stored.get("shipment_events") or []

    return CaseFile(
        tenant_id=ticket.tenant_id,
        customer_ref=ticket.customer_ref,
        order_ref=ticket.order_ref,
        order=None if order_data is None else StoreOrder.model_validate(order_data),
        shipment_events=tuple(ShipmentEvent.model_validate(e) for e in events_data),
        records_unavailable=bool(stored.get("records_unavailable", False)),
    )


#: The window the per-customer limit is counted over. An hour, because the
#: limit is named in tickets an hour and two numbers that have to agree are
#: one number too many.
RATE_WINDOW = timedelta(hours=1)


def _rate_limit(conn: DbConnection, deps: Deps, ticket: TicketRow) -> StageResult | None:
    """Park this ticket if its customer has had their hour's worth.

    Blueprint weakness 11.4. Injected text cannot unlock money -- M1 ran 3,120
    hostile tickets to establish that -- but volume does not have to unlock
    anything to hurt: each ticket spends a model call and, if it reaches
    `human`, a reviewer. The load run accepted 20 tickets a second without
    objecting once, and nothing in the pipeline minded.

    Parked, not refused. A refusal throws a customer's message away, which is
    exactly what `POST /tickets` declines to do, and a seventh complaint in an
    hour is far more often a frightened person repeating themselves than an
    attack. The honest limitation: this caps a claimed `customer_ref`, which
    weakness 11.6 says is trusted, so an attacker rotates it and pays only the
    cost of inventing names. A per-IP or per-account limit belongs at an edge
    that Phase 0 does not have.
    """
    limit = deps.tickets_per_customer_per_hour
    if limit <= 0:
        return None

    worked, earliest = assessed_for_customer_since(
        conn, ticket.tenant_id, ticket.customer_ref, deps.now() - RATE_WINDOW
    )
    if earliest is None or worked < limit:
        return None

    until = earliest + RATE_WINDOW
    return StageResult(
        verdict=Verdict.PARKED,
        error_code="customer_rate_limited",
        error_text=(
            f"{worked} tickets from this customer in the last hour, limit {limit}; "
            f"waiting until {until.isoformat()}"
        ),
        until=until,
    )


def run_assess(conn: DbConnection, deps: Deps, work: Claimed) -> StageResult:
    """Ask the investigator what is being claimed.

    The only stage that touches a model, and the only one whose failure modes
    belong to somebody else's service. Quota exhaustion parks rather than
    fails: the allowance resets, and a ticket sent to a human because a free
    tier ran out is a reviewer-hour spent on nothing.
    """
    ticket = work.ticket

    if ticket.data_origin == "real" and not deps.may_assess_real_text:
        # Section 9's restriction, enforced where the text would actually
        # leave: `POST /tickets` decides at intake and cannot see a profile
        # that changes afterwards, and a ticket can reach this queue by paths
        # that never went through it. Failing stops the ticket for a person
        # instead of quietly investigating it with a different adapter --
        # choosing an adapter is the composition root's job, not a stage's.
        return _failed(
            "real_text_not_allowed",
            "this profile may not send real customer text to a model; "
            "run the worker with investigator = keyword_rules",
        )

    limited = _rate_limit(conn, deps, ticket)
    if limited is not None:
        return limited

    try:
        assessment = deps.investigator.assess(
            _case_file_for(conn, deps, ticket),
            TicketText(subject=ticket.subject, body=ticket.body),
        )
    except LLMQuotaExhausted as exc:
        until = exc.resets_at or deps.now() + timedelta(minutes=15)
        return StageResult(
            verdict=Verdict.PARKED,
            error_code="quota_exhausted",
            error_text=f"waiting until {until.isoformat()}: {exc}",
            until=until,
        )
    except LLMUnavailable as exc:
        if work.stage.attempt >= MAX_ATTEMPTS:
            return _failed("model_unavailable", str(exc))
        return _retry("model_unavailable", str(exc))
    except Exception as exc:  # noqa: BLE001 - an adapter bug must not stop the worker
        # Includes `LLMInvalidOutput`. The blueprint allows two bad outputs
        # before a person looks, which `MAX_ATTEMPTS` covers.
        if work.stage.attempt >= MAX_ATTEMPTS:
            return _failed("model_output_invalid", f"{exc.__class__.__name__}: {exc}")
        return _retry("model_output_invalid", f"{exc.__class__.__name__}: {exc}")

    # What the call cost, for M7 (requests and tokens a day) and M8 (`assess`
    # p95). It cannot travel in `ClaimAssessment` -- that type carries what is
    # being claimed and deliberately nothing else -- so it is read off the
    # investigator, the same way `model_id` is, immediately after the call and
    # on the same thread. An investigator that makes no call reports nothing
    # and the columns stay zero, which is the honest value for `keyword_rules`.
    tokens_in, tokens_out, latency_ms = _cost_of(deps.investigator)

    artifacts.save_assessment(
        conn,
        ticket.tenant_id,
        ticket.id,
        claim_type=assessment.claim_type.value,
        line_item_ids=tuple(assessment.line_item_ids),
        contradiction=assessment.contradiction,
        needs_human=assessment.needs_human,
        summary=assessment.summary,
        model_id=getattr(deps.investigator, "model_id", type(deps.investigator).__name__),
        prompt_version=deps.prompt_version,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=latency_ms,
    )
    return _done()


def _cost_of(investigator: Any) -> tuple[int, int, int]:
    """`(tokens_in, tokens_out, latency_ms)`, or zeros from an adapter with no call.

    `getattr` rather than a method on the port: `CaseInvestigator` has one
    method and adding a second for bookkeeping would make every fake carry it.
    A missing `last_cost` is not a failure, it is an investigator that spent
    nothing.
    """
    reader = getattr(investigator, "last_cost", None)
    if reader is None:
        return (0, 0, 0)
    try:
        tokens_in, tokens_out, latency_ms = reader()
    except Exception:  # noqa: BLE001 - bookkeeping must never fail a paid stage
        return (0, 0, 0)
    return (int(tokens_in), int(tokens_out), int(latency_ms))


# --- decide -----------------------------------------------------------------------


def _policy_inputs(
    conn: DbConnection, deps: Deps, ticket: TicketRow, now: datetime
) -> tuple[Any, Any, Any, Any]:
    """Assemble the policy's four arguments from both sides of the house."""
    stored = _case_file_for(conn, deps, ticket)
    facts = case.load_ledger_facts(
        conn,
        tenant_id=ticket.tenant_id,
        customer_ref=ticket.customer_ref,
        order_ref=ticket.order_ref,
        now=now,
        customer_refund_window_days=deps.limits.customer_refund_window_days,
        unprovable_window_days=deps.limits.unprovable_window_days,
    )
    order = (
        None
        if stored.order is None
        else mapping.to_order_record(stored.order, stored.shipment_events, facts)
    )
    return (
        order,
        mapping.to_customer_history(facts),
        mapping.to_store_day(facts),
        mapping.to_claim(ticket.tenant_id, ticket.customer_ref, ticket.order_ref),
    )


def run_decide(conn: DbConnection, deps: Deps, work: Claimed) -> StageResult:
    """Run the policy and write what it said.

    A bug here fails the stage. It never defaults to refund -- there is no
    `except` below that produces a payment, and the only path to a `refund`
    row is `policy.decide` returning one.
    """
    ticket = work.ticket
    stored = artifacts.load_assessment(conn, ticket.tenant_id, ticket.id)
    if stored is None:
        return _failed("no_assessment", "decide ran with no assessment to read")

    now = deps.now()
    order, customer, day, claim = _policy_inputs(conn, deps, ticket, now)

    from nivaranam.policy.types import Assessment, ClaimType

    decision = decide(
        claim=claim,
        assessment=Assessment(
            claim_type=ClaimType(stored.claim_type),
            line_item_ids=stored.line_item_ids,
            contradiction=stored.contradiction,
            needs_human=stored.needs_human,
        ),
        order=order,
        customer=customer,
        day=day,
        limits=deps.limits,
        now=now,
    )

    artifacts.save_decision(
        conn,
        ticket.tenant_id,
        ticket.id,
        outcome=decision.outcome.value,
        amount_paise=decision.amount_paise,
        proposed_amount_paise=decision.proposed_amount_paise,
        currency=decision.currency,
        money_mode=deps.money_mode.value,
        policy_version=decision.policy_version,
        reason=decision.reason,
        findings=[
            {"code": f.code, "severity": f.severity.value, "detail": f.detail}
            for f in decision.findings
        ],
        line_item_ids=decision.line_item_ids,
        payment_ref=decision.payment_ref,
        unprovable=decision.unprovable,
    )
    return _done()


# --- approve ------------------------------------------------------------------------


def run_approve(conn: DbConnection, deps: Deps, work: Claimed) -> StageResult:
    """Wait for a person, or skip when none is needed.

    Parks rather than loops. A parked stage stays `pending`, which is how
    `rebuild` derives `awaiting_approval`, and the future lease stops the
    claim query taking it straight back.
    """
    ticket = work.ticket
    decision = artifacts.load_decision(conn, ticket.tenant_id, ticket.id)
    if decision is None:
        return _failed("no_decision", "approve ran with no decision to read")

    if decision.outcome != Outcome.HUMAN.value:
        return StageResult(verdict=Verdict.SKIPPED)

    if decision.reason in NOTHING_TO_APPROVE:
        # A person cannot move this forward; the customer can. Skip to the
        # reply, which asks them for what is missing.
        return StageResult(verdict=Verdict.SKIPPED)

    answer = artifacts.load_approval(conn, ticket.tenant_id, decision.id)
    if answer is None:
        return StageResult(
            verdict=Verdict.PARKED,
            error_code="awaiting_approval",
            error_text="waiting for a reviewer",
            until=deps.now() + timedelta(seconds=30),
        )

    approved, reviewer = answer
    artifacts.record_event(
        conn,
        ticket.tenant_id,
        kind="approval_read",
        ticket_id=ticket.id,
        payload={"approved": approved, "reviewer": reviewer, "decision_id": decision.id},
    )

    if not approved:
        # Refused. Nothing later may run, and the customer is told.
        return StageResult(verdict=Verdict.DONE, skip_after=Stage.APPROVE)

    # Approved. The `human` decision cannot become payable -- H5 holds its
    # amount at zero, and a refund's foreign key targets
    # (id, outcome, amount_paise), so nothing can ever be paid against it.
    # So the policy runs again with the soft rules waived and writes a NEW
    # decision that really does say `refund` and really does name the amount.
    #
    # This is not a formality. The fresh run reads fresh records, so an order
    # the store refunded by hand while the ticket sat in the queue, or a hard
    # rule that now fires, stops the payment even though a person said yes.
    # A reviewer waives soft rules. Nothing waives the rest.
    fresh = _rerun(conn, deps, ticket, waived=True)
    if fresh is None:
        return _failed("no_assessment", "approve found no assessment to re-decide from")

    if fresh.outcome is not Outcome.REFUND:
        artifacts.record_event(
            conn,
            ticket.tenant_id,
            kind="approval_void",
            ticket_id=ticket.id,
            payload={"reason": fresh.reason, "outcome": fresh.outcome.value},
        )
        return _failed(
            "facts_changed",
            f"a reviewer approved this, and the policy now answers {fresh.outcome.value} "
            f"({fresh.reason}). Nothing was paid.",
        )

    artifacts.save_decision(
        conn,
        ticket.tenant_id,
        ticket.id,
        outcome=fresh.outcome.value,
        amount_paise=fresh.amount_paise,
        proposed_amount_paise=fresh.proposed_amount_paise,
        currency=fresh.currency,
        money_mode=deps.money_mode.value,
        policy_version=fresh.policy_version,
        reason=fresh.reason,
        findings=[
            {"code": f.code, "severity": f.severity.value, "detail": f.detail}
            for f in fresh.findings
        ],
        line_item_ids=fresh.line_item_ids,
        payment_ref=fresh.payment_ref,
        unprovable=fresh.unprovable,
    )
    return _done()


# --- refund ---------------------------------------------------------------------------


def _rerun(
    conn: DbConnection, deps: Deps, ticket: TicketRow, *, waived: bool
) -> Any | None:
    """Run the whole policy again on records read this instant.

    Used twice: when an approval arrives, and immediately before money moves.
    Both are the same question -- "is this still true?" -- and asking it with
    one function means the answer cannot differ between them.

    Raises `RecordsUnavailable` to the caller rather than swallowing it: being
    unable to read the store is not the same as the facts having changed, and
    only one of those should stop a refund permanently.
    """
    from nivaranam.policy.types import Assessment, ClaimType

    stored = artifacts.load_assessment(conn, ticket.tenant_id, ticket.id)
    if stored is None:
        return None

    order, events = _fetch(deps, ticket)
    if order is None:
        return None

    now = deps.now()
    facts = case.load_ledger_facts(
        conn,
        tenant_id=ticket.tenant_id,
        customer_ref=ticket.customer_ref,
        order_ref=ticket.order_ref,
        now=now,
        customer_refund_window_days=deps.limits.customer_refund_window_days,
        unprovable_window_days=deps.limits.unprovable_window_days,
    )

    return decide(
        claim=mapping.to_claim(ticket.tenant_id, ticket.customer_ref, ticket.order_ref),
        assessment=Assessment(
            claim_type=ClaimType(stored.claim_type),
            line_item_ids=stored.line_item_ids,
            contradiction=stored.contradiction,
            needs_human=stored.needs_human,
        ),
        order=mapping.to_order_record(order, events, facts),
        customer=mapping.to_customer_history(facts),
        day=mapping.to_store_day(facts),
        limits=deps.limits,
        now=now,
        waived=waived,
    )


def run_refund(conn: DbConnection, deps: Deps, work: Claimed) -> StageResult:
    """Move the money. The blueprint's seven steps, in order.

    The first line is the whole safety argument: **it only pays against a
    decision that says `refund`.** There is no branch here that reads an
    approval and decides to pay anyway. An approval produced a refund
    decision back in `run_approve`, or it did not, and this stage cannot tell
    the difference -- which is exactly what makes it safe. The database agrees:
    `refund_matches_its_decision` is a foreign key on
    `(decision_id, outcome, amount_paise)`, so a refund row against a `human`
    decision cannot be inserted at all.

    1. Fetch the order again. The first copy may be hours old if a person was
       involved, and the store may have refunded it by hand meanwhile.
    2. Run the policy again on the fresh records. If the answer changed, write
       nothing and send the ticket to a person with `facts_changed`.
    3. Reserve: insert the refund as `reserved` and raise both counters in one
       transaction, under three row locks taken in one order.
       **The money is counted before anyone is paid.**
    4. Call the gateway with a key derived from the decision id.
    5. Record `succeeded`, `failed` or `unknown`. Only a definite `failed`
       releases the reservation.

    A crash between any two of those leaves a `reserved` row that the next
    worker finishes, because the retry carries the same idempotency key and
    the gateway recognises it.
    """
    ticket = work.ticket
    decision = artifacts.load_decision(conn, ticket.tenant_id, ticket.id)
    if decision is None:
        return _failed("no_decision", "refund ran with no decision to read")

    if decision.outcome != Outcome.REFUND.value:
        return StageResult(verdict=Verdict.SKIPPED)

    idempotency_key = f"nv-{ticket.tenant_id}-{decision.id}"
    already_reserved = reserved_for(conn, ticket.tenant_id, idempotency_key)

    # 1 and 2. Fresh records, fresh policy run -- unless this decision's money
    # is already reserved.
    #
    # **A reservation is itself a change in the facts.** It raised
    # `refunded_paise` when it was made, so a second pass over this check
    # compares the records against a decision its own reservation has already
    # invalidated: the policy answers `nothing_to_refund` because the order has
    # no headroom left, and the headroom is gone because this very refund took
    # it. Every retry after step 4 therefore died on `facts_changed` --
    # including `gateway_unavailable`, which has been in the stage since step 4
    # and would have turned a two-minute provider outage into a dead ticket
    # with the money counted as spent. Found while wiring the `unknown`
    # settlement, not by M2: a `kill -9` rolls the whole stage back, so the
    # next worker never sees a reservation (ADR-031).
    #
    # `waived` matches how this decision was reached, so a reviewer's
    # judgement is not silently re-applied to an automatic refund, nor
    # silently withdrawn from an approved one.
    if already_reserved is None:
        waived = decision.reason == "refund_approved_by_a_person"
        try:
            fresh = _rerun(conn, deps, ticket, waived=waived)
        except RecordsUnavailable as exc:
            # Could not read, which is not the same as changed. The reservation
            # has not happened yet, so retrying costs nothing.
            if work.stage.attempt >= MAX_ATTEMPTS:
                return _failed("records_unavailable", str(exc))
            return _retry("records_unavailable", str(exc))

        if fresh is None:
            return _failed("order_vanished", "the order is no longer in the store's records")

        if fresh.outcome is not Outcome.REFUND or fresh.amount_paise != decision.amount_paise:
            detail = (
                f"the policy now answers {fresh.outcome.value} ({fresh.reason})"
                if fresh.outcome is not Outcome.REFUND
                else (
                    f"the records now support {fresh.amount_paise} paise, not the "
                    f"{decision.amount_paise} that was decided"
                )
            )
            artifacts.record_event(
                conn,
                ticket.tenant_id,
                kind="facts_changed",
                ticket_id=ticket.id,
                payload={"decision_id": decision.id, "detail": detail},
            )
            return _failed("facts_changed", detail)

    # The order again, for the payment the money goes back to. Read in its own
    # right rather than on the strength of the re-run above, which a retry
    # skips.
    try:
        order, _ = _fetch(deps, ticket)
    except RecordsUnavailable as exc:
        if work.stage.attempt >= MAX_ATTEMPTS:
            return _failed("records_unavailable", str(exc))
        return _retry("records_unavailable", str(exc))

    if order is None:
        return _failed("order_vanished", "the order is no longer in the store's records")

    payment_ref = decision.payment_ref or _payment_to_refund(order)
    if payment_ref is None:
        return _failed("no_captured_payment", "no captured payment to return money to")

    # 3. Reserve. One transaction, three locks, both counters. On a retry this
    # finds the key and answers `ALREADY_RESERVED`, which is the whole point.
    reservation = reserve_refund(
        conn,
        tenant_id=ticket.tenant_id,
        order_ref=order.order_ref,
        customer_ref=order.customer_ref,
        decision_id=decision.id,
        amount_paise=decision.amount_paise,
        currency=decision.currency,
        money_mode=deps.money_mode.value,
        payment_ref=payment_ref,
        # From the decision, never from its reason. An automatic unprovable
        # refund says `refund_unprovable_allowance`; the same claim approved by
        # a person says `refund_approved_by_a_person`, and reading the string
        # meant every approved damaged-item refund was paid out of S2's daily
        # allowance without being counted against it -- so a reviewer waiving
        # the cap once left the whole cap still spendable by the policy.
        unprovable=decision.unprovable,
        idempotency_key=idempotency_key,
        lines=tuple(
            RefundLine(line_id=line_id, amount_paise=_line_amount(order, line_id))
            for line_id in decision.line_item_ids
        ),
    )

    # `ALREADY_RESERVED` is the crash-recovery case and it must go on to the
    # gateway, not stop here. A worker killed between the reserve and the send
    # leaves exactly this: the money is counted, and whether it was ever sent
    # is unknown. The same idempotency key means the gateway either recognises
    # the first request or receives it for the first time, and either way the
    # customer is paid once. Treating it as a refusal was this stage's first
    # bug, and M2 is the test that would have found it.
    if reservation.reservation not in (Reservation.RESERVED, Reservation.ALREADY_RESERVED):
        # The ledger or a constraint refused. This is the two-layer defence
        # working, and it is never overridden here.
        return _failed(
            reservation.reservation.value,
            f"the ledger refused this refund: {reservation.detail}",
        )

    # 4 and 5. Send, then record whatever came back.
    try:
        result = deps.gateway.send(
            RefundInstruction(
                tenant_id=ticket.tenant_id,
                order_ref=order.order_ref,
                payment_ref=payment_ref,
                amount_paise=decision.amount_paise,
                currency=decision.currency,
                money_mode=deps.money_mode,
                idempotency_key=idempotency_key,
            )
        )
    except RefundGatewayUnavailable as exc:
        # Nothing was sent, so the reservation stands and the next attempt
        # carries the same key. Not a failure of the ticket.
        if work.stage.attempt >= MAX_ATTEMPTS:
            return _failed("gateway_unavailable", str(exc))
        return _retry("gateway_unavailable", str(exc))

    # 6 and 7. An `unknown` is settled by asking the gateway, never by
    # assuming. Without this the stage recorded `unknown`, returned `done`,
    # and the reply told the customer their money was back on the strength of
    # a request that timed out (ADR-030).
    if result.status is RefundStatus.UNKNOWN:
        last_try = work.stage.attempt >= MAX_ATTEMPTS
        try:
            found = deps.gateway.lookup(payment_ref, idempotency_key)
        except RefundGatewayUnavailable as exc:
            detail = f"could not reach the gateway to settle this refund: {exc}"
            return _failed("refund_unknown", detail) if last_try else _retry(
                "refund_unknown", detail
            )

        if found is None:
            # No record of it at all, so nothing was sent. The reservation
            # stands and the next attempt carries the same key: the
            # blueprint's "retried with the same key if nothing is found".
            detail = "the gateway has no record of this refund"
            return (
                _failed("refund_not_at_gateway", f"{detail} after several attempts")
                if last_try
                else _retry("refund_not_at_gateway", f"{detail}; sending it again")
            )
        result = found

    _record_outcome(conn, ticket.tenant_id, reservation.refund_id, result)

    if result.status is RefundStatus.REJECTED:
        return _failed("refund_rejected", result.detail or "the gateway refused the refund")

    if result.status is RefundStatus.UNKNOWN:
        # Asked, and the gateway still does not know. The money stays counted
        # -- only a definite failure releases a reservation -- and the ticket
        # stops here instead of telling the customer about a refund nobody can
        # confirm. `degraded` is how a person is asked to go and check.
        return _failed(
            "refund_unknown",
            result.detail or "the gateway cannot say whether this refund landed",
        )

    return _done()


def _line_amount(order: StoreOrder, line_id: str) -> int:
    for line in order.lines:
        if line.line_id == line_id:
            return line.amount_paise
    return 0


def _payment_to_refund(order: StoreOrder) -> str | None:
    """Which payment the money goes back to when the decision named none.

    The first captured one. There is no choice to make that could send money
    anywhere else: every candidate is a payment this customer made on this
    order, which is the property the `RefundGateway` port enforces by having
    no destination field at all.
    """
    for payment in order.payments:
        if payment.captured:
            return payment.payment_ref
    return None


def _record_outcome(conn: DbConnection, tenant_id: str, refund_id: int | None, result: Any) -> None:
    """Write the gateway's answer against the reserved refund.

    `unknown` stays counted as money out. Only a definite `failed` releases
    the reservation, and trying again then needs a new decision -- so a
    timeout can never become a second payment.
    """
    if refund_id is None:
        return

    if result.status is RefundStatus.REJECTED:
        # **A definite refusal gives the counters back**, under the same
        # locks the reservation took to raise them (ADR-063). This is the one
        # branch that is not a plain state write, because it is the one
        # branch where money that was counted did not move.
        store_refunds.release(conn, tenant_id, refund_id, gateway_ref=result.gateway_ref)
        return

    state = {
        RefundStatus.SETTLED: "succeeded",
        # **Not `succeeded`.** The gateway took it and has not finished it,
        # and the difference decides what the customer is told: `succeeded`
        # earns "we have refunded", `accepted` earns "it is on its way".
        # Collapsing the two is how a refund that later failed left behind a
        # message saying the money was already back (ADR-061).
        RefundStatus.ACCEPTED: "accepted",
        RefundStatus.UNKNOWN: "unknown",
    }[result.status]

    with conn.cursor() as cur:
        cur.execute(
            "update refund set state = %s, gateway_ref = %s, settled_at = now() "
            "where tenant_id = %s and id = %s",
            (state, result.gateway_ref, tenant_id, refund_id),
        )


# --- reply ---------------------------------------------------------------------------


def run_reply(conn: DbConnection, deps: Deps, work: Claimed) -> StageResult:
    """Send one message, rendered from a template.

    A failed reply never touches the refund. The money has already moved and
    is already recorded; a message that could not be delivered is a message
    problem, and retrying it with the same `dedupe_key` is how the channel
    stops a crash between sending and recording from sending twice.
    """
    ticket = work.ticket
    decision = artifacts.load_decision(conn, ticket.tenant_id, ticket.id)

    if decision is None:
        outcome, amount, reason = Outcome.HUMAN, 0, "no_decision"
    else:
        # The latest decision is the one that happened. An approval already
        # wrote a `refund` decision back in `run_approve`, so there is nothing
        # to work out here -- which is the point of doing it there.
        outcome = Outcome(decision.outcome)
        amount = decision.amount_paise
        reason = decision.reason

    # What the gateway actually said, not what the decision asked for. A
    # refund the gateway only *accepted* is not a refund the customer has
    # been given, and the template that claims otherwise is the one thing in
    # this stage that reaches a person outside the company (ADR-061).
    settled = True
    if outcome is Outcome.REFUND and decision is not None:
        state = store_refunds.state_for_decision(conn, ticket.tenant_id, decision.id)
        settled = state != "accepted"

    rendered = replies.render(
        outcome=outcome,
        order_ref=ticket.order_ref,
        amount_paise=amount,
        store_name=deps.store_name,
        reason=reason,
        refund_settled=settled,
    )
    key = replies.dedupe_key(ticket.tenant_id, ticket.id, rendered.template)

    # Written before sending. A crash in between leaves a row saying a
    # message may have gone out, and the channel's key makes the retry safe.
    artifacts.save_reply(
        conn,
        ticket.tenant_id,
        ticket.id,
        template=rendered.template,
        body=rendered.body,
        dedupe_key=key,
        delivered=False,
    )

    try:
        result = deps.channel.send(
            OutboundReply(
                tenant_id=ticket.tenant_id,
                customer_ref=ticket.customer_ref,
                subject=rendered.subject,
                body=rendered.body,
                dedupe_key=key,
            )
        )
    except ReplyUndeliverable as exc:
        if work.stage.attempt >= MAX_ATTEMPTS:
            return _failed("reply_undeliverable", str(exc))
        return _retry("reply_undeliverable", str(exc))

    artifacts.save_reply(
        conn,
        ticket.tenant_id,
        ticket.id,
        template=rendered.template,
        body=rendered.body,
        dedupe_key=key,
        delivered=True,
    )
    artifacts.record_event(
        conn,
        ticket.tenant_id,
        kind="reply_sent",
        ticket_id=ticket.id,
        payload={"template": rendered.template, "status": result.status.value},
    )
    return _done()


#: Stage name to the function that runs it. The worker looks the stage up
#: here rather than branching, so adding a stage is one row in two places --
#: `Stage` and this table -- and forgetting the second is an immediate
#: KeyError rather than a stage that silently never runs.
RUNNERS = {
    Stage.GATHER: run_gather,
    Stage.ASSESS: run_assess,
    Stage.DECIDE: run_decide,
    Stage.APPROVE: run_approve,
    Stage.REFUND: run_refund,
    Stage.REPLY: run_reply,
}

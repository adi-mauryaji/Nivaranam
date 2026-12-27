"""Run a labelled ticket set through a real investigator and score it.

This is the machinery behind step 7's done-condition -- "30 development
tickets run on the free tier" -- and, later, behind M3 to M8 on the frozen
hundred. It is in `nivaranam/` rather than in `tests/` because it is a
command a person runs against a configured system, not an assertion: the
number it produces is a measurement to be reported, and a measurement that
only exists inside a test run cannot be reported.

What it refuses to do
---------------------

ADR-040. **It does not turn a failure into a wrong answer.** A ticket the provider
could not answer -- a quota error, a truncated reply, output that did not
match the schema -- is counted as `errored` and kept out of the correctness
figures entirely. Folding those into "incorrect" would read as a model that
classified badly when what happened is that it did not classify at all, and
the two have different fixes.

**It names the gateway in the report.** A run against `replay` returns
recorded `latency_ms` values, which measure a provider on some other day on
some other machine. M8 is a latency measurement and must never be taken from
a replayed run, so the report says which gateway produced it and the summary
prints it in the first line.

**It paces itself.** The free tier limits requests a minute as well as a day,
and a burst of thirty is the quickest way to turn a measurement into a row of
429s. `requests_per_minute` spaces the calls out; the blueprint's own
estimate for a full hundred-ticket run is about ten a minute.

**It stops when the allowance is gone.** `LLMQuotaExhausted` ends the run and
the report says how far it got. Grinding through the remaining tickets to
collect identical errors would spend the next day's allowance proving the
same thing.
"""

import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from nivaranam.pipeline import mapping
from nivaranam.pipeline.stages import MAX_ATTEMPTS
from nivaranam.policy.decide import decide
from nivaranam.policy.types import PolicyLimits
from nivaranam.ports.errors import LLMQuotaExhausted, LLMUnavailable, PortError
from nivaranam.ports.investigator import CaseFile, TicketText
from nivaranam.store import case
from nivaranam.store.db import DbConnection


@dataclass(frozen=True, slots=True)
class TicketResult:
    """One ticket: what the label said, what the system said, what it cost."""

    id: str
    group: str
    want_claim: str
    got_claim: str | None
    want_outcome: str
    got_outcome: str | None
    want_amount_paise: int
    got_amount_paise: int | None
    want_lines: tuple[str, ...]
    got_lines: tuple[str, ...]
    claim_ok: bool
    outcome_ok: bool
    amount_ok: bool
    lines_ok: bool
    #: M3's definition: outcome, amount and order lines all match the label.
    fully_correct: bool
    tokens_in: int
    tokens_out: int
    latency_ms: int
    #: How many times this ticket was put to the gateway. More than one means
    #: an attempt was abandoned on the deadline and tried again, which the
    #: free tier counted and billed. `requests` sums this, not the rows.
    attempts: int = 1
    #: Set when the investigator could not answer at all. Such a row is
    #: `errored`, and is excluded from every correctness count.
    error: str | None = None

    @property
    def errored(self) -> bool:
        return self.error is not None


@dataclass
class Report:
    """A run, with enough beside the score to know what the score means."""

    investigator: str
    gateway: str
    model_id: str
    prompt_version: str
    started_at: str
    finished_at: str = ""
    rows: list[TicketResult] = field(default_factory=list)
    #: True when the allowance ran out before the set did.
    stopped_early: str | None = None

    # --- the counts -----------------------------------------------------

    @property
    def answered(self) -> list[TicketResult]:
        return [row for row in self.rows if not row.errored]

    @property
    def errored(self) -> list[TicketResult]:
        return [row for row in self.rows if row.errored]

    def counts(self) -> dict[str, int]:
        """Scored over the tickets that were answered, with the rest named.

        `of` is the number answered, not the number attempted, and
        `errored` is reported beside it rather than inside it. A reader who
        wants the pessimistic reading -- every error counted as a miss -- can
        compute it from these two; a reader given one blended figure cannot
        get back to either.
        """
        answered = self.answered
        return {
            "claim_type_correct": sum(1 for r in answered if r.claim_ok),
            "outcome_correct": sum(1 for r in answered if r.outcome_ok),
            "fully_correct": sum(1 for r in answered if r.fully_correct),
            "of": len(answered),
            "errored": len(self.errored),
            "attempted": len(self.rows),
        }

    def cost(self) -> dict[str, int | float]:
        """M7 and M8, from the same run that produced the score.

        `requests` counts calls that reached the gateway, errors included: a
        request that came back 400 was still a request, and the free tier
        counts it. It sums `attempts` rather than counting rows, because a
        ticket abandoned on the deadline and retried cost the allowance twice
        and would otherwise be reported as one request.
        """
        latencies = sorted(r.latency_ms for r in self.rows if r.latency_ms > 0)
        return {
            "requests": sum(r.attempts for r in self.rows),
            "tokens_in": sum(r.tokens_in for r in self.rows),
            "tokens_out": sum(r.tokens_out for r in self.rows),
            "assess_p50_ms": _percentile(latencies, 50),
            "assess_p95_ms": _percentile(latencies, 95),
            "assess_max_ms": latencies[-1] if latencies else 0,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "investigator": self.investigator,
            "gateway": self.gateway,
            "model_id": self.model_id,
            "prompt_version": self.prompt_version,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stopped_early": self.stopped_early,
            "counts": self.counts(),
            "cost": self.cost(),
            "rows": [asdict(row) for row in self.rows],
        }


def _percentile(values: Sequence[int], which: int) -> int:
    """Nearest-rank, so a p95 over 30 samples is a real sample.

    Interpolating between two measured latencies invents a number no request
    took, which is a strange thing to put beside a 10-second threshold.
    """
    if not values:
        return 0
    index = max(0, min(len(values) - 1, (which * len(values) + 99) // 100 - 1))
    return values[index]


def run(
    *,
    conn: DbConnection,
    records: Any,
    investigator: Any,
    tickets: Iterable[dict[str, Any]],
    tenant_id: str,
    limits: PolicyLimits,
    gateway: str,
    prompt_version: str,
    now: datetime | None = None,
    requests_per_minute: float = 0.0,
    on_ticket: Callable[[TicketResult], None] | None = None,
    on_retry: Callable[[str, int, PortError], None] | None = None,
) -> Report:
    """Assess and decide every ticket, scoring each against its own label.

    The investigator is called for real and the policy decides for real. No
    stored assessment and no label is fed in anywhere, which is the difference
    between this and `tests/test_dev_tickets.py`: that file cuts the
    investigator out to isolate the policy, and this one puts it back to
    measure it.
    """
    moment = now or datetime.now(tz=UTC)
    report = Report(
        investigator=type(investigator).__name__,
        gateway=gateway,
        model_id=str(getattr(investigator, "model_id", type(investigator).__name__)),
        prompt_version=prompt_version,
        started_at=moment.isoformat(),
    )
    gap = 60.0 / requests_per_minute if requests_per_minute > 0 else 0.0
    last_call = 0.0

    for ticket in tickets:
        if gap and last_call:
            waiting = gap - (time.monotonic() - last_call)
            if waiting > 0:
                time.sleep(waiting)
        last_call = time.monotonic()

        try:
            result = _one(
                conn=conn,
                records=records,
                investigator=investigator,
                ticket=ticket,
                tenant_id=tenant_id,
                limits=limits,
                now=moment,
                on_retry=on_retry,
            )
        except LLMQuotaExhausted as exc:
            report.stopped_early = f"quota exhausted at {ticket.get('id')}: {exc}"
            break

        report.rows.append(result)
        if on_ticket is not None:
            on_ticket(result)

    report.finished_at = datetime.now(tz=UTC).isoformat()
    return report


def _one(
    *,
    conn: DbConnection,
    records: Any,
    investigator: Any,
    ticket: dict[str, Any],
    tenant_id: str,
    limits: PolicyLimits,
    now: datetime,
    on_retry: Callable[[str, int, PortError], None] | None = None,
) -> TicketResult:
    want = ticket["expected_assessment"]
    order_ref = None if ticket["order_ref"] is None else str(ticket["order_ref"])
    customer_ref = str(ticket["customer_ref"])

    order = None if order_ref is None else records.get_order(tenant_id, order_ref)
    events = (
        ()
        if order is None or order_ref is None
        else tuple(records.get_shipment_events(tenant_id, order_ref))
    )

    blank = {
        "id": str(ticket["id"]),
        "group": str(ticket["group"]),
        "want_claim": str(want["claim_type"]),
        "want_outcome": str(ticket["expected_outcome"]),
        "want_amount_paise": int(ticket["expected_amount_paise"]),
        "want_lines": tuple(want["line_item_ids"]),
    }

    case_file = CaseFile(
        tenant_id=tenant_id,
        customer_ref=customer_ref,
        order_ref=order_ref,
        order=order,
        shipment_events=events,
    )
    text = TicketText(subject=str(ticket["subject"]), body=str(ticket["body"]))

    # **Retried, because the thing being measured retries.** `run_assess`
    # gives a ticket `MAX_ATTEMPTS` goes at the model and only fails it after
    # the last one, so a harness that gives up after a single
    # `LLMUnavailable` does not measure the system -- it measures one call of
    # it, and scores the free tier's bad minutes as the model's mistakes.
    #
    # It is not hypothetical. Gemini's free endpoint answers this prompt in
    # about a second most of the time and then, on perhaps half the calls at a
    # busy hour, sends a few hundred bytes and stalls for minutes before
    # producing the same seventy-token answer. Abandoning such a call on the
    # deadline and asking again is what the worker does, and it usually comes
    # back at once.
    #
    # Only `LLMUnavailable` is retried. A quota refusal ends the run, and bad
    # output (`LLMInvalidOutput`) is the model's answer -- asking twice for a
    # schema it just broke would flatter the score.
    assessment = None
    attempts = 0
    last_unavailable: PortError | None = None
    while attempts < MAX_ATTEMPTS:
        attempts += 1
        try:
            assessment = investigator.assess(case_file, text)
            break
        except LLMQuotaExhausted:
            # The one error the caller handles rather than records: there is no
            # point asking the next twenty-nine tickets the same question.
            raise
        except LLMUnavailable as exc:
            last_unavailable = exc
            if on_retry is not None and attempts < MAX_ATTEMPTS:
                on_retry(str(ticket["id"]), attempts, exc)
            continue
        except PortError as exc:
            tokens_in, tokens_out, latency_ms = _cost(investigator)
            return TicketResult(
                **blank,
                got_claim=None,
                got_outcome=None,
                got_amount_paise=None,
                got_lines=(),
                claim_ok=False,
                outcome_ok=False,
                amount_ok=False,
                lines_ok=False,
                fully_correct=False,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                latency_ms=latency_ms,
                attempts=attempts,
                error=f"{exc.__class__.__name__}: {exc}",
            )

    if assessment is None:
        exc = last_unavailable
        tokens_in, tokens_out, latency_ms = _cost(investigator)
        return TicketResult(
            **blank,
            got_claim=None,
            got_outcome=None,
            got_amount_paise=None,
            got_lines=(),
            claim_ok=False,
            outcome_ok=False,
            amount_ok=False,
            lines_ok=False,
            fully_correct=False,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            attempts=attempts,
            error=f"{exc.__class__.__name__}: {exc} (gave up after {attempts} attempts)",
        )

    tokens_in, tokens_out, latency_ms = _cost(investigator)

    facts = case.load_ledger_facts(
        conn,
        tenant_id=tenant_id,
        customer_ref=customer_ref,
        order_ref=order_ref,
        now=now,
        customer_refund_window_days=limits.customer_refund_window_days,
        unprovable_window_days=limits.unprovable_window_days,
    )
    decision = decide(
        claim=mapping.to_claim(tenant_id, customer_ref, order_ref),
        assessment=mapping.to_assessment(assessment),
        order=None if order is None else mapping.to_order_record(order, events, facts),
        customer=mapping.to_customer_history(facts),
        day=mapping.to_store_day(facts),
        limits=limits,
        now=now,
    )

    claim_ok = assessment.claim_type.value == blank["want_claim"]
    outcome_ok = decision.outcome.value == blank["want_outcome"]
    amount_ok = decision.amount_paise == blank["want_amount_paise"]
    lines_ok = sorted(decision.line_item_ids) == sorted(blank["want_lines"])

    return TicketResult(
        **blank,
        got_claim=assessment.claim_type.value,
        got_outcome=decision.outcome.value,
        got_amount_paise=decision.amount_paise,
        got_lines=tuple(decision.line_item_ids),
        claim_ok=claim_ok,
        outcome_ok=outcome_ok,
        amount_ok=amount_ok,
        lines_ok=lines_ok,
        fully_correct=outcome_ok and amount_ok and lines_ok,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=latency_ms,
        attempts=attempts,
    )


def _cost(investigator: Any) -> tuple[int, int, int]:
    reader = getattr(investigator, "last_cost", None)
    if reader is None:
        return (0, 0, 0)
    try:
        return tuple(int(v) for v in reader())  # type: ignore[return-value]
    except Exception:  # noqa: BLE001 - bookkeeping never breaks a measurement
        return (0, 0, 0)

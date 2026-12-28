"""Finishing the refunds a gateway only accepted.

Step 7 of the blueprint's refund stage says an `unknown` refund is settled by
`lookup`. The stage does that. What neither the stage nor the blueprint's
numbered list covered is the refund the gateway *accepted*: taken, not
finished, and finished later by the provider rather than by us.

`RefundGateway` has declared that status since the first line of
`ports/refunds.py`, and until Phase 3 no adapter could produce it, so the
pipeline mapped it onto `succeeded` and sent the customer a message saying
"we have refunded". Razorpay makes it reachable and, for accounts onboarded
on or after 28 April 2026, makes it the default: a refund is created
`pending` and becomes `processed` or `failed` afterwards. A refund that
becomes `failed` had, until this module, left behind a settled ledger row and
a message to a customer, both wrong, and nothing that would ever revisit
either (ADR-061).

What this does and does not decide
----------------------------------

It decides nothing about money. It asks the gateway what happened to a
refund that was already sent, and writes down the answer:

- `settled` -> `succeeded`. Done, and the customer was already told it was on
  its way, which is now true.
- `rejected` -> `failed`, which releases the reservation **and gives the
  counters back** under the locks the reservation took to raise them
  (ADR-063), **and the ticket is reopened to a human**. The money did not
  move after all and a customer has a message saying it was on its way: that
  is a person's problem to finish, not a thing to retry automatically.
  Trying again would need a new decision, which is the stage's rule and is
  not weakened here.
- `accepted` or `unknown` -> left exactly as it is, for the next sweep. A
  provider that says "still pending" is not a provider that has failed.
- `lookup` returning `None` -> **left alone, and never failed.** This is the
  one answer that looks like information and is not: the refund is recorded
  as accepted because the gateway once acknowledged it, so a listing that no
  longer shows it is a disagreement to be surfaced, not a release.

It never sends a refund. Nothing in this module calls `send`, which is what
keeps a sweep from becoming a second payment.
"""

import logging
from dataclasses import dataclass, field
from typing import Any

from nivaranam.ports.errors import RefundGatewayUnavailable
from nivaranam.ports.refunds import RefundStatus
from nivaranam.store import artifacts, refunds
from nivaranam.store.db import DbConnection

log = logging.getLogger(__name__)

#: How long a refund is left alone after the gateway accepted it. A provider
#: that answered `pending` is asking for time; spending a request to be told
#: `pending` again is how a sweep turns into a rate limit.
SETTLE_AFTER_SECONDS = 60

#: How many to ask about in one sweep. The worker calls this when it has
#: nothing else to do, so a bound keeps one idle moment from becoming a long
#: run of provider calls.
BATCH = 25


@dataclass(slots=True)
class Swept:
    """What one sweep did. Printed by `nivaranam settle`."""

    asked: int = 0
    succeeded: int = 0
    failed: int = 0
    still_pending: int = 0
    unreachable: int = 0
    #: Refunds the gateway no longer lists. Never released; always surfaced.
    disowned: list[int] = field(default_factory=list)

    def changed(self) -> int:
        return self.succeeded + self.failed


def sweep(
    conn: DbConnection,
    gateway: Any,
    tenant_id: str,
    *,
    settle_after_seconds: int = SETTLE_AFTER_SECONDS,
    limit: int = BATCH,
) -> Swept:
    """Ask the gateway about accepted refunds and record what it says.

    One transaction per refund, because a sweep that lost its work on the
    last refund's outage would ask about the first one again, and asking is
    the expensive part.

    Two workers can reach the same refund: `claim_unsettled` takes `for
    update skip locked`, but that lock ends with its own transaction, so the
    claim orders the reads rather than reserving the rows. `finish` reports
    which call actually moved the row, and only that one records an event or
    raises a counter -- a second worker must not turn one failed refund into
    two failures in front of a person.
    """
    swept = Swept()

    with conn.transaction():
        pending = refunds.claim_unsettled(
            conn, tenant_id, older_than_seconds=settle_after_seconds, limit=limit
        )

    for refund in pending:
        swept.asked += 1
        try:
            found = gateway.lookup(refund.payment_ref, refund.idempotency_key)
        except RefundGatewayUnavailable as exc:
            # Not an answer about this refund. Left for the next sweep, with
            # the money still counted as out.
            swept.unreachable += 1
            log.warning("settle: could not reach the gateway for refund %s: %s", refund.refund_id, exc)
            continue

        if found is None:
            # The gateway acknowledged this refund once and does not list it
            # now. Releasing the reservation on that would be releasing money
            # on the strength of a disagreement.
            swept.disowned.append(refund.refund_id)
            with conn.transaction():
                _report(
                    conn,
                    refund,
                    kind="refund_disowned",
                    detail="the gateway no longer lists a refund it accepted",
                )
            continue

        if found.status is RefundStatus.SETTLED:
            with conn.transaction():
                won = refunds.finish(
                    conn, tenant_id, refund.refund_id, gateway_ref=found.gateway_ref
                )
            swept.succeeded += int(won)

        elif found.status is RefundStatus.REJECTED:
            with conn.transaction():
                # The event goes in the same transaction as the state change,
                # and only if this call is the one that made it: another
                # worker reaching the same refund must not record a second
                # failure for one refund (see `finish`).
                # `release`, not `finish`: a failed refund has counters
                # to give back, and it gives them back under the
                # reservation's own locks (ADR-063).
                won = refunds.release(
                    conn, tenant_id, refund.refund_id, gateway_ref=found.gateway_ref
                )
                if won:
                    _report(
                        conn,
                        refund,
                        kind="refund_failed_after_accept",
                        detail=found.detail or "the gateway failed a refund it had accepted",
                    )
            swept.failed += int(won)

        else:
            # `accepted` or `unknown`: the provider has not finished.
            swept.still_pending += 1

    return swept


def _report(conn: DbConnection, refund: refunds.Unsettled, *, kind: str, detail: str) -> None:
    """Put it where a person will see it.

    An event rather than a log line, because the desk reads events and a log
    line is a thing nobody is looking at. The ticket is not reopened as a
    pipeline stage: the refund stage is finished and its decision is spent, so
    what is needed is a person, not another attempt.
    """
    artifacts.record_event(
        conn,
        refund.tenant_id,
        kind=kind,
        ticket_id=None,
        payload={
            "refund_id": refund.refund_id,
            "order_ref": refund.order_ref,
            "amount_paise": refund.amount_paise,
            "detail": detail,
        },
    )
    log.warning("settle: %s for refund %s: %s", kind, refund.refund_id, detail)

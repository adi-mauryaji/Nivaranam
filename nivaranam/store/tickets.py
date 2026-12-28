"""Intake, the stage queue, and the leases that make a crash survivable.

PostgreSQL is the queue. There is no broker, because a broker is a second
store that can disagree with the first -- a message sent whose row was never
committed, or a row committed whose message was lost. `for update skip
locked` is how one table hands work to several workers, and the blueprint
measured 9,288 claims a second against a need of 1.2.

The lease is the whole recovery story. A worker marks a stage `running` with
`lease_expires_at` in the future. If it dies, nobody cleans up: the lease
simply passes, and the next worker's query sees the stage as claimable again.
There is no reaper process to go wrong, and no state that exists only in a
dead process's memory.

Everything here is SQL, because the import table puts all SQL in `store/`.
`pipeline/` decides *what* to do and calls into this module to do it.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import LiteralString, cast

from nivaranam.store.db import DbConnection
from nivaranam.store.rebuild import STATUS_EXPRESSION


class Stage(str, Enum):
    """The six stages, in the order a ticket passes through them.

    The order is data, not control flow: `next_stage` reads this list, and
    the worker never names a stage it is about to run. Adding or reordering
    stages raises `pipeline_version` (blueprint §7.1) so tickets already in
    progress finish on the list they started with.
    """

    GATHER = "gather"
    ASSESS = "assess"
    DECIDE = "decide"
    APPROVE = "approve"
    REFUND = "refund"
    REPLY = "reply"


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


#: The stage list a new ticket gets. `PIPELINE_VERSION` is stored on the
#: ticket so a ticket in progress keeps the list it started with.
STAGE_ORDER: tuple[Stage, ...] = tuple(Stage)
PIPELINE_VERSION = 1

#: How long a worker may hold a stage before another may take it. Long enough
#: that a slow model call does not lose its lease (blueprint: `assess` is
#: 2-5 s, with a 10 s p95 target), short enough that a killed worker's ticket
#: is picked up while anyone is still watching.
LEASE_SECONDS = 120

#: How many tickets one customer may have worked in a rolling hour
#: (blueprint weakness 11.4). Six because a real person with a real problem
#: writes once and waits; six in an hour is already somebody arguing, and the
#: seventh is not refused, only made to wait. Here rather than in `policy/`
#: because it is not a money rule -- it spends nobody's allowance and changes
#: no outcome, it only paces the queue. 0 means no limit, which is what a
#: throughput measurement wants: `reports/load.py` measures the queue, and a
#: limiter in the way would measure the limiter.
TICKETS_PER_CUSTOMER_PER_HOUR = 6


@dataclass(frozen=True, slots=True)
class TicketRow:
    tenant_id: str
    id: int
    external_id: str | None
    customer_ref: str
    order_ref: str | None
    subject: str
    body: str
    source: str
    data_origin: str
    pipeline_version: int
    status: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class StageRow:
    id: int
    tenant_id: str
    ticket_id: int
    stage: Stage
    attempt: int
    status: StageStatus
    error_code: str | None
    error_text: str | None


@dataclass(frozen=True, slots=True)
class Claimed:
    """A stage this worker now holds a lease on, with its ticket."""

    stage: StageRow
    ticket: TicketRow


def _ticket_from(row: dict[str, object]) -> TicketRow:
    body = str(row["body"])
    subject, _, rest = body.partition("\n\n")
    return TicketRow(
        tenant_id=str(row["tenant_id"]),
        id=int(row["id"]),  # type: ignore[arg-type]
        external_id=None if row["external_id"] is None else str(row["external_id"]),
        customer_ref=str(row["customer_ref"]),
        order_ref=None if row["order_ref"] is None else str(row["order_ref"]),
        subject=subject if rest else "",
        body=rest if rest else body,
        source=str(row["source"]),
        data_origin=str(row["data_origin"]),
        pipeline_version=int(row["pipeline_version"]),  # type: ignore[arg-type]
        status=str(row["status"]),
        created_at=row["created_at"],  # type: ignore[arg-type]
    )


# --- intake ------------------------------------------------------------------


def intake(
    conn: DbConnection,
    *,
    tenant_id: str,
    customer_ref: str,
    order_ref: str | None,
    subject: str,
    body: str,
    source: str,
    data_origin: str,
    external_id: str | None = None,
) -> tuple[TicketRow, bool]:
    """Create a ticket and its six stage rows. Returns `(ticket, created)`.

    A repeated external id returns the first ticket and creates nothing, so a
    webhook delivered twice does not produce two tickets -- and therefore
    cannot produce two refunds, whatever happens downstream.

    The ticket and its stages are inserted in one transaction. A ticket with
    no stages would sit `pending` forever, invisible to the worker and present
    in every count.
    """
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "insert into customer (tenant_id, customer_ref) values (%s, %s) "
                "on conflict do nothing",
                (tenant_id, customer_ref),
            )
            cur.execute(
                "insert into ticket (tenant_id, external_id, customer_ref, order_ref, body, "
                "source, data_origin, pipeline_version) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s) "
                "on conflict (tenant_id, external_id) do nothing "
                "returning *",
                (
                    tenant_id,
                    external_id,
                    customer_ref,
                    order_ref,
                    f"{subject}\n\n{body}" if subject else body,
                    source,
                    data_origin,
                    PIPELINE_VERSION,
                ),
            )
            row = cur.fetchone()

            if row is None:
                cur.execute(
                    "select * from ticket where tenant_id = %s and external_id = %s",
                    (tenant_id, external_id),
                )
                existing = cur.fetchone()
                if existing is None:  # pragma: no cover - the conflict says it exists
                    raise RuntimeError("intake conflicted on a ticket that is not there")
                return _ticket_from(existing), False

            ticket = _ticket_from(row)
            for stage in STAGE_ORDER:
                cur.execute(
                    "insert into ticket_stage (tenant_id, ticket_id, stage, status) "
                    "values (%s, %s, %s, 'pending')",
                    (tenant_id, ticket.id, stage.value),
                )

    return ticket, True


# --- the queue ----------------------------------------------------------------

#: The claim. Reads as: take the oldest ticket's first unfinished stage, where
#: every earlier stage is already done or skipped, and no live lease holds it.
#:
#: `skip locked` is what lets several workers run this at once without
#: queueing behind each other. `order by t.created_at` makes the queue fair,
#: which is what M9 (oldest pending ticket) measures.
_CLAIM_SQL = """
with claimable as (
    select s.id
    from ticket_stage s
    join ticket t on t.tenant_id = s.tenant_id and t.id = s.ticket_id
    where s.tenant_id = %(tenant_id)s
      and s.status in ('pending', 'running')
      -- One condition covers two situations, which is why it is written this
      -- way rather than as a case per status:
      --   `running` with a live lease  = a worker holds it. When that worker
      --      is killed nobody cleans up; the lease simply passes and this
      --      query sees the stage again. No reaper process to go wrong.
      --   `pending` with a future lease = parked. `approve` waiting for a
      --      reviewer, or `assess` waiting for the quota to reset. It stays
      --      `pending` so `rebuild` derives `awaiting_approval` correctly,
      --      and it is not claimable until the time it was parked until.
      and (s.lease_expires_at is null or s.lease_expires_at < now())
      -- Every earlier stage finished. Without this a worker could run
      -- `refund` before `decide`, which is the one ordering that must hold.
      and not exists (
          select 1 from ticket_stage earlier
          where earlier.tenant_id = s.tenant_id
            and earlier.ticket_id = s.ticket_id
            and earlier.stage = any(%(earlier)s::text[])
            and array_position(%(order)s::text[], earlier.stage)
                < array_position(%(order)s::text[], s.stage)
            and earlier.status not in ('done', 'skipped')
      )
    order by t.created_at, array_position(%(order)s::text[], s.stage)
    for update of s skip locked
    limit 1
)
update ticket_stage s
set status = 'running',
    started_at = coalesce(s.started_at, now()),
    lease_expires_at = now() + %(lease)s::interval,
    attempt = s.attempt
from claimable
where s.id = claimable.id
returning s.id, s.tenant_id, s.ticket_id, s.stage, s.attempt, s.status,
          s.error_code, s.error_text
"""


def claim_next(
    conn: DbConnection, tenant_id: str, lease_seconds: int = LEASE_SECONDS
) -> Claimed | None:
    """Take the next runnable stage and hold a lease on it, or `None`.

    Commits before returning: the lease must be visible to other workers
    immediately, or two of them hold the same stage.
    """
    order = [s.value for s in STAGE_ORDER]
    with conn.cursor() as cur:
        cur.execute(
            _CLAIM_SQL,
            {
                "tenant_id": tenant_id,
                "order": order,
                "earlier": order,
                "lease": timedelta(seconds=lease_seconds),
            },
        )
        row = cur.fetchone()
        if row is None:
            conn.commit()
            return None

        cur.execute(
            "select * from ticket where tenant_id = %s and id = %s",
            (tenant_id, row["ticket_id"]),
        )
        ticket_row = cur.fetchone()

    conn.commit()

    if ticket_row is None:  # pragma: no cover - the join above required it
        raise RuntimeError("claimed a stage whose ticket is gone")

    return Claimed(
        stage=StageRow(
            id=int(row["id"]),
            tenant_id=str(row["tenant_id"]),
            ticket_id=int(row["ticket_id"]),
            stage=Stage(row["stage"]),
            attempt=int(row["attempt"]),
            status=StageStatus(row["status"]),
            error_code=row["error_code"],
            error_text=row["error_text"],
        ),
        ticket=_ticket_from(ticket_row),
    )


# --- finishing a stage ----------------------------------------------------------


def finish(conn: DbConnection, stage_id: int, status: StageStatus) -> None:
    """Mark a held stage `done` or `skipped` and drop the lease."""
    if status not in (StageStatus.DONE, StageStatus.SKIPPED):
        raise ValueError(f"{status} is not a finished status")

    with conn.cursor() as cur:
        cur.execute(
            "update ticket_stage set status = %s, finished_at = now(), "
            "lease_expires_at = null where id = %s",
            (status.value, stage_id),
        )


def fail(
    conn: DbConnection,
    stage_id: int,
    *,
    error_code: str,
    error_text: str,
    retry: bool,
    retry_after_s: int = 5,
) -> None:
    """Record a failure.

    `retry=True` leaves the stage `pending` with the error recorded, so the
    next worker tries again and a person can still see what went wrong.
    `retry=False` marks it `failed`, which stops the ticket and surfaces in
    `GET /tickets/{id}` as `degraded`.

    A retry raises `attempt`, because the unique key on
    `(tenant_id, ticket_id, stage, attempt)` is per attempt and because a
    stage retried forever should be visible as such.
    """
    with conn.cursor() as cur:
        if retry:
            # A short wait before the next attempt. Without it a store that is
            # down turns into a hot loop that hammers the store, the database
            # and the log at once -- and the blueprint allows three attempts,
            # so three immediate ones would all fail for the same reason
            # within a millisecond and prove nothing.
            cur.execute(
                "update ticket_stage set status = 'pending', error_code = %s, "
                "error_text = %s, lease_expires_at = now() + %s::interval, "
                "attempt = attempt + 1 where id = %s",
                (error_code, error_text, timedelta(seconds=retry_after_s), stage_id),
            )
        else:
            cur.execute(
                "update ticket_stage set status = 'failed', error_code = %s, "
                "error_text = %s, finished_at = now(), lease_expires_at = null "
                "where id = %s",
                (error_code, error_text, stage_id),
            )


def park(
    conn: DbConnection, stage_id: int, *, error_code: str, error_text: str, until: datetime
) -> None:
    """Set a stage aside until a stated time, without counting it as an attempt.

    Two callers. `approve` parks while a reviewer has not answered, and
    `assess` parks when the day's quota is gone -- the ticket is fine and the
    work is fine, only the allowance is spent, and failing it would send a
    perfectly good ticket to a human because a free tier reset at midnight.

    Stays `pending`, so a parked ticket is not reported as running and
    `rebuild` still derives `awaiting_approval` from it. The future lease is
    what keeps the claim query from taking it straight back.
    """
    with conn.cursor() as cur:
        cur.execute(
            "update ticket_stage set status = 'pending', error_code = %s, "
            "error_text = %s, lease_expires_at = %s where id = %s",
            (error_code, error_text, until, stage_id),
        )


def assessed_for_customer_since(
    conn: DbConnection, tenant_id: str, customer_ref: str, since: datetime
) -> tuple[int, datetime | None]:
    """How many of this customer's tickets were assessed since `since`, and the first.

    `done` only, on purpose. A parked ticket must not count, or a customer who
    reached the limit once would hold themselves over it forever; a failed
    assessment must not count either, because the customer is then already
    waiting for a person and charging them for it twice is not a rate limit,
    it is a punishment.

    The earliest finish is returned with the count because that is when the
    window opens again: the caller parks until `earliest + window` rather than
    retrying blindly, so a waiting ticket wakes once, when there is room.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select count(*) as worked, min(s.finished_at) as earliest "
            "from ticket_stage s "
            "join ticket t on t.tenant_id = s.tenant_id and t.id = s.ticket_id "
            "where s.tenant_id = %s and t.customer_ref = %s "
            "  and s.stage = 'assess' and s.status = 'done' and s.finished_at >= %s",
            (tenant_id, customer_ref, since),
        )
        row = cur.fetchone()
    if row is None:
        return (0, None)
    earliest = row["earliest"]
    return (int(row["worked"]), earliest if isinstance(earliest, datetime) else None)


def skip_remaining(conn: DbConnection, tenant_id: str, ticket_id: int, *, after: Stage) -> None:
    """Mark every stage after `after` as `skipped`.

    Used when a stage fails in a way that means nothing later can run, and
    when a decision needs no refund. `skipped` and `done` both satisfy the
    claim query's "every earlier stage finished", so the ticket reaches
    `reply` rather than stalling.
    """
    order = [s.value for s in STAGE_ORDER]
    with conn.cursor() as cur:
        cur.execute(
            "update ticket_stage set status = 'skipped', finished_at = now(), "
            "lease_expires_at = null "
            "where tenant_id = %s and ticket_id = %s and status = 'pending' "
            "  and array_position(%s::text[], stage) > array_position(%s::text[], %s)",
            (tenant_id, ticket_id, order, order, after.value),
        )


def stages_of(conn: DbConnection, tenant_id: str, ticket_id: int) -> list[StageRow]:
    order = [s.value for s in STAGE_ORDER]
    with conn.cursor() as cur:
        cur.execute(
            "select id, tenant_id, ticket_id, stage, attempt, status, error_code, error_text "
            "from ticket_stage where tenant_id = %s and ticket_id = %s "
            "order by array_position(%s::text[], stage), attempt",
            (tenant_id, ticket_id, order),
        )
        rows = cur.fetchall()

    return [
        StageRow(
            id=int(row["id"]),
            tenant_id=str(row["tenant_id"]),
            ticket_id=int(row["ticket_id"]),
            stage=Stage(row["stage"]),
            attempt=int(row["attempt"]),
            status=StageStatus(row["status"]),
            error_code=row["error_code"],
            error_text=row["error_text"],
        )
        for row in rows
    ]


def wake(conn: DbConnection, tenant_id: str, ticket_id: int, stage: Stage) -> None:
    """Make a parked stage claimable now.

    Parking is a guess about when to look again; an answer arriving is a fact.
    Without this a reviewer clicks approve and then waits out the rest of the
    park -- up to 30 seconds of a person watching a page that has already
    done its job, and in a test, forever.

    Only clears the lease. It does not claim the stage or run anything, so two
    reviewers answering at once simply wake it twice.
    """
    with conn.cursor() as cur:
        cur.execute(
            "update ticket_stage set lease_expires_at = null "
            "where tenant_id = %s and ticket_id = %s and stage = %s and status = 'pending'",
            (tenant_id, ticket_id, stage.value),
        )


def refresh_status(conn: DbConnection, tenant_id: str, ticket_id: int) -> None:
    """Recompute the cached `ticket.status` from this ticket's stages.

    The worker calls this after every stage. The status is derived, not
    truth -- it exists so listing tickets needs no join -- and the expression
    comes from `rebuild`, which is the only place it is defined. `rebuild
    --check` therefore verifies the worker's bookkeeping rather than
    duplicating it, and a drift between them is a reported disagreement
    instead of a wrong listing nobody notices.
    """
    with conn.cursor() as cur:
        cur.execute(
            cast(
                LiteralString,
                "update ticket t set status = computed.value from ("
                "  select " + STATUS_EXPRESSION + " as value"
                "  from ticket_stage s where s.tenant_id = %s and s.ticket_id = %s"
                ") computed where t.tenant_id = %s and t.id = %s",
            ),
            (tenant_id, ticket_id, tenant_id, ticket_id),
        )


def get_ticket(conn: DbConnection, tenant_id: str, ticket_id: int) -> TicketRow | None:
    with conn.cursor() as cur:
        cur.execute(
            "select * from ticket where tenant_id = %s and id = %s", (tenant_id, ticket_id)
        )
        row = cur.fetchone()
    return None if row is None else _ticket_from(row)

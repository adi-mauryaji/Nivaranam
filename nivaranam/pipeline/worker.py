"""The worker loop: claim a stage, run it, record what happened, repeat.

The loop knows two things and nothing else -- how to take work, and what to
do with each `Verdict`. It never names a stage, never decides what runs next,
and has no branch per stage. Everything specific lives in `stages.py`, which
is what makes a stage testable by calling it directly.

Threads, not async. The blueprint's §7.1 lists "threads to async" as a
rewrite rather than a setting, and says so because every adapter would have
to change with it. Four threads against psycopg's blocking calls is enough
for 1.2 tickets a second, measured.

Each thread holds **its own connection**. Sharing one would serialise the
claims behind a single transaction, which is exactly what `skip locked`
exists to avoid.
"""

import logging
import threading
import time
from dataclasses import dataclass, field

from nivaranam import settle
from nivaranam.pipeline.stages import RUNNERS, Deps, StageResult, Verdict
from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection, connect
from nivaranam.store.tickets import Claimed, StageStatus

log = logging.getLogger("nivaranam.worker")

#: How long a thread sleeps when there is nothing to claim. Short enough that
#: M9 (oldest pending ticket under 60 s) has room, long enough that an idle
#: worker is not a busy loop against the database.
IDLE_SLEEP_S = 0.5


@dataclass
class Counters:
    """What the loop did, for the tests and for `nivaranam check`."""

    claimed: int = 0
    #: Accepted refunds the idle sweep finished, either way (ADR-061).
    settled: int = 0
    done: int = 0
    skipped: int = 0
    retried: int = 0
    failed: int = 0
    parked: int = 0
    crashed: int = 0

    #: Verdict to the field it increments. One table, so a new verdict is a
    #: KeyError here rather than a silently uncounted outcome.
    FIELDS = {
        Verdict.DONE: "done",
        Verdict.SKIPPED: "skipped",
        Verdict.RETRY: "retried",
        Verdict.FAILED: "failed",
        Verdict.PARKED: "parked",
    }

    def record(self, verdict: Verdict) -> None:
        field_name = self.FIELDS[verdict]
        setattr(self, field_name, getattr(self, field_name) + 1)


def run_one(conn: DbConnection, deps: Deps, tenant_id: str, counters: Counters) -> bool:
    """Claim one stage and run it. `False` means there was nothing to do.

    The commit boundary matters. `claim_next` commits the lease on its own, so
    other workers see it immediately. Everything the stage then writes, plus
    the stage's own transition, commits together: a stage that is `done` and
    whose rows are missing would be a lie the next stage would act on.
    """
    work = queue.claim_next(conn, tenant_id, deps.lease_seconds)
    if work is None:
        # **The idle moment is where accepted refunds get finished.** A refund
        # the gateway took and has not finished is work this system still owes
        # (ADR-061), and it has no stage of its own: the refund stage is done
        # and its decision is spent. Doing it here rather than in a command a
        # person must remember means the obligation is met by the process that
        # is already running, and doing it only when nothing is claimable means
        # it never competes with a ticket for the provider's rate limit.
        swept = settle.sweep(conn, deps.gateway, tenant_id)
        counters.settled += swept.changed()
        return False

    counters.claimed += 1
    runner = RUNNERS[work.stage.stage]

    try:
        result = runner(conn, deps, work)
    except Exception as exc:  # noqa: BLE001 - one bad ticket must not stop the worker
        # Rolled back first: whatever the stage wrote before it broke is not
        # half-applied, and the failure is then recorded in its own clean
        # transaction. Without the rollback the record of the failure would
        # itself fail, and the stage would be stuck `running` until its lease
        # passed, over and over.
        conn.rollback()
        counters.crashed += 1
        log.exception("stage %s crashed on ticket %s", work.stage.stage, work.ticket.id)
        queue.fail(
            conn,
            work.stage.id,
            error_code="stage_crashed",
            error_text=f"{exc.__class__.__name__}: {exc}",
            retry=False,
        )
        _skip_rest(conn, work)
        queue.refresh_status(conn, work.ticket.tenant_id, work.ticket.id)
        conn.commit()
        return True

    _apply(conn, work, result)
    # The cached status, recomputed from the stages this transaction just
    # changed, so a listing is right the moment the stage commits rather than
    # when someone next runs `rebuild`.
    queue.refresh_status(conn, work.ticket.tenant_id, work.ticket.id)
    counters.record(result.verdict)
    conn.commit()
    return True


def _apply(conn: DbConnection, work: Claimed, result: StageResult) -> None:
    """Turn a stage's answer into rows."""
    if result.verdict is Verdict.DONE:
        queue.finish(conn, work.stage.id, StageStatus.DONE)
    elif result.verdict is Verdict.SKIPPED:
        queue.finish(conn, work.stage.id, StageStatus.SKIPPED)
    elif result.verdict is Verdict.RETRY:
        queue.fail(
            conn,
            work.stage.id,
            error_code=result.error_code,
            error_text=result.error_text,
            retry=True,
        )
    elif result.verdict is Verdict.PARKED:
        assert result.until is not None, "a parked stage must say until when"
        queue.park(
            conn,
            work.stage.id,
            error_code=result.error_code,
            error_text=result.error_text,
            until=result.until,
        )
    else:
        queue.fail(
            conn,
            work.stage.id,
            error_code=result.error_code,
            error_text=result.error_text,
            retry=False,
        )

    if result.skip_after is not None:
        queue.skip_remaining(
            conn, work.ticket.tenant_id, work.ticket.id, after=result.skip_after
        )
    elif result.verdict is Verdict.FAILED:
        # A failed stage stops the ticket. Everything after it is skipped so
        # the ticket reaches a terminal state and shows up in `degraded`,
        # rather than sitting `pending` forever and inflating M9.
        _skip_rest(conn, work)


def _skip_rest(conn: DbConnection, work: Claimed) -> None:
    queue.skip_remaining(
        conn, work.ticket.tenant_id, work.ticket.id, after=work.stage.stage
    )


def drain(
    database_url: str,
    deps: Deps,
    tenant_id: str,
    *,
    max_steps: int = 1000,
) -> Counters:
    """Run stages until there is nothing left to claim. One thread.

    This is what the tests and `nivaranam run --once` use: it finishes and
    says what it did, rather than looping forever. `max_steps` is a guard
    against a stage that keeps retrying -- a test that hung would be worse
    than one that failed.
    """
    counters = Counters()
    conn = connect(database_url)
    try:
        for _ in range(max_steps):
            if not run_one(conn, deps, tenant_id, counters):
                return counters
        log.warning("drain hit max_steps=%s with work still claimable", max_steps)
        return counters
    finally:
        conn.close()


@dataclass
class Worker:
    """Several threads, each with its own connection, until told to stop."""

    database_url: str
    deps: Deps
    tenant_id: str
    threads: int = 4
    counters: Counters = field(default_factory=Counters)
    _stop: threading.Event = field(default_factory=threading.Event)
    _running: list[threading.Thread] = field(default_factory=list)

    def start(self) -> None:
        for index in range(self.threads):
            thread = threading.Thread(
                target=self._loop, name=f"nivaranam-worker-{index}", daemon=True
            )
            thread.start()
            self._running.append(thread)
        log.info("worker started with %s thread(s) for tenant %s", self.threads, self.tenant_id)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        for thread in self._running:
            thread.join(timeout=timeout)
        self._running.clear()

    def _loop(self) -> None:
        conn = connect(self.database_url)
        try:
            while not self._stop.is_set():
                try:
                    did_something = run_one(conn, self.deps, self.tenant_id, self.counters)
                except Exception:  # noqa: BLE001 - the loop itself must survive
                    log.exception("worker loop error")
                    conn.rollback()
                    did_something = False
                if not did_something:
                    self._stop.wait(IDLE_SLEEP_S)
        finally:
            conn.close()


def wait_until_quiet(
    database_url: str, tenant_id: str, *, timeout_s: float = 30.0
) -> bool:
    """Block until no stage is claimable. Used by tests, not by the worker.

    Polls rather than listening: a `LISTEN/NOTIFY` version would be a second
    mechanism to get wrong for something only the tests need.
    """
    deadline = time.monotonic() + timeout_s
    conn = connect(database_url)
    try:
        while time.monotonic() < deadline:
            with conn.cursor() as cur:
                cur.execute(
                    "select count(*) as n from ticket_stage "
                    "where tenant_id = %s and status in ('pending', 'running')",
                    (tenant_id,),
                )
                row = cur.fetchone()
            conn.commit()
            if row is not None and int(row["n"]) == 0:
                return True
            time.sleep(0.1)
        return False
    finally:
        conn.close()

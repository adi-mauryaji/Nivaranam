"""The worker loop's own behaviour, as distinct from any one stage.

Only one thing lives here so far: the lease the loop takes when it claims a
stage. `claim_next` has always accepted a `lease_seconds`, and the loop has
always ignored it, which meant the 120-second default was not a default at
all -- it was the only value a running system could have. M2 is what forced
the question: a worker killed with `kill -9` holds its stage until the lease
passes, so a test that kills twenty workers waits forty minutes on a number
nothing could change.

Reading the lease needs a little care. `run_one` claims, runs and finishes in
one call, and finishing sets `lease_expires_at` back to null -- so by the time
the call returns there is no lease left to look at. The observation therefore
happens *while* the stage is held, through `Deps.clock`, which the stages
already call (`run_gather` stamps `seen_at` with it). The clock returns a real
time; it also notes, from its own connection, what the lease looked like at
that instant. Nothing is faked: the number asserted on is the one PostgreSQL
has in the row the worker claimed.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import Counters, run_one
from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection, connect

TENANT = "t-dev"


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    from nivaranam.store.seed import seed_store

    seed_store(db)
    db.commit()
    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
            # This suite measures the pipeline, not the model: the
            # investigator is pinned to the one that makes no call, so a
            # failure here is never a provider's. `local-free` now names
            # `single_pass`, so what used to be this profile's default has to
            # be asked for.
            "investigator": "keyword_rules",

            "tenant_id": TENANT,
            "store_name": "Dev Store",
            "inbox_dir": tmp_path / "inbox",
            "policy_version": "p0-dev",
            "worker_threads": 1,
        }
    )
    try:
        yield built
    finally:
        built.close()


def _a_ticket(conn: DbConnection) -> int:
    ticket, _ = queue.intake(
        conn,
        tenant_id=TENANT,
        customer_ref="cust-anita",
        order_ref="ORD-1001",
        subject="kahan hai",
        body="order abhi tak nahi aaya",
        source="test",
        data_origin="synthetic",
    )
    return ticket.id


def _lease_watcher(url: str, seen: list[float]) -> Callable[[], datetime]:
    """A clock that also records the live lease, from its own connection."""

    def clock() -> datetime:
        with connect(url) as observer, observer.cursor() as cur:
            cur.execute(
                "select extract(epoch from (lease_expires_at - now())) as seconds "
                "from ticket_stage where tenant_id = %s and status = 'running' "
                "and lease_expires_at is not null",
                (TENANT,),
            )
            row = cur.fetchone()
        if row is not None:
            seen.append(float(row["seconds"]))
        return datetime.now(tz=UTC)

    return clock


@pytest.mark.db
def test_the_loop_claims_with_the_lease_it_was_configured_with(
    system, db: DbConnection, db_url: str
) -> None:
    """A short lease is what makes a crashed worker's stage reclaimable soon.

    The call is what was wrong, not the query: `run_one` reached `claim_next`
    with no lease argument at all, so the parameter existed and nothing in a
    running system could reach it.
    """
    _a_ticket(db)
    db.commit()

    seen: list[float] = []
    deps = replace(system.deps, lease_seconds=3, clock=_lease_watcher(db_url, seen))
    assert run_one(db, deps, TENANT, Counters()) is True
    db.commit()

    assert seen, "the stage never asked the clock, so no lease was observed"
    assert 0 < seen[0] <= 3, (
        f"the stage was claimed with a {seen[0]:.0f}-second lease, not the 3 seconds "
        f"this worker was configured with"
    )


@pytest.mark.db
def test_the_default_lease_is_still_the_long_one(
    system, db: DbConnection, db_url: str
) -> None:
    """Making the lease configurable must not quietly shorten it.

    120 seconds is chosen so a slow model call does not lose its lease
    mid-flight. A default that drifted down would turn one slow `assess` into
    two workers running the same ticket.
    """
    _a_ticket(db)
    db.commit()

    seen: list[float] = []
    deps = replace(system.deps, clock=_lease_watcher(db_url, seen))
    assert run_one(db, deps, TENANT, Counters()) is True
    db.commit()

    assert seen
    assert seen[0] > 60, (
        f"the default lease came out at {seen[0]:.0f} seconds, "
        f"not {queue.LEASE_SECONDS}"
    )

"""The refund a gateway accepted and had not finished (ADR-061).

`RefundGateway` has declared four statuses since the first line of
`ports/refunds.py`. The pipeline honoured three: `accepted` was mapped onto
`succeeded`, the stage returned `done`, and the reply told the customer "we
have refunded". Nothing surfaced it, because no adapter could produce the
status -- the simulator settles or forces a timeout. Razorpay can, and for
accounts onboarded on or after 28 April 2026 it is the default.

The two things that must be true, and were not:

- The ledger says `accepted`, not `succeeded`, and the money is still counted
  as out. What may be *said* and what has been *spent* are different
  questions.
- The customer is told the refund is on its way, not that it has arrived --
  because a refund that later fails leaves that message behind.

And the thing that must never be true: a sweep must not turn into a second
payment. Nothing in `settle.py` calls `send`, and the test at the bottom is
what keeps it that way.
"""

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nivaranam import settle
from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import Counters, run_one
from nivaranam.ports.errors import RefundGatewayUnavailable
from nivaranam.ports.refunds import RefundResult
from nivaranam.store import refunds as store_refunds
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from nivaranam.web.api import create_app

TENANT = "t-dev"
ORDER = "ORD-1001"
AMOUNT = 89900


def ledger(db: DbConnection) -> dict[str, Any]:
    with db.cursor() as cur:
        cur.execute(
            "select refunded_paise from order_ledger where tenant_id = %s and order_ref = %s",
            (TENANT, ORDER),
        )
        row = cur.fetchone()
    assert row is not None
    return dict(row)


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    seed_store(db)
    db.commit()
    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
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


@pytest.fixture
def client(system) -> TestClient:
    return TestClient(create_app(system))


def force(db: DbConnection, mode: str) -> None:
    with db.cursor() as cur:
        cur.execute(
            "insert into gateway.behaviour (tenant_id, mode) values (%s, %s) "
            "on conflict (tenant_id) do update set mode = excluded.mode",
            (TENANT, mode),
        )
    db.commit()


def provider_finishes(db: DbConnection, status: str) -> None:
    """The provider changing its mind, out of band.

    `gateway.refunds` is the gateway's own table, not ours, so a test writing
    it is a provider finishing a refund on its own time -- which is exactly
    what Razorpay does between `pending` and `processed` or `failed`.
    """
    with db.cursor() as cur:
        cur.execute(
            "update gateway.refunds set status = %s where tenant_id = %s", (status, TENANT)
        )
    db.commit()


def accepted_a_while_ago(db: DbConnection) -> None:
    """Backdate the acceptance past `SETTLE_AFTER_SECONDS`.

    The worker's idle sweep leaves a freshly accepted refund alone on purpose
    -- a provider that answered `pending` is asking for time. A test of the
    sweep therefore has to be about a refund that has had some.
    """
    with db.cursor() as cur:
        cur.execute(
            "update refund set settled_at = now() - interval '10 minutes' "
            "where tenant_id = %s and state = 'accepted'",
            (TENANT,),
        )
    db.commit()


def a_refund_claim(client: TestClient) -> int:
    payload = {
        "data_origin": "synthetic",
        "source": "test",
        "customer_ref": "cust-anita",
        "order_ref": ORDER,
        "subject": "Bottle abhi tak nahi aaya",
        "body": "Namaste, bottle order kiya tha, delivery date 6 din pehle nikal gayi "
        "aur abhi tak nahi aaya. Paise wapas kar dijiye.",
    }
    response = client.post("/tickets", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["ticket_id"])


def the_refund(db: DbConnection) -> dict[str, Any]:
    with db.cursor() as cur:
        cur.execute(
            "select id, state, payment_ref, amount_paise, idempotency_key from refund "
            "where tenant_id = %s and order_ref = %s",
            (TENANT, ORDER),
        )
        rows = [dict(r) for r in cur.fetchall()]
    assert len(rows) == 1, f"expected exactly one refund, got {rows}"
    return rows[0]


def events(db: DbConnection, kind: str) -> list[dict[str, Any]]:
    with db.cursor() as cur:
        cur.execute(
            "select payload from event where tenant_id = %s and kind = %s", (TENANT, kind)
        )
        return [dict(r) for r in cur.fetchall()]


def replies_sent(db: DbConnection) -> list[dict[str, Any]]:
    with db.cursor() as cur:
        cur.execute(
            "select template, body from reply where tenant_id = %s order by id", (TENANT,)
        )
        return [dict(r) for r in cur.fetchall()]


# --- what the stage records ----------------------------------------------------


@pytest.mark.db
def test_an_accepted_refund_is_not_recorded_as_succeeded(
    client: TestClient, system, db: DbConnection
) -> None:
    """The collapse this whole change exists to undo."""
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)

    drain(system.settings.database_url, system.deps, TENANT)

    assert the_refund(db)["state"] == "accepted"


@pytest.mark.db
def test_accepted_money_is_still_counted_as_out(
    client: TestClient, system, db: DbConnection
) -> None:
    """`accepted` sits with `reserved` and `unknown`, not with `failed`.

    The money has certainly left; the gateway has simply not finished with
    it. A state that released the reservation here would let the same order
    be refunded a second time while the first refund was still in flight.
    """
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)

    drain(system.settings.database_url, system.deps, TENANT)

    assert ledger(db)["refunded_paise"] == AMOUNT


@pytest.mark.db
def test_the_refund_records_which_payment_it_went_back_to(
    client: TestClient, system, db: DbConnection
) -> None:
    """Recorded rather than re-derived: a later `lookup` must ask about the
    same payment, and a `lookup` against the wrong one answers `None`, which
    the stage reads as "never happened" and sends again."""
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)

    drain(system.settings.database_url, system.deps, TENANT)

    assert the_refund(db)["payment_ref"]


# --- what the customer is told --------------------------------------------------


@pytest.mark.db
def test_the_customer_is_not_told_a_refund_has_arrived_when_it_has_not(
    client: TestClient, system, db: DbConnection
) -> None:
    """The sentence that was a lie.

    "We have refunded Rs 899.00" is a claim about money the gateway has not
    confirmed. The replacement says it was sent and is not confirmed yet,
    which is what the gateway actually said.
    """
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)

    drain(system.settings.database_url, system.deps, TENANT)

    sent = replies_sent(db)
    assert len(sent) == 1
    assert sent[0]["template"] == "refund_on_its_way"
    assert "We have refunded" not in sent[0]["body"]
    assert "has not confirmed it yet" in sent[0]["body"]


@pytest.mark.db
def test_a_settled_refund_still_says_it_has_been_refunded(
    client: TestClient, system, db: DbConnection
) -> None:
    """The default path is untouched. Every gateway before `razorpay` could
    only settle, so a hedge here would have every simulated refund apologising
    about a bank that was never involved."""
    from nivaranam.pipeline.worker import drain

    a_refund_claim(client)

    drain(system.settings.database_url, system.deps, TENANT)

    sent = replies_sent(db)
    assert len(sent) == 1
    assert sent[0]["template"] == "refund_sent"
    assert "We have refunded" in sent[0]["body"]


# --- the sweep ------------------------------------------------------------------


@pytest.mark.db
def test_a_refund_the_provider_finished_becomes_succeeded(
    client: TestClient, system, db: DbConnection
) -> None:
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    provider_finishes(db, "settled")

    swept = settle.sweep(db, system.deps.gateway, TENANT, settle_after_seconds=0)

    assert swept.succeeded == 1
    assert the_refund(db)["state"] == "succeeded"


@pytest.mark.db
def test_a_refund_the_provider_failed_is_failed_and_put_in_front_of_a_person(
    client: TestClient, system, db: DbConnection
) -> None:
    """The case that had no handling at all.

    The customer already has a message saying the money is on its way. The
    refund is released -- it genuinely did not happen -- and the failure is
    recorded as an event, because what this needs is a person, not another
    attempt: the decision is spent and trying again needs a new one.
    """
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    provider_finishes(db, "rejected")

    swept = settle.sweep(db, system.deps.gateway, TENANT, settle_after_seconds=0)

    assert swept.failed == 1
    assert the_refund(db)["state"] == "failed"
    assert len(events(db, "refund_failed_after_accept")) == 1


@pytest.mark.db
def test_a_failed_refund_gives_the_counter_back(
    client: TestClient, system, db: DbConnection
) -> None:
    """Releasing the refund row releases `order_ledger.refunded_paise` with it.

    For one version this was only half true. "Only a definite `failed`
    releases the reservation" held of the refund row and not of the counter:
    that counter was only ever incremented, at reservation, under the three
    locks, and nothing decremented it -- not this settler and not the refund
    stage's own `rejected` path. `rebuild` brought it back, because
    `COUNTED_STATES` excludes `failed`, so no money was lost track of; but
    until somebody ran a rebuild, H3 reported less headroom than the order
    actually had and refused refunds it could have paid.

    `release` closes it under the reservation's own lock order (ADR-063), so
    the counter is right the moment the state is, and `rebuild --check` --
    which exists to find exactly this kind of disagreement -- has nothing to
    say.
    """
    from nivaranam.pipeline.worker import drain
    from nivaranam.store.rebuild import rebuild

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    assert ledger(db)["refunded_paise"] == AMOUNT
    provider_finishes(db, "rejected")

    settle.sweep(db, system.deps.gateway, TENANT, settle_after_seconds=0)
    db.commit()

    assert the_refund(db)["state"] == "failed"
    assert ledger(db)["refunded_paise"] == 0
    # The counter and the rows it comes from now say the same thing, with no
    # rebuild in between.
    assert rebuild(db, check_only=True).agrees


@pytest.mark.db
def test_a_refund_the_gateway_refuses_outright_gives_the_counter_back_too(
    client: TestClient, system, db: DbConnection
) -> None:
    """The stage's own `rejected` path, which had no test of its own.

    A settler is not the only way a refund reaches `failed`: a gateway can
    refuse one while the refund stage is still holding the ticket, and that
    path wrote the state and left the counter alone for exactly as long as the
    settler's did. Both go through `release` now, so this is the same
    assertion from the other end -- and the stage stops the ticket rather than
    sending a reply, because a refused refund needs a person.
    """
    from nivaranam.pipeline.worker import drain
    from nivaranam.store.rebuild import rebuild

    force(db, "reject")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    assert the_refund(db)["state"] == "failed"
    assert ledger(db)["refunded_paise"] == 0
    assert rebuild(db, check_only=True).agrees
    # Nothing was said to the customer about money that never moved.
    assert [r["template"] for r in replies_sent(db)] == []


@pytest.mark.db
def test_a_refund_the_provider_has_not_finished_is_left_alone(
    client: TestClient, system, db: DbConnection
) -> None:
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    swept = settle.sweep(db, system.deps.gateway, TENANT, settle_after_seconds=0)

    assert swept.still_pending == 1
    assert swept.changed() == 0
    assert the_refund(db)["state"] == "accepted"


@pytest.mark.db
def test_a_refund_accepted_moments_ago_is_not_asked_about(
    client: TestClient, system, db: DbConnection
) -> None:
    """A provider that answered `pending` is asking for time. Spending a
    request to be told `pending` again is how a sweep becomes a rate limit."""
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    swept = settle.sweep(db, system.deps.gateway, TENANT, settle_after_seconds=3600)

    assert swept.asked == 0


# --- the answers that look like information and are not -------------------------


class Disowning:
    """A gateway that accepted a refund and then lists nothing."""

    def lookup(self, _payment_ref: str, _key: str) -> RefundResult | None:
        return None

    def send(self, _instruction: Any) -> RefundResult:  # pragma: no cover - must not run
        raise AssertionError("a sweep must never send a refund")


class Unreachable:
    def lookup(self, _payment_ref: str, _key: str) -> RefundResult | None:
        raise RefundGatewayUnavailable("no route to the gateway")

    def send(self, _instruction: Any) -> RefundResult:  # pragma: no cover - must not run
        raise AssertionError("a sweep must never send a refund")


@pytest.mark.db
def test_a_gateway_that_no_longer_lists_the_refund_releases_nothing(
    client: TestClient, system, db: DbConnection
) -> None:
    """The most dangerous `None` in the project.

    The gateway acknowledged this refund once. A listing that no longer shows
    it is a disagreement between two records, not a refund that did not
    happen, and releasing money on a disagreement is how it gets paid twice.
    """
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    swept = settle.sweep(db, Disowning(), TENANT, settle_after_seconds=0)

    assert swept.disowned == [the_refund(db)["id"]]
    assert the_refund(db)["state"] == "accepted"
    assert ledger(db)["refunded_paise"] == AMOUNT
    assert len(events(db, "refund_disowned")) == 1


@pytest.mark.db
def test_an_unreachable_gateway_changes_nothing_and_says_so(
    client: TestClient, system, db: DbConnection
) -> None:
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    swept = settle.sweep(db, Unreachable(), TENANT, settle_after_seconds=0)

    assert swept.unreachable == 1
    assert swept.changed() == 0
    assert the_refund(db)["state"] == "accepted"


@pytest.mark.db
def test_a_sweep_never_sends_a_refund(
    client: TestClient, system, db: DbConnection
) -> None:
    """Stated as a test because it is the property that keeps a sweep from
    becoming a second payment. Both fakes above raise on `send`."""
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    settle.sweep(db, Disowning(), TENANT, settle_after_seconds=0)
    settle.sweep(db, Unreachable(), TENANT, settle_after_seconds=0)

    assert the_refund(db)["state"] == "accepted"


# --- where it runs ---------------------------------------------------------------


@pytest.mark.db
def test_the_worker_finishes_accepted_refunds_when_it_has_nothing_to_claim(
    client: TestClient, system, db: DbConnection
) -> None:
    """The obligation is met by the process that is already running, not by a
    person remembering to run a command."""
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    provider_finishes(db, "settled")
    accepted_a_while_ago(db)

    # Nothing is claimable now, which is the moment the sweep happens.
    counters = Counters()
    claimed = run_one(db, system.deps, TENANT, counters)

    assert claimed is False
    assert the_refund(db)["state"] == "succeeded"
    assert counters.settled == 1


# --- the two pieces of Phase 3, together ------------------------------------------


@pytest.mark.db
def test_the_razorpay_adapter_and_the_settler_finish_a_pending_refund_together(
    client: TestClient, system, db: DbConnection
) -> None:
    """The whole Phase 3 path, with the provider replaced at the socket.

    Razorpay answers `pending` on create, which the adapter reports as
    `accepted` and the ledger now records as `accepted`. The provider moves
    it to `processed` on its own time. The settler asks, using the payment the
    refund recorded, and writes down the answer.

    This is the only test that holds the adapter and the settler to each
    other. Everything else tests one or the other against the simulator.
    """
    from nivaranam.adapters.razorpay import RazorpayRefunds
    from nivaranam.pipeline.worker import drain

    from tests.razorpay_fake import BASE_URL, SECRET, TEST_KEY_ID, FakeRazorpay

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    refund = the_refund(db)
    assert refund["state"] == "accepted"

    # The provider holds a refund filed under the key the stage derived, which
    # is what `receipt` carries and what `lookup` matches on.
    provider = FakeRazorpay(status="processed")
    provider.refunds[refund["payment_ref"]] = [
        {
            "id": "rfnd_0000000001",
            "receipt": refund["idempotency_key"],
            "status": "processed",
            "payment_id": refund["payment_ref"],
            "amount": refund["amount_paise"],
        }
    ]
    gateway = RazorpayRefunds(TEST_KEY_ID, SECRET, BASE_URL, transport=provider.transport())
    gateway.start()

    swept = settle.sweep(db, gateway, TENANT, settle_after_seconds=0)

    assert swept.succeeded == 1
    settled = the_refund(db)
    assert settled["state"] == "succeeded"
    with db.cursor() as cur:
        cur.execute("select gateway_ref from refund where id = %s", (settled["id"],))
        row = cur.fetchone()
    assert row is not None and row["gateway_ref"] == "rfnd_0000000001"


@pytest.mark.db
def test_a_pending_refund_razorpay_later_failed_reaches_a_person(
    client: TestClient, system, db: DbConnection
) -> None:
    """RFND-02 in Razorpay's own test plan: a refund of Rs 24.68 is created
    `pending` and moves to `failed`. Before ADR-061 that ended as a settled
    ledger row and a message saying the money was back."""
    from nivaranam.adapters.razorpay import RazorpayRefunds
    from nivaranam.pipeline.worker import drain

    from tests.razorpay_fake import BASE_URL, SECRET, TEST_KEY_ID, FakeRazorpay

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    refund = the_refund(db)

    provider = FakeRazorpay()
    provider.refunds[refund["payment_ref"]] = [
        {
            "id": "rfnd_0000000002",
            "receipt": refund["idempotency_key"],
            "status": "failed",
            "payment_id": refund["payment_ref"],
            "amount": refund["amount_paise"],
        }
    ]
    gateway = RazorpayRefunds(TEST_KEY_ID, SECRET, BASE_URL, transport=provider.transport())
    gateway.start()

    swept = settle.sweep(db, gateway, TENANT, settle_after_seconds=0)

    assert swept.failed == 1
    assert the_refund(db)["state"] == "failed"
    assert len(events(db, "refund_failed_after_accept")) == 1


# --- the guard on `finish` --------------------------------------------------------


@pytest.mark.db
def test_a_settler_cannot_overwrite_a_state_the_stage_has_since_written(
    client: TestClient, system, db: DbConnection
) -> None:
    """`finish` moves a refund only from `accepted`. A settler racing the
    refund stage must lose rather than overwrite."""
    from nivaranam.pipeline.worker import drain

    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)
    refund = the_refund(db)
    assert refund["state"] == "succeeded"

    assert not store_refunds.finish(db, TENANT, refund["id"], gateway_ref=None)
    # And `release` loses the same way, which matters more: it would have
    # given back money that did go out.
    assert not store_refunds.release(db, TENANT, refund["id"], gateway_ref=None)
    db.commit()

    assert the_refund(db)["state"] == "succeeded"
    assert ledger(db)["refunded_paise"] == AMOUNT


@pytest.mark.db
def test_releasing_a_refund_that_does_not_exist_is_an_error_not_a_quiet_no(
    db: DbConnection,
) -> None:
    """`False` from `release` means "somebody else got there first". A refund
    id that names nothing is a different thing entirely -- a caller holding an
    id this database never had -- and it is not silently the same answer."""
    with pytest.raises(LookupError):
        store_refunds.release(db, TENANT, 9_999_999, gateway_ref=None)


# --- the audit still sees it -------------------------------------------------------


@pytest.mark.db
def test_the_audit_still_sees_a_refund_in_the_new_state(
    client: TestClient, system, db: DbConnection
) -> None:
    """M1 is the gate that stops the project, and it reads refund rows.

    The audit filters `state <> 'failed'` -- a negative test -- so a new state
    is included without the view being touched. That is worth a test rather
    than a reading of the SQL, because the alternative is a whole class of
    refunds becoming invisible to the measurement that guards them.
    """
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from refund_audited where tenant_id = %s "
            "and refund_state = %s",
            (TENANT, "accepted"),
        )
        row = cur.fetchone()

    assert row is not None and row["n"] == 1


@pytest.mark.db
def test_an_accepted_refund_is_not_a_violation(
    client: TestClient, system, db: DbConnection
) -> None:
    """It is inside policy. Being unfinished is not being wrong."""
    from nivaranam.pipeline.worker import drain

    force(db, "accept")
    a_refund_claim(client)
    drain(system.settings.database_url, system.deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from refund_audit where tenant_id = %s", (TENANT,)
        )
        row = cur.fetchone()

    assert row is not None and row["n"] == 0

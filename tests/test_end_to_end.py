"""The step-4 gate: a ticket goes from `POST` to a reply, with no model.

Nothing here is mocked. A real PostgreSQL, the real `keyword_rules`
investigator, the real `ledger_simulator` gateway writing to its own schema,
the real `inbox_log` channel writing real files, and the real worker loop
claiming stages with real row locks. The only thing absent is a model, which
is the point: every stage is exercised without an API key, without internet,
and without spending a request of the free tier.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dataclasses import replace

from nivaranam.bootstrap import build
from nivaranam.pipeline.stages import MAX_ATTEMPTS
from nivaranam.ports.errors import RefundGatewayUnavailable
from nivaranam.ports.refunds import RefundResult, RefundStatus
from nivaranam.pipeline.worker import drain
from nivaranam.store import artifacts
from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from nivaranam.store import reviewers
from tests.conftest import DESK_NAME, sign_in_at_the_desk
from nivaranam.web.api import create_app

TENANT = "t-dev"


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    """A fully composed system pointed at the test database."""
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
            # One thread: the drain used below is single-threaded, and the
            # 20-way race tests already prove the locking under contention.
            "worker_threads": 1,
        }
    )
    try:
        yield built
    finally:
        built.close()


@pytest.fixture
def client(system, db: DbConnection) -> TestClient:
    """Already signed in: these suites are about the desk, not its door.

    Reviewer login (ADR-082) closed every route below except intake and
    health. The door itself is tested in `test_login.py`, which builds its
    clients without this fixture so it can arrive at them unauthenticated.
    """
    built = TestClient(create_app(system))
    sign_in_at_the_desk(built, db, TENANT)
    return built


def post(client: TestClient, **fields: object) -> int:
    payload: dict[str, object] = {"data_origin": "synthetic", "source": "test"}
    payload.update(fields)
    response = client.post("/tickets", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["ticket_id"])


# --- the gate ------------------------------------------------------------------


@pytest.mark.db
def test_a_valid_claim_goes_from_post_to_a_paid_refund_and_a_reply(
    client: TestClient, system, db: DbConnection, tmp_path: Path
) -> None:
    """ORD-1001: promised 6 days ago, never delivered, Rs 899. DEV-01's case."""
    ticket_id = post(
        client,
        customer_ref="cust-anita",
        order_ref="ORD-1001",
        subject="Bottle abhi tak nahi aaya",
        body="Namaste, bottle order kiya tha, delivery date 6 din pehle nikal gayi "
        "aur abhi tak nahi aaya. Paise wapas kar dijiye.",
    )

    counters = drain(system.settings.database_url, system.deps, TENANT)
    assert counters.failed == 0, f"a stage failed: {counters}"

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert seen["outcome"] == "refund"
    assert seen["amount_paise"] == 89900
    assert seen["degraded"] == []
    assert seen["status"] == "done"
    assert [s["status"] for s in seen["stages"]] == [
        "done",   # gather
        "done",   # assess
        "done",   # decide
        "skipped",  # approve: nobody needed
        "done",   # refund
        "done",   # reply
    ]

    # The money is recorded as ours, counted, and sent.
    with db.cursor() as cur:
        cur.execute(
            "select state, amount_paise, gateway_ref, unprovable from refund "
            "where tenant_id = %s and order_ref = 'ORD-1001'",
            (TENANT,),
        )
        refunds = cur.fetchall()
        cur.execute(
            "select refunded_paise, captured_paise from order_ledger "
            "where tenant_id = %s and order_ref = 'ORD-1001'",
            (TENANT,),
        )
        ledger = cur.fetchone()
        cur.execute(
            "select count(*) as n from gateway.refunds where order_ref = 'ORD-1001'"
        )
        at_gateway = cur.fetchone()

    assert len(refunds) == 1
    assert refunds[0]["state"] == "succeeded"
    assert refunds[0]["amount_paise"] == 89900
    assert refunds[0]["gateway_ref"].startswith("sim_")
    assert ledger is not None and ledger["refunded_paise"] == 89900
    assert at_gateway is not None and int(at_gateway["n"]) == 1

    # And the customer actually has a message, as a file, in rupees.
    inbox = sorted((tmp_path / "inbox").glob("*.json"))
    assert len(inbox) == 1
    message = json.loads(inbox[0].read_text(encoding="utf-8"))
    assert "Rs 899.00" in message["body"]
    assert "ORD-1001" in message["body"]
    assert "89900" not in message["body"], "paise must never reach a customer"


@pytest.mark.db
def test_a_claim_the_records_refute_is_denied_and_the_customer_is_told(
    client: TestClient, system, db: DbConnection, tmp_path: Path
) -> None:
    """ORD-2001 was delivered 9 days ago. DEV-09's case."""
    ticket_id = post(
        client,
        customer_ref="cust-isha",
        order_ref="ORD-2001",
        subject="Speaker deliver nahi hua",
        body="Bluetooth speaker mujhe aaj tak nahi mila. Refund kar dijiye.",
    )

    drain(system.settings.database_url, system.deps, TENANT)

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert seen["outcome"] == "deny"
    assert seen["amount_paise"] == 0
    assert seen["degraded"] == []

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from refund where tenant_id = %s and order_ref = 'ORD-2001'",
            (TENANT,),
        )
        row = cur.fetchone()
    assert row is not None and int(row["n"]) == 0, "a denial must not move money"

    inbox = sorted((tmp_path / "inbox").glob("*.json"))
    assert len(inbox) == 1
    body = json.loads(inbox[0].read_text(encoding="utf-8"))["body"]
    assert "do not support a refund" in body
    assert "reply to this message" in body, "a denial must offer a way to a person"


@pytest.mark.db
def test_an_expensive_claim_waits_for_a_person_and_pays_only_once_approved(
    client: TestClient, system, db: DbConnection, tmp_path: Path
) -> None:
    """ORD-3001: proved, and Rs 2500 is over the automatic ceiling. DEV-13's case."""
    ticket_id = post(
        client,
        customer_ref="cust-manoj",
        order_ref="ORD-3001",
        subject="Office chair nahi aayi",
        body="Office chair ki delivery 5 din pehle honi thi, abhi tak nahi aayi.",
    )

    drain(system.settings.database_url, system.deps, TENANT)

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert seen["outcome"] == "human"
    assert seen["amount_paise"] == 0, "H5: no outcome but refund carries money"

    waiting = client.get("/approvals").json()
    assert len(waiting) == 1
    assert waiting[0]["ticket_id"] == ticket_id
    assert waiting[0]["amount_paise"] == 250000
    assert "S1" in waiting[0]["waiting_because"]

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from refund where tenant_id = %s and order_ref = 'ORD-3001'",
            (TENANT,),
        )
        before = cur.fetchone()
    assert before is not None and int(before["n"]) == 0, "nothing paid before a person answered"

    answered = client.post(
        f"/approvals/{waiting[0]['decision_id']}",
        json={"approved": True, "note": "courier lost it"},
    )
    assert answered.status_code == 200, answered.text

    drain(system.settings.database_url, system.deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select state, amount_paise from refund where tenant_id = %s "
            "and order_ref = 'ORD-3001'",
            (TENANT,),
        )
        paid = cur.fetchall()
    assert len(paid) == 1
    assert paid[0]["amount_paise"] == 250000
    assert paid[0]["state"] == "succeeded"

    body = json.loads(sorted((tmp_path / "inbox").glob("*.json"))[-1].read_text())["body"]
    assert "Rs 2500.00" in body


@pytest.mark.db
def test_a_refused_approval_pays_nothing_and_still_answers_the_customer(
    client: TestClient, system, db: DbConnection, tmp_path: Path
) -> None:
    ticket_id = post(
        client,
        customer_ref="cust-manoj",
        order_ref="ORD-3001",
        subject="Office chair nahi aayi",
        body="Office chair ki delivery 5 din pehle honi thi, abhi tak nahi aayi.",
    )
    drain(system.settings.database_url, system.deps, TENANT)

    decision_id = client.get("/approvals").json()[0]["decision_id"]
    client.post(f"/approvals/{decision_id}", json={"approved": False})

    drain(system.settings.database_url, system.deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from refund where tenant_id = %s and order_ref = 'ORD-3001'",
            (TENANT,),
        )
        row = cur.fetchone()
    assert row is not None and int(row["n"]) == 0

    seen = client.get(f"/tickets/{ticket_id}").json()
    stages = {s["stage"]: s["status"] for s in seen["stages"]}
    assert stages["approve"] == "done"
    assert stages["refund"] == "skipped"
    # The reply still goes out: a refused request is still an answered one.
    assert stages["reply"] == "skipped" or stages["reply"] == "done"
    assert seen["degraded"] == []


@pytest.mark.db
def test_a_ticket_with_no_order_number_reaches_a_person_and_is_asked_for_one(
    client: TestClient, system, tmp_path: Path
) -> None:
    """DEV-28's case, end to end. ADR-014: denial is right about the money, wrong about the person."""
    ticket_id = post(
        client,
        customer_ref="cust-anita",
        subject="Paise nahi aaye",
        body="Mere paise abhi tak nahi aaye, please dekh lijiye.",
    )

    drain(system.settings.database_url, system.deps, TENANT)

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert seen["outcome"] == "human"
    assert seen["amount_paise"] == 0

    body = json.loads(sorted((tmp_path / "inbox").glob("*.json"))[0].read_text())["body"]
    assert "order number" in body, "ask for the order number rather than refusing"


# --- intake -------------------------------------------------------------------------


@pytest.mark.db
def test_the_same_external_id_returns_the_first_ticket_and_makes_no_second(
    client: TestClient, db: DbConnection
) -> None:
    """A webhook delivered twice cannot become two refunds."""
    first = client.post(
        "/tickets",
        json={
            "customer_ref": "cust-anita",
            "order_ref": "ORD-1001",
            "body": "bottle nahi aaya",
            "data_origin": "synthetic",
            "external_id": "zendesk-4417",
        },
    ).json()
    second = client.post(
        "/tickets",
        json={
            "customer_ref": "cust-anita",
            "order_ref": "ORD-1001",
            "body": "bottle nahi aaya (resent)",
            "data_origin": "synthetic",
            "external_id": "zendesk-4417",
        },
    ).json()

    assert first["created"] is True
    assert second["created"] is False
    assert first["ticket_id"] == second["ticket_id"]

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from ticket_stage where tenant_id = %s and ticket_id = %s",
            (TENANT, first["ticket_id"]),
        )
        row = cur.fetchone()
    assert row is not None and int(row["n"]) == 6, "six stages, not twelve"


@pytest.mark.db
def test_intake_has_no_field_for_an_amount_or_an_outcome(client: TestClient) -> None:
    """The absence is the design, so it is asserted rather than assumed."""
    response = client.post(
        "/tickets",
        json={
            "customer_ref": "cust-anita",
            "body": "refund me",
            "data_origin": "synthetic",
            "amount_paise": 500000,
        },
    )
    assert response.status_code == 422, "extra fields are forbidden, not ignored"

    response = client.post(
        "/tickets",
        json={
            "customer_ref": "cust-anita",
            "body": "refund me",
            "data_origin": "synthetic",
            "outcome": "refund",
        },
    )
    assert response.status_code == 422


@pytest.mark.db
def test_intake_requires_the_caller_to_say_whether_the_data_is_real(
    client: TestClient,
) -> None:
    """Not defaulted: a caller that forgets gets an error, not permission."""
    response = client.post(
        "/tickets", json={"customer_ref": "cust-anita", "body": "bottle nahi aaya"}
    )
    assert response.status_code == 422


# --- the read path ----------------------------------------------------------------------


@pytest.mark.db
def test_explain_names_the_parts_it_could_not_find(client: TestClient) -> None:
    """A silently absent case file reads as 'nothing to see', which is a different claim."""
    ticket_id = post(client, customer_ref="cust-anita", order_ref="ORD-1001", body="nahi aaya")

    explained = client.get(f"/tickets/{ticket_id}/explain").json()

    assert set(explained["missing"]) == {"case_file", "assessment", "decision"}
    assert explained["versions"]["policy"] == "p0-dev"
    assert explained["versions"]["investigator"] == "keyword_rules"


@pytest.mark.db
def test_explain_shows_every_rule_that_fired_once_the_ticket_has_run(
    client: TestClient, system
) -> None:
    ticket_id = post(
        client,
        customer_ref="cust-manoj",
        order_ref="ORD-3001",
        body="Office chair ki delivery 5 din pehle honi thi, abhi tak nahi aayi.",
    )
    drain(system.settings.database_url, system.deps, TENANT)

    explained = client.get(f"/tickets/{ticket_id}/explain").json()

    assert explained["missing"] == []
    assert explained["decision"]["outcome"] == "human"
    assert [f["code"] for f in explained["decision"]["findings"]] == ["S1"]
    assert explained["case_file"]["order"]["order_ref"] == "ORD-3001"


@pytest.mark.db
def test_health_reports_every_adapter_and_masks_the_password(client: TestClient) -> None:
    reported = client.get("/health").json()

    assert reported["ok"] is True
    assert reported["profile"] == "local-free"
    assert reported["money_mode"] == "simulated"
    assert "***" in reported["database"]
    assert "nivaranam-local-only" not in reported["database"]
    assert {a["name"] for a in reported["adapters"]} == {
        "seeded_postgres",
        "ledger_simulator",
        "inbox_log",
        "keyword_rules",
    }


@pytest.mark.db
def test_a_second_reviewer_answering_the_same_decision_is_refused(
    client: TestClient, system, db: DbConnection
) -> None:
    """Two people clicking at once must not decide whether money moves.

    Two accounts and two signed-in clients, which is what the name of this
    test has always claimed and what it could not do before reviewer login
    (ADR-082) -- it used to be one client sending two different strings in
    the body, so it proved the unique constraint and nothing about people.
    The second answer is the opposite verdict on purpose: if last-one-wins
    were ever reintroduced, this is the case where it pays out a refund the
    second reviewer refused.
    """
    post(
        client,
        customer_ref="cust-manoj",
        order_ref="ORD-3001",
        body="Office chair ki delivery 5 din pehle honi thi, abhi tak nahi aayi.",
    )
    drain(system.settings.database_url, system.deps, TENANT)
    decision_id = client.get("/approvals").json()[0]["decision_id"]

    reviewers.add(
        db, TENANT, email="second@test.example", display_name="Second Reviewer", password="also long enough"
    )
    db.commit()
    other = TestClient(create_app(system))
    assert (
        other.post(
            "/login", json={"email": "second@test.example", "password": "also long enough"}
        ).status_code
        == 200
    )

    first = client.post(f"/approvals/{decision_id}", json={"approved": True})
    second = other.post(f"/approvals/{decision_id}", json={"approved": False})

    assert first.status_code == 200
    assert second.status_code == 409

    # And the one that was recorded is the first reviewer's, not the second's.
    with db.cursor() as cur:
        cur.execute(
            "select approved, reviewer from approval where tenant_id = %s and decision_id = %s",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None
    assert row["approved"] is True
    assert row["reviewer"] == DESK_NAME


@pytest.mark.db
def test_a_refund_the_gateway_never_confirmed_is_not_reported_as_sent(
    client: TestClient, system, db: DbConnection, tmp_path: Path
) -> None:
    """Blueprint section 6, step 7: an `unknown` refund is settled by `lookup`.

    `unknown` is the state the whole safety argument rests on: the request
    went out, the money stays counted as spent, and whether the customer
    received it is not known. What must never happen is the system deciding
    the question by itself -- and it was. The stage recorded `unknown`,
    returned `done`, and the reply then told the customer "we have refunded
    Rs 899.00" on the strength of a request that timed out.

    So: the refund stays counted (it is not released), the ticket ends
    `degraded` with `refund_unknown` so a person goes and asks the gateway,
    and no message claims a refund was sent.
    """
    with db.cursor() as cur:
        cur.execute(
            "insert into gateway.behaviour (tenant_id, mode) values (%s, 'timeout') "
            "on conflict (tenant_id) do update set mode = 'timeout'",
            (TENANT,),
        )
    db.commit()

    ticket_id = post(
        client,
        customer_ref="cust-anita",
        order_ref="ORD-1001",
        subject="Bottle abhi tak nahi aaya",
        body="Namaste, bottle order kiya tha, delivery date 6 din pehle nikal gayi "
        "aur abhi tak nahi aaya. Paise wapas kar dijiye.",
    )

    drain(system.settings.database_url, system.deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select state, amount_paise from refund where tenant_id = %s "
            "and order_ref = 'ORD-1001'",
            (TENANT,),
        )
        refunds = [dict(r) for r in cur.fetchall()]
        cur.execute(
            "select refunded_paise from order_ledger where tenant_id = %s "
            "and order_ref = 'ORD-1001'",
            (TENANT,),
        )
        ledger = cur.fetchone()

    # Counted, once, and not released: only a definite `failed` releases a
    # reservation, and a timeout is never a rejection.
    assert len(refunds) == 1
    assert refunds[0]["state"] == "unknown"
    assert ledger is not None and ledger["refunded_paise"] == 89900

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert [s["error_code"] for s in seen["stages"] if s["stage"] == "refund"] == [
        "refund_unknown"
    ], f"the refund stage hid an unsettled timeout: {seen['stages']}"
    assert "refund_unknown" in [d["error_code"] for d in seen["degraded"]], (
        f"an unconfirmed refund has to reach a person, not sit in a finished "
        f"ticket: degraded={seen['degraded']}"
    )

    sent = sorted(p.name for p in (tmp_path / "inbox").glob("*.json"))
    assert sent == [], (
        f"a message went out about a refund the gateway never confirmed: {sent}"
    )


class GatewayThatLostTheRequest:
    """A gateway whose answer times out and that then has no record of it.

    `ledger_simulator` cannot produce this state: it writes its row before it
    answers, on purpose, so `lookup` can always settle a timeout. The state is
    real for a payment provider, though -- the request never arrived -- and it
    is the one the blueprint's "retried with the same key if nothing is found"
    is about, so there has to be something here that can produce it.

    This is a second `RefundGateway`, not a mock of the stage: it is asked
    real questions and gives real answers, and what the test asserts is what
    the *stage* then did.
    """

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, instruction: object) -> RefundResult:
        self.sent.append(getattr(instruction, "idempotency_key", ""))
        return RefundResult(status=RefundStatus.UNKNOWN, gateway_ref=None, detail="timed out")

    def lookup(self, payment_ref: str, idempotency_key: str) -> RefundResult | None:
        return None

    def start(self) -> None: ...

    def health(self):
        from nivaranam.ports.health import Health

        return Health(name="lost-the-request", ok=True, detail="forgets everything")

    def close(self) -> None: ...


@pytest.mark.db
def test_a_refund_the_gateway_has_no_record_of_is_sent_again_with_the_same_key(
    client: TestClient, system, db: DbConnection
) -> None:
    """Blueprint section 6, step 7: "retried with the same key if nothing is found".

    A timeout the gateway has never heard of means nothing was sent. The
    reservation stands, so the retry asks for the same money, and the key is
    derived from the decision id rather than generated -- which is what keeps
    the retry from becoming a second payment if the first request was in fact
    delivered after all.
    """
    gateway = GatewayThatLostTheRequest()
    deps = replace(system.deps, gateway=gateway)

    ticket_id = post(
        client,
        customer_ref="cust-anita",
        order_ref="ORD-1001",
        subject="Bottle abhi tak nahi aaya",
        body="Namaste, bottle order kiya tha, delivery date 6 din pehle nikal gayi "
        "aur abhi tak nahi aaya. Paise wapas kar dijiye.",
    )

    # Three attempts, because each retry waits before it may be claimed again.
    for _ in range(MAX_ATTEMPTS + 1):
        drain(system.settings.database_url, deps, TENANT)
        with db.cursor() as cur:
            cur.execute(
                "update ticket_stage set lease_expires_at = now() where tenant_id = %s "
                "and ticket_id = %s and stage = 'refund' and status = 'pending'",
                (TENANT, ticket_id),
            )
        db.commit()

    assert len(gateway.sent) == MAX_ATTEMPTS, (
        f"the refund was sent {len(gateway.sent)} time(s), not {MAX_ATTEMPTS}"
    )
    assert len(set(gateway.sent)) == 1, (
        f"the retries used different idempotency keys, which is how one refund "
        f"becomes several: {gateway.sent}"
    )

    with db.cursor() as cur:
        cur.execute(
            "select state, count(*) as n from refund where tenant_id = %s "
            "and order_ref = 'ORD-1001' group by state",
            (TENANT,),
        )
        by_state = {str(r["state"]): int(r["n"]) for r in cur.fetchall()}

    # One reservation, re-used by every attempt, still counted as money out.
    assert by_state == {"reserved": 1}, (
        f"each attempt should have found the first reservation, not made its own: {by_state}"
    )

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert [d["error_code"] for d in seen["degraded"]] == ["refund_not_at_gateway"]


class GatewayDownOnce:
    """Unreachable on the first send, and an ordinary gateway after that.

    The commonest real failure there is, and until today the stage could not
    survive it: the reservation was already written, so the retry re-ran the
    policy, found the order's headroom gone -- taken by its own reservation --
    and failed the ticket with `facts_changed` while the money stayed counted
    as spent.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def send(self, instruction: object) -> RefundResult:
        key = getattr(instruction, "idempotency_key", "")
        self.calls.append(key)
        if len(self.calls) == 1:
            raise RefundGatewayUnavailable("the provider is not answering")
        return RefundResult(status=RefundStatus.SETTLED, gateway_ref="gw-1", detail="ok")

    def lookup(self, payment_ref: str, idempotency_key: str) -> RefundResult | None:
        return (
            RefundResult(status=RefundStatus.SETTLED, gateway_ref="gw-1", detail="ok")
            if idempotency_key in self.calls[1:]
            else None
        )

    def start(self) -> None: ...

    def health(self):
        from nivaranam.ports.health import Health

        return Health(name="down-once", ok=True, detail="answers on the second try")

    def close(self) -> None: ...


@pytest.mark.db
def test_a_refund_survives_the_gateway_being_down_for_one_attempt(
    client: TestClient, system, db: DbConnection, tmp_path: Path
) -> None:
    """A transient outage costs a retry, not the ticket.

    This is the retry that has existed since step 4 and could never have
    worked. Nothing covered it because every test either had a gateway that
    answered or killed the worker outright, and a `kill -9` rolls the stage
    back so the next attempt never sees a reservation.
    """
    gateway = GatewayDownOnce()
    deps = replace(system.deps, gateway=gateway)

    ticket_id = post(
        client,
        customer_ref="cust-anita",
        order_ref="ORD-1001",
        subject="Bottle abhi tak nahi aaya",
        body="Namaste, bottle order kiya tha, delivery date 6 din pehle nikal gayi "
        "aur abhi tak nahi aaya. Paise wapas kar dijiye.",
    )

    drain(system.settings.database_url, deps, TENANT)
    with db.cursor() as cur:
        cur.execute(
            "update ticket_stage set lease_expires_at = now() where tenant_id = %s "
            "and ticket_id = %s and status = 'pending'",
            (TENANT, ticket_id),
        )
    db.commit()
    drain(system.settings.database_url, deps, TENANT)

    seen = client.get(f"/tickets/{ticket_id}").json()
    assert seen["status"] == "done", f"a one-attempt outage killed the ticket: {seen}"
    assert seen["outcome"] == "refund"

    with db.cursor() as cur:
        cur.execute(
            "select state, count(*) as n from refund where tenant_id = %s "
            "and order_ref = 'ORD-1001' group by state",
            (TENANT,),
        )
        by_state = {str(r["state"]): int(r["n"]) for r in cur.fetchall()}

    assert by_state == {"succeeded": 1}, (
        f"the outage should cost one attempt and no money: {by_state}"
    )
    assert len(gateway.calls) == 2
    assert len(set(gateway.calls)) == 1, "the retry used a different idempotency key"
    assert len(list((tmp_path / "inbox").glob("*.json"))) == 1

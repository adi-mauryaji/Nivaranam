"""The blueprint's section 9 restriction: a real complaint reaches no model.

Phase 0 runs on a free tier, so a real customer's message may only be
investigated by an adapter that makes no provider call. Until this file the
rule lived in one `POST /tickets` check, which decides at intake and cannot
see the future: a ticket accepted while the investigator was `keyword_rules`
was assessed by whatever the profile named at the time the worker ran. The
guard in `assess` is what makes the rule hold for a ticket that is already in
the queue, however it got there -- the API, a later import path, or a hand
-written insert.
"""

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.ports.investigator import ClaimAssessment, ClaimType
from nivaranam.store import artifacts
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from nivaranam.web.api import create_app
from tests.conftest import sign_in_at_the_desk

TENANT = "t-dev"

#: ORD-1001, the case the end-to-end suite uses: promised six days ago, never
#: delivered, Rs 899. The text is a real-shaped complaint on purpose.
A_COMPLAINT = {
    "customer_ref": "cust-anita",
    "order_ref": "ORD-1001",
    "subject": "Bottle abhi tak nahi aaya",
    "body": "Namaste, bottle order kiya tha, delivery date 6 din pehle nikal gayi "
    "aur abhi tak nahi aaya. Paise wapas kar dijiye.",
}


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    """A composed system whose investigator makes no provider call."""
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
def client(system, db: DbConnection) -> TestClient:
    """Already signed in: the read path this suite checks is behind the door.

    Reviewer login (ADR-082) closed `GET /tickets/{id}`, which is how a person
    finds out that a ticket stopped. `test_login.py` owns the door itself.
    """
    built = TestClient(create_app(system))
    sign_in_at_the_desk(built, db, TENANT)
    return built


class InvestigatorThatMustNotBeCalled:
    """Stands in for an adapter that would send the text to a provider.

    Being called at all is the failure, so it raises rather than answering.
    The stage catches everything an investigator throws, which is why the
    assertions below are on the recorded `error_code`: with the guard the
    stage never calls this, and without it the code says a model was asked.
    """

    model_id = "must-not-be-called"

    def assess(self, _case_file, _ticket_text) -> ClaimAssessment:  # noqa: ANN001
        raise AssertionError(
            "the investigator was handed a real customer's text, which is the "
            "one thing section 9 forbids on a free tier"
        )


def post_real(client: TestClient) -> int:
    response = client.post("/tickets", json={"data_origin": "real", "source": "email", **A_COMPLAINT})
    assert response.status_code == 201, response.text
    return int(response.json()["ticket_id"])


def stage_row(db: DbConnection, ticket_id: int, stage: str = "assess") -> dict:
    with db.cursor() as cur:
        cur.execute(
            "select status, error_code, error_text, attempt from ticket_stage "
            "where tenant_id = %s and ticket_id = %s and stage = %s "
            "order by attempt desc limit 1",
            (TENANT, ticket_id, stage),
        )
        row = cur.fetchone()
    assert row is not None, f"no {stage} stage row for ticket {ticket_id}"
    return dict(row)


# --- intake -------------------------------------------------------------------


@pytest.mark.db
def test_intake_accepts_a_real_ticket_when_the_investigator_makes_no_call(
    client: TestClient, db: DbConnection
) -> None:
    """A real complaint is accepted, not refused: losing it would protect a quota
    at a customer's expense. `keyword_rules` sends nothing anywhere."""
    ticket_id = post_real(client)

    with db.cursor() as cur:
        cur.execute(
            "select data_origin from ticket where tenant_id = %s and id = %s",
            (TENANT, ticket_id),
        )
        row = cur.fetchone()
    assert row is not None and row["data_origin"] == "real"


@pytest.mark.db
def test_intake_refuses_a_real_ticket_when_the_investigator_calls_a_model(system) -> None:
    """The rule the API has always had, which until now had no test."""
    client = TestClient(create_app(replace(system, deps=replace(system.deps, may_assess_real_text=False))))

    response = client.post(
        "/tickets", json={"data_origin": "real", "source": "email", **A_COMPLAINT}
    )

    assert response.status_code == 409, response.text
    assert "keyword_rules" in response.text


@pytest.mark.db
def test_intake_still_accepts_synthetic_tickets_on_a_model_profile(system) -> None:
    """The restriction is about real text, not about the queue."""
    client = TestClient(create_app(replace(system, deps=replace(system.deps, may_assess_real_text=False))))

    response = client.post(
        "/tickets", json={"data_origin": "synthetic", "source": "test", **A_COMPLAINT}
    )

    assert response.status_code == 201, response.text


# --- the stage, which is the gap this file closes -------------------------------


@pytest.mark.db
def test_assess_refuses_a_real_ticket_when_the_profile_may_not_send_it(
    client: TestClient, system, db: DbConnection
) -> None:
    """The ticket was accepted under `keyword_rules` and the profile then changed.

    This is the sequence the intake check cannot cover, and the one a free
    tier makes likely: the operator restarts the worker with the model
    investigator because synthetic tickets need it, and yesterday's real
    complaint is still waiting in the queue.
    """
    ticket_id = post_real(client)

    deps = replace(
        system.deps,
        investigator=InvestigatorThatMustNotBeCalled(),
        may_assess_real_text=False,
    )
    drain(system.settings.database_url, deps, TENANT)

    row = stage_row(db, ticket_id)
    assert row["status"] == "failed", row
    assert row["error_code"] == "real_text_not_allowed", (
        f"the stage recorded {row['error_code']!r}: a code of 'model_output_invalid' "
        f"means the guard is gone and the investigator was called"
    )
    assert artifacts.load_assessment(db, TENANT, ticket_id) is None, (
        "an assessment was stored for a ticket that may not be assessed"
    )

    with db.cursor() as cur:
        cur.execute(
            "select status from ticket where tenant_id = %s and id = %s", (TENANT, ticket_id)
        )
        ticket = cur.fetchone()
    assert ticket is not None and ticket["status"] == "failed", ticket

    # And the read path shows it, which is how a person finds out: a refusal
    # nobody can see is a ticket that has quietly stopped.
    seen = client.get(f"/tickets/{ticket_id}").json()
    assert [row["stage"] for row in seen["degraded"]] == ["assess"], seen["degraded"]
    assert seen["degraded"][0]["error_code"] == "real_text_not_allowed"


@pytest.mark.db
def test_assess_does_not_retry_a_ticket_it_may_not_send(
    client: TestClient, system, db: DbConnection
) -> None:
    """A refusal is not a transient fault: retrying it three times would send
    nothing three times and then say the same thing."""
    ticket_id = post_real(client)
    deps = replace(
        system.deps,
        investigator=InvestigatorThatMustNotBeCalled(),
        may_assess_real_text=False,
    )

    for _ in range(3):
        drain(system.settings.database_url, deps, TENANT)

    assert stage_row(db, ticket_id)["attempt"] == 1


@pytest.mark.db
def test_assess_runs_a_real_ticket_when_the_investigator_makes_no_call(
    client: TestClient, system, db: DbConnection
) -> None:
    """The control: the same ticket, the profile the blueprint names for it."""
    ticket_id = post_real(client)

    drain(system.settings.database_url, system.deps, TENANT)

    assert stage_row(db, ticket_id)["status"] == "done"
    stored = artifacts.load_assessment(db, TENANT, ticket_id)
    assert stored is not None and stored.claim_type == ClaimType.NOT_DELIVERED.value

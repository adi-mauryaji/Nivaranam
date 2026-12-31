"""Phase 4's read-only door: what it answers, and what it refuses to be.

Two kinds of test. The first kind is about the surface -- three tools, all
reads -- because the blueprint's ADR-6 made read-only the whole justification
for having MCP at all, and a rule that is only written down is a rule that
gets widened by the next person in a hurry. The second kind drives a real
ticket to the desk and asks the door about it, so the answers are the store's
and not a fixture's.

The client here is the SDK's in-memory one: a real client session against a
real server object, without a subprocess.
"""

from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from nivaranam.bootstrap import build
from nivaranam.mcp_door import READ_ONLY_TOOLS, build_server
from nivaranam.pipeline.worker import drain
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from tests.conftest import sign_in_at_the_desk
from nivaranam.web.api import create_app

TENANT = "t-dev"

#: Verbs a read-only door has no business carrying. Checked against the tool
#: names as a second belt: the first is `READ_ONLY_TOOLS`, which someone
#: adding a tool would have to edit, and this one they would also have to
#: argue with.
WRITE_WORDS = ("approve", "refuse", "refund", "pay", "create", "update", "delete", "write")


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    seed_store(db)
    db.commit()
    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
            # No model: this suite is about the door, so a failure here is
            # never a provider's.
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
def door(system):
    return build_server(system)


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


def tools(door: Any) -> dict[str, Any]:
    async def ask() -> dict[str, Any]:
        async with Client(door) as session:
            listed = await session.list_tools()
            return {tool.name: tool for tool in listed.tools}

    return anyio.run(ask)


def call(door: Any, name: str, arguments: dict[str, Any] | None = None) -> Any:
    async def ask() -> Any:
        async with Client(door) as session:
            return await session.call_tool(name, arguments or {})

    return anyio.run(ask)


def a_ticket_waiting_for_a_person(client: TestClient, system) -> int:
    """DEV-13's shape: not delivered, courier says delivered -- S3, so a person."""
    response = client.post(
        "/tickets",
        json={
            "data_origin": "synthetic",
            "source": "test",
            "customer_ref": "cust-nisha",
            "order_ref": "ORD-3002",
            "subject": "parcel never came",
            "body": "The courier app says delivered but nothing arrived. Please refund.",
        },
    )
    assert response.status_code == 201, response.text
    ticket_id = int(response.json()["ticket_id"])
    drain(system.settings.database_url, system.deps, TENANT)
    return ticket_id


# --- the surface ADR-6 bought -------------------------------------------------


@pytest.mark.db
def test_the_whole_surface_is_three_reads(door) -> None:
    """Nothing but `get_case`, `explain_decision` and `list_approvals`.

    If this fails because a tool was added, the question to answer first is
    the blueprint's: MCP was accepted *because* it stays out of the refund
    path. A tool that writes makes this door a second way to spend money,
    with no reviewer, no desk and no approval row.
    """
    assert sorted(tools(door)) == sorted(READ_ONLY_TOOLS)


@pytest.mark.db
def test_every_tool_says_it_is_read_only(door) -> None:
    """The hint is how a client knows it may call without asking a person."""
    for name, tool in tools(door).items():
        assert tool.annotations is not None, name
        assert tool.annotations.read_only_hint is True, name


@pytest.mark.db
def test_no_tool_is_named_after_spending_money(door) -> None:
    for name in tools(door):
        assert not any(word in name for word in WRITE_WORDS), name


@pytest.mark.db
def test_asking_it_to_approve_is_an_error_not_an_approval(door, client, system) -> None:
    """The client-side half of the same rule, in the words an attacker would use."""
    a_ticket_waiting_for_a_person(client, system)
    result = call(door, "approve_refund", {"decision_id": 1, "reviewer": "whoever"})
    assert result.is_error


# --- the answers --------------------------------------------------------------


@pytest.mark.db
def test_a_case_comes_back_with_its_stages_and_its_decision(door, client, system) -> None:
    ticket_id = a_ticket_waiting_for_a_person(client, system)

    case = call(door, "get_case", {"ticket_id": ticket_id}).structured_content
    assert case is not None
    assert case["ticket_id"] == ticket_id
    assert case["order_ref"] == "ORD-3002"
    assert case["outcome"] == "human"
    assert [s["stage"] for s in case["stages"]][:3] == ["gather", "assess", "decide"]
    # Nothing failed, so nothing is degraded -- and the field exists either
    # way, which is the point of naming it.
    assert case["degraded"] == []


@pytest.mark.db
def test_an_unknown_ticket_is_an_error_not_an_empty_case(door) -> None:
    """A door that answers `null` for a ticket that does not exist invites a
    client to report "no decision" about a case it never found."""
    result = call(door, "get_case", {"ticket_id": 9_999_999})
    assert result.is_error


@pytest.mark.db
def test_the_explanation_carries_the_rules_that_decided_it(door, client, system) -> None:
    ticket_id = a_ticket_waiting_for_a_person(client, system)

    explained = call(door, "explain_decision", {"ticket_id": ticket_id}).structured_content
    assert explained is not None
    assert explained["missing"] == []
    assert explained["decision"]["outcome"] == "human"
    assert explained["case_file"]["order"]["order_ref"] == "ORD-3002"
    assert explained["versions"]["policy"] == "p0-dev"
    assert explained["versions"]["investigator"] == "keyword_rules"


@pytest.mark.db
def test_a_ticket_nothing_has_run_on_names_what_is_missing(door, client) -> None:
    """Not drained on purpose: the artefacts are absent, and absence is said.

    The HTTP API answers this the same way, and for the reason its docstring
    gives -- a silently missing case file reads as "there was nothing to see"
    rather than "we did not keep it".
    """
    response = client.post(
        "/tickets",
        json={
            "data_origin": "synthetic",
            "source": "test",
            "customer_ref": "cust-nisha",
            "order_ref": "ORD-3002",
            "subject": "waiting",
            "body": "Nothing has run on this one yet.",
        },
    )
    ticket_id = int(response.json()["ticket_id"])

    explained = call(door, "explain_decision", {"ticket_id": ticket_id}).structured_content
    assert explained is not None
    assert explained["missing"] == ["case_file", "assessment", "decision"]
    assert explained["decision"] is None


@pytest.mark.db
def test_the_queue_is_exactly_what_the_desk_is_holding(door, client, system) -> None:
    """One definition of waiting, read through two doors.

    `store/approvals.py` exists because this question had already been
    answered two different ways; this is the test that keeps the answers one.
    """
    ticket_id = a_ticket_waiting_for_a_person(client, system)

    queue = call(door, "list_approvals").structured_content
    assert queue is not None
    assert queue["waiting"] == 1
    case = queue["cases"][0]
    assert case["ticket_id"] == ticket_id
    assert case["waiting_because"], "a case waits for a stated reason"

    over_http = client.get("/approvals").json()
    assert [c["ticket_id"] for c in queue["cases"]] == [c["ticket_id"] for c in over_http]
    assert case["decision_id"] == over_http[0]["decision_id"]


@pytest.mark.db
def test_an_answered_case_leaves_the_queue(door, client, system) -> None:
    """Reading the door cannot change the queue; answering on the desk does.

    Through `POST /approvals/{id}`, because since ADR-080 that is the only way
    an answer reaches a row -- the desk is a client of it like anything else,
    and this door has no write tool at all.
    """
    a_ticket_waiting_for_a_person(client, system)
    decision_id = call(door, "list_approvals").structured_content["cases"][0]["decision_id"]

    answered = client.post(
        f"/approvals/{decision_id}",
        json={"approved": False, "note": ""},
    )
    assert answered.status_code == 200, answered.text

    assert call(door, "list_approvals").structured_content["waiting"] == 0

"""Reviewer login: what the desk's door now refuses.

The approval row is the record of who released money the policy had refused
to release by itself. Until now the name on it came out of a text box nothing
checked, and the page said so. These tests are about what changed, and most
of them are about things that should now be refused rather than things that
should work -- which is the usual shape of a test suite for a door.

The one to read first is
`test_a_body_that_names_its_own_reviewer_is_refused`: the signature is taken
from the session and there is no longer a field for a caller to supply, so a
body that supplies one is a 422 rather than being quietly overridden. Quietly
overriding it would be safe for the money and would leave a caller believing
they signed as somebody.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.store import reviewers
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from nivaranam.web.api import SESSION_COOKIE, create_app
from tests.test_desk import _COMMENT

TENANT = "t-dev"

#: The desk's source. Read as text by the last two tests, never imported.
DESK_SOURCE = Path(__file__).resolve().parent.parent / "frontend" / "src"
EMAIL = "priya@lamploom.example"
PASSWORD = "correct horse battery staple"
NAME = "Priya Nair"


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


@pytest.fixture
def account(db: DbConnection, system) -> reviewers.Reviewer:
    created = reviewers.add(
        db, TENANT, email=EMAIL, display_name=NAME, password=PASSWORD
    )
    db.commit()
    return created


def sign_in(client: TestClient, password: str = PASSWORD) -> None:
    response = client.post("/login", json={"email": EMAIL, "password": password})
    assert response.status_code == 200, response.text


def a_ticket_waiting_for_a_person(client: TestClient, system) -> int:
    """One ticket parked at `approve`. Intake needs no session; that is tested."""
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


def only_waiting(client: TestClient) -> dict:
    waiting = client.get("/approvals")
    assert waiting.status_code == 200, waiting.text
    cases = waiting.json()
    assert len(cases) == 1, cases
    return cases[0]


# --- the door ----------------------------------------------------------


def test_the_queue_is_not_readable_without_a_session(client: TestClient, system, account) -> None:
    """The queue carries customers' messages and their order records."""
    a_ticket_waiting_for_a_person(client, system)
    refused = client.get("/approvals")
    assert refused.status_code == 401
    assert "sign in" in refused.json()["detail"].lower()


def test_an_answer_without_a_session_is_refused(client: TestClient, system, account) -> None:
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    decision_id = only_waiting(client)["decision_id"]
    client.cookies.clear()

    refused = client.post(f"/approvals/{decision_id}", json={"approved": True})
    assert refused.status_code == 401


def test_nothing_was_recorded_by_the_refused_answer(client: TestClient, system, account, db) -> None:
    """A 401 that still wrote the row would be a 401 in name only."""
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    decision_id = only_waiting(client)["decision_id"]
    client.cookies.clear()

    client.post(f"/approvals/{decision_id}", json={"approved": True})
    with db.cursor() as cur:
        cur.execute("select count(*) as n from approval where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and int(row["n"]) == 0


def test_importing_orders_needs_a_session(client: TestClient, account) -> None:
    """It writes the merchant's own records, so it is not a read either."""
    assert client.get("/imports").status_code == 401
    assert client.post("/imports", json={"csv": "order_ref\nORD-1\n"}).status_code == 401


def test_intake_stays_open(client: TestClient, system, account) -> None:
    """A webhook has no cookie, and a ticket nobody takes is a customer ignored.

    Intake cannot move money -- the worker does everything after it -- so the
    cost of leaving it open is database rows, which is what its own docstring
    has always said.
    """
    assert a_ticket_waiting_for_a_person(client, system) > 0


def test_health_stays_open(client: TestClient, account) -> None:
    """It is the liveness check, and it already masks the secrets it reports."""
    assert client.get("/health").status_code == 200


def test_the_desk_page_stays_open_because_it_is_the_login_screen(
    client: TestClient, account
) -> None:
    """The bundle has to load before anybody can sign in through it."""
    assert client.get("/desk").status_code in (200, 503)


# --- signing in ---------------------------------------------------------


def test_the_right_password_is_let_in(client: TestClient, account) -> None:
    response = client.post("/login", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 200
    assert response.json() == {"email": EMAIL, "display_name": NAME}


def test_a_wrong_password_is_not(client: TestClient, account) -> None:
    assert client.post("/login", json={"email": EMAIL, "password": "guess"}).status_code == 401


def test_a_refusal_does_not_say_which_half_was_wrong(client: TestClient, account) -> None:
    """Otherwise the login form is a list of who works here."""
    wrong_password = client.post("/login", json={"email": EMAIL, "password": "guess"})
    no_such_person = client.post(
        "/login", json={"email": "ghost@lamploom.example", "password": PASSWORD}
    )
    assert wrong_password.json()["detail"] == no_such_person.json()["detail"]


def test_the_cookie_cannot_be_read_by_script(client: TestClient, account) -> None:
    """HttpOnly and SameSite, checked on the header rather than assumed.

    The desk renders a customer's own words and a shop's own line
    descriptions, so the session cookie being unreachable from JavaScript is
    the thing that keeps an injected script from being a stolen session.
    """
    response = client.post("/login", json={"email": EMAIL, "password": PASSWORD})
    header = response.headers["set-cookie"].lower()
    assert SESSION_COOKIE in header
    assert "httponly" in header
    assert "samesite=lax" in header
    assert "path=/" in header


def test_the_token_is_not_in_the_body(client: TestClient, account) -> None:
    """The cookie is the only place it goes. A body copy ends up in a log."""
    response = client.post("/login", json={"email": EMAIL, "password": PASSWORD})
    assert "token" not in response.text
    assert "session" not in response.text.lower()


def test_signing_out_closes_the_queue_again(client: TestClient, system, account) -> None:
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    assert client.get("/approvals").status_code == 200

    assert client.post("/logout").status_code == 200
    assert client.get("/approvals").status_code == 401


def test_a_made_up_cookie_is_not_a_session(client: TestClient, system, account) -> None:
    a_ticket_waiting_for_a_person(client, system)
    client.cookies.set(SESSION_COOKIE, "a-token-nobody-issued")
    assert client.get("/approvals").status_code == 401


def test_who_is_signed_in_is_answerable(client: TestClient, account) -> None:
    """The desk asks this first, to decide whether to draw a login or a queue."""
    assert client.get("/me").status_code == 401
    sign_in(client)
    assert client.get("/me").json() == {"email": EMAIL, "display_name": NAME}


def test_a_disabled_account_is_out_of_the_desk_at_once(
    client: TestClient, system, account, db
) -> None:
    """Not "cannot sign in again": the person being removed is already at the desk."""
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    assert client.get("/approvals").status_code == 200

    reviewers.disable(db, TENANT, email=EMAIL)
    db.commit()
    assert client.get("/approvals").status_code == 401


# --- the signature ------------------------------------------------------


def test_a_body_that_names_its_own_reviewer_is_refused(
    client: TestClient, system, account
) -> None:
    """There is no field for it any more, and silence about that is worse.

    Ignoring the field would be safe for the money -- the session decides who
    signed -- but it leaves a caller believing they recorded an answer as
    somebody else. 422 says it out loud, which is the same treatment
    `amount_paise` already gets.
    """
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    decision_id = only_waiting(client)["decision_id"]

    refused = client.post(
        f"/approvals/{decision_id}", json={"approved": True, "reviewer": "somebody else"}
    )
    assert refused.status_code == 422


def test_the_name_on_the_approval_comes_from_the_session(
    client: TestClient, system, account, db
) -> None:
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    decision_id = only_waiting(client)["decision_id"]

    recorded = client.post(f"/approvals/{decision_id}", json={"approved": True})
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["reviewer"] == NAME

    with db.cursor() as cur:
        cur.execute(
            "select reviewer, reviewer_id from approval where tenant_id = %s and decision_id = %s",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None
    assert row["reviewer"] == NAME
    assert int(row["reviewer_id"]) == account.id


def test_the_approval_names_the_account_and_not_only_the_name(
    client: TestClient, system, account, db
) -> None:
    """`reviewer_id` is what makes the text column checkable after a rename."""
    a_ticket_waiting_for_a_person(client, system)
    sign_in(client)
    decision_id = only_waiting(client)["decision_id"]
    client.post(f"/approvals/{decision_id}", json={"approved": True})

    with db.cursor() as cur:
        cur.execute(
            "select r.email from approval a join reviewer r on r.id = a.reviewer_id "
            "where a.tenant_id = %s and a.decision_id = %s",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None and row["email"] == EMAIL


# --- a desk nobody has an account for ------------------------------------


def test_a_desk_with_no_accounts_says_which_command_makes_one(client: TestClient) -> None:
    """A fresh clone is closed, not open. Note: no `account` fixture here.

    The same idiom as `/desk` returning 503 with the three build commands
    rather than a 404 -- somebody who has just cloned this has done nothing
    wrong, and the reply should be a sentence they can act on.
    """
    refused = client.post("/login", json={"email": EMAIL, "password": PASSWORD})
    assert refused.status_code == 503
    assert "nivaranam reviewer add" in refused.json()["detail"]


def test_no_accounts_does_not_mean_everybody(client: TestClient, system) -> None:
    """The failure mode this guards: "nobody registered" read as "no door"."""
    a_ticket_waiting_for_a_person(client, system)
    assert client.get("/approvals").status_code == 401


# --- what the audit can see ----------------------------------------------


def events(db: DbConnection, kind: str) -> list[dict]:
    with db.cursor() as cur:
        cur.execute(
            "select payload from event where tenant_id = %s and kind = %s order by id",
            (TENANT, kind),
        )
        return [dict(row["payload"]) for row in cur.fetchall()]


def test_a_refused_sign_in_leaves_a_trace(client: TestClient, account, db) -> None:
    """There is no lockout, so the record is what is left to notice a guesser by.

    A lockout is a way to put a reviewer out of their own desk from outside.
    The throttle is scrypt -- about six guesses a second against a listener
    bound to 127.0.0.1 -- and this row is how somebody finds out afterwards
    that a guesser was at it.
    """
    client.post("/login", json={"email": EMAIL, "password": "guess"})
    client.post("/login", json={"email": EMAIL, "password": "guess again"})
    assert len(events(db, "reviewer_sign_in_refused")) == 2


def test_a_refused_sign_in_does_not_write_down_the_password(
    client: TestClient, account, db
) -> None:
    """The guess is often a real password of the person's, somewhere else."""
    client.post("/login", json={"email": EMAIL, "password": "hunter2-is-elsewhere"})
    recorded = events(db, "reviewer_sign_in_refused")
    assert recorded
    assert "hunter2-is-elsewhere" not in str(recorded)


def test_a_sign_in_that_worked_is_recorded_too(client: TestClient, account, db) -> None:
    """Otherwise the log only ever shows failures and reads as all-clear."""
    sign_in(client)
    recorded = events(db, "reviewer_signed_in")
    assert len(recorded) == 1
    assert recorded[0]["email"] == EMAIL


# --- what the client's source says ---------------------------------------
#
# Two guards, read as text. They are regression guards on code that is already
# right rather than tests that were watched failing: what they pin is a thing
# that would be easy to add back by habit, and invisible in review.


def code_of(source: Path) -> str:
    """Every .ts and .tsx file of the desk, comments stripped.

    Comments go first so that prose *about* `sessionStorage` -- this module's
    own history is full of it -- does not read as a use of it. `_COMMENT` is
    imported rather than written again here: the first copy of it in this
    repository had a bug that made every grep over its output blind, and two
    copies is how one of them keeps it.
    """
    return "\n".join(
        _COMMENT.sub("", path.read_text(encoding="utf-8"))
        for path in sorted(DESK_SOURCE.rglob("*.ts*"))
    )


def test_the_desk_keeps_no_credential_of_its_own(tmp_path: Path) -> None:
    """Nothing is written to the browser's storage, by the desk, at all.

    The session is an HttpOnly cookie precisely so that script cannot reach
    it, and a page that then copies a name, an address or a token into
    `localStorage` has reopened what the cookie flag closed. The old name box
    did keep a `sessionStorage` key -- harmlessly, since the name was never a
    credential -- and this is what makes sure the habit did not survive the
    thing that justified it.
    """
    code = code_of(DESK_SOURCE)
    # A grep over nothing passes. That is not hypothetical here: the test
    # below this one shipped briefly with a slice that came out empty and
    # asserted happily against it, so every grep in this file now proves it
    # is reading something first.
    assert "export function Login" in code
    assert "api.approvals" in code

    for api_name in ("localStorage", "sessionStorage", "document.cookie", "indexedDB"):
        assert api_name not in code, f"the desk writes to {api_name}"


def test_the_desk_cannot_name_its_own_reviewer(tmp_path: Path) -> None:
    """The one request that records an answer carries no name to be overridden.

    The *reply* names a reviewer and should: the server says who it wrote, and
    the notice on screen repeats that rather than echoing what the page
    believed. So this looks at the request body alone.
    """
    client = (DESK_SOURCE / "api.ts").read_text(encoding="utf-8")
    # Sliced on the whole line, not on `"me:"`: that substring is inside
    # `display_name: string` further up the file, which made the first version
    # of this test slice backwards and pass on an empty string.
    start = client.index("  answer: (")
    sent = [
        line
        for line in client[start : client.index("\n  me: (", start)].splitlines()
        if "body:" in line
    ]
    assert sent == ["        body: JSON.stringify({ approved, note }),"], sent

"""The approval desk: build step 8's done-condition, in a browser.

The desk is a compiled client now (ADR-080), so these tests split in two.

Most of them are about the API, because the desk has no private door into the
queue: everything on the screen arrives through `GET /approvals` and the only
thing a reviewer can send is `POST /approvals/{id}`. A test of those two
routes is therefore a test of the desk's powers as well as its own, which is
the property the two HTML form routes used to threaten.

A handful read `frontend/src` as text. They are checking properties of the
source that a rendered page would show but that nothing in Python can see --
the order of the sections, and the absence of any way to set HTML directly.
That limitation is real and is stated on each one: these do not prove what a
browser draws. `reports/desk.md` carries the screenshots for that.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.store import artifacts
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from tests.conftest import DESK_NAME, sign_in_at_the_desk
from nivaranam.web.api import create_app

TENANT = "t-dev"

#: The desk's source. Read as text by a few tests below, never imported.
DESK_SOURCE = Path(__file__).resolve().parent.parent / "frontend" / "src"

#: A line description carrying markup, which the shop wrote. ADR-036 calls a
#: description untrusted text for exactly this reason, and the desk is where
#: it finally reaches a person.
NASTY = '<img src=x onerror="alert(1)">Dinner set'


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    seed_store(db)
    db.commit()
    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
            # No model: this suite measures the desk, so a failure here is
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
def client(system, db: DbConnection) -> TestClient:
    """Already signed in: these suites are about the desk, not its door.

    Reviewer login (ADR-082) closed every route below except intake and
    health. The door itself is tested in `test_login.py`, which builds its
    clients without this fixture so it can arrive at them unauthenticated.
    """
    built = TestClient(create_app(system))
    sign_in_at_the_desk(built, db, TENANT)
    return built


def a_ticket_waiting_for_a_person(client: TestClient, system, **fields: object) -> int:
    """One ticket driven to the `approve` stage, where it parks.

    DEV-13's shape: not delivered, but the courier says delivered, which is S3
    and goes to a person rather than being refunded or denied.
    """
    payload: dict[str, object] = {
        "data_origin": "synthetic",
        "source": "test",
        "customer_ref": "cust-nisha",
        "order_ref": "ORD-3002",
        "subject": "parcel never came",
        "body": "The courier app says delivered but nothing arrived. Please refund.",
    }
    payload.update(fields)
    response = client.post("/tickets", json=payload)
    assert response.status_code == 201, response.text
    ticket_id = int(response.json()["ticket_id"])
    drain(system.settings.database_url, system.deps, TENANT)
    return ticket_id


def waiting_decision(client: TestClient) -> int:
    queue = client.get("/approvals").json()
    assert queue, "nothing is waiting"
    return int(queue[0]["decision_id"])


def desk_sources() -> list[Path]:
    files = sorted(p for p in DESK_SOURCE.rglob("*.ts*") if not p.name.endswith(".test.ts"))
    assert files, f"no desk source under {DESK_SOURCE}"
    return files


#: `/* ... */` and `{/* ... */}` blocks, and whole-line `//` comments.
#:
#: `[^\n]*` and not `.*` in the second alternative, which is the whole reason
#: this comment is here. `re.DOTALL` is needed by the first alternative so a
#: block comment can span lines -- and it applies to the second one as well,
#: where `.*` then runs greedily to the LAST line end in the file. Every grep
#: over this output was therefore blind to everything after a file's first
#: line comment, which is most of every file. Found by appending
#: `window.localStorage` to `route.ts` and watching the guard pass.
_COMMENT = re.compile(r"/\*.*?\*/|^[ \t]*//[^\n]*$", re.DOTALL | re.MULTILINE)


def code_of(source: Path) -> str:
    """A source file with its comments taken out.

    The grep tests below look for things the desk must not do, and this file's
    own prose explains what those things are -- including by naming them. A
    comment that says "`dangerouslySetInnerHTML` appears nowhere here" would
    otherwise be the reason the test fails.
    """
    return _COMMENT.sub("", source.read_text())


def fields_named(code: str, name: str) -> list[str]:
    """Every `name="x"` or `id="x"` in `code`, as whole attributes.

    Written as a regex rather than a substring search because `className=` and
    `htmlFor=` both end in letters that make `name="amount"` a substring of
    `className="amount"` -- which is a CSS class on a table column, not a form
    field a reviewer can type a figure into.
    """
    return re.findall(rf'(?<![A-Za-z-])(?:name|id)\s*=\s*"{re.escape(name)}"', code)


# --- the escaping the blueprint made a UI library conditional on --------------


def test_the_desk_never_sets_html_itself() -> None:
    """Section 12 accepted a template library *once autoescape was on*.

    jinja2 is gone and React replaces the guarantee: every string in JSX is
    escaped by construction, and the one way out of that is
    `dangerouslySetInnerHTML`. So the condition becomes "the desk never asks
    for it", and this is the grep that holds it -- including for components
    nobody has written yet, which is why it reads the whole directory rather
    than one file.

    `innerHTML` and `insertAdjacentHTML` are refused for the same reason: they
    are the DOM's version of the same hole.
    """
    for source in desk_sources():
        code = code_of(source)
        for hole in ("dangerouslySetInnerHTML", "innerHTML", "insertAdjacentHTML", "eval("):
            assert hole not in code, f"{source.name} reaches for {hole}"


@pytest.mark.db
def test_a_line_description_with_markup_in_it_reaches_the_client_intact(
    client: TestClient, system, db: DbConnection
) -> None:
    """The shop writes the descriptions, and ADR-036 does not trust them.

    The route's job is to deliver the bytes it was given: JSON is not HTML, so
    escaping here would be the server mangling data rather than protecting
    anybody. The escaping happens in the one place the string becomes markup,
    which is the test above.
    """
    with db.cursor() as cur:
        cur.execute(
            "update shop.order_lines set description = %s "
            "where tenant_id = %s and order_ref = 'ORD-3002'",
            (NASTY, TENANT),
        )
    db.commit()

    a_ticket_waiting_for_a_person(client, system)
    case = client.get("/approvals").json()[0]

    assert any(line["description"] == NASTY for line in case["lines"]), (
        "the description was altered on the way out, so what a reviewer reads "
        "is not what the shop wrote"
    )


@pytest.mark.db
def test_the_customers_own_words_arrive_as_written(client: TestClient, system) -> None:
    said = "refund please </pre><script>alert(1)</script>"
    a_ticket_waiting_for_a_person(client, system, body=said)

    assert client.get("/approvals").json()[0]["body"] == said


# --- the order of the page is the security property ---------------------------


def test_the_records_are_rendered_before_the_models_summary() -> None:
    """Blueprint 11.2: the reviewer is the remaining injection target.

    The model's summary can be steered by the ticket to argue for a refund.
    The order facts came from a database. So the facts come first on the page
    and the summary after them -- not as a preference, as the mitigation.

    **This reads the source, not a rendered page.** It fixes the order the
    sections are written in, which is the thing a careless edit changes; it
    cannot see CSS, so a stylesheet that moved a section would pass. Checking
    that needs a browser and a build, which this suite deliberately has
    neither of -- `reports/desk.md` carries the screenshots instead.
    """
    sheet = (DESK_SOURCE / "views" / "CaseSheet.tsx").read_text()
    body = sheet[sheet.index("export function CaseSheet(") :]

    record = body.index("<TheRecord")
    stopped = body.index("<WhyItStopped")
    customer = body.index("What the customer wrote")
    summary = body.index("Nobody checked this")

    assert record < stopped < customer < summary, (
        "the sections are not in the order 11.2 requires: the records, why it "
        "stopped, the customer's own words, then the model's summary last"
    )


def test_the_summary_is_labelled_where_it_is_shown() -> None:
    """An unlabelled summary reads as a finding. It is a claim about a claim."""
    sheet = (DESK_SOURCE / "views" / "CaseSheet.tsx").read_text()

    label = sheet.index("Nobody checked this")
    shown = sheet.index("{waiting.summary}")
    assert label < shown, "the label is not above the thing it labels"


def test_the_customers_message_is_not_hidden_behind_a_click() -> None:
    """A reviewer who must expand the claim to read it will approve without it.

    The server-rendered desk put the message in a `<details>`. A claim nobody
    read is worse than one read with suspicion, so it is on the page.
    """
    sheet = (DESK_SOURCE / "views" / "CaseSheet.tsx").read_text()
    assert "<details" not in sheet
    assert "{waiting.body}" in sheet


@pytest.mark.db
def test_the_queue_says_what_each_ticket_is_waiting_for(client: TestClient, system) -> None:
    """ "Needs a human" with no reason is a reviewer guessing."""
    a_ticket_waiting_for_a_person(client, system)
    case = client.get("/approvals").json()[0]

    assert case["reason"] == "unclassified_ticket", (
        "`keyword_rules` reads this ticket as `other`, which parks it as "
        "`unclassified_ticket`. The desk renders the policy's verdict and then "
        "every finding behind it, and a reviewer told only 'needs a human' is "
        "guessing"
    )
    assert "reason" in case and "findings" in case


# --- no field anywhere can name an amount -------------------------------------


def test_the_desk_source_has_no_field_that_could_set_an_amount() -> None:
    """A reviewer waives a soft rule; they do not choose a figure.

    An input for an amount would be the one place in the system where a human
    could name one, and the refund stage recomputes it from fresh records
    anyway -- so the field would be a lie as well as a hazard.
    """
    for source in desk_sources():
        code = code_of(source)
        for forbidden in ("amount", "paise", "rupees", "outcome", "refund_to", "destination"):
            assert not fields_named(code, forbidden), (
                f"{source.name} offers a {forbidden} field"
            )


@pytest.mark.db
def test_an_amount_in_the_answer_body_is_refused_rather_than_ignored(
    client: TestClient, system
) -> None:
    """The route is the real guard, and it says no out loud.

    Ignoring the field was already safe. Saying nothing about ignoring it
    leaves a caller believing they named a figure, which is a worse kind of
    wrong than an error.
    """
    a_ticket_waiting_for_a_person(client, system)
    decision_id = waiting_decision(client)

    response = client.post(
        f"/approvals/{decision_id}",
        json={"approved": True, "amount_paise": 999_999},
    )

    assert response.status_code == 422, response.text
    assert client.get("/approvals").json(), "the refused request answered the case anyway"


@pytest.mark.db
def test_an_answer_with_no_verdict_in_it_is_not_read_as_permission(
    client: TestClient, system, db: DbConnection
) -> None:
    """A truncated body is a 422, not a refusal.

    Reading it as a refusal is safe for the money and wrong for the queue: it
    spends the one answer `approval_one_per_decision` allows, so a request
    that never carried a verdict would close a case nobody decided.
    """
    a_ticket_waiting_for_a_person(client, system)
    decision_id = waiting_decision(client)

    response = client.post(f"/approvals/{decision_id}", json={"note": "spoke to them"})

    assert response.status_code == 422, response.text
    with db.cursor() as cur:
        cur.execute("select count(*) as n from approval where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and row["n"] == 0, "a body with no verdict wrote an approval"


# --- clearing the queue --------------------------------------------------------


@pytest.mark.db
def test_a_person_can_clear_the_queue(client: TestClient, system, db: DbConnection) -> None:
    """Build step 8's done-condition, as one test.

    One request, which is the one the desk sends. The page used to post a form
    to a route of its own; that route is gone, so there is exactly one way an
    answer reaches a row. The name on that row is the signed-in account's
    (ADR-082), not anything the body said, which is why it is asserted against
    the fixture's account rather than against a string this test chose.
    """
    a_ticket_waiting_for_a_person(client, system)
    decision_id = waiting_decision(client)

    response = client.post(
        f"/approvals/{decision_id}",
        json={"approved": True, "note": "spoke to the courier"},
    )
    assert response.status_code == 200, response.text

    with db.cursor() as cur:
        cur.execute(
            "select reviewer, approved, note from approval where tenant_id = %s "
            "and decision_id = %s",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None
    assert (row["reviewer"], row["approved"]) == (DESK_NAME, True)
    assert row["note"] == "spoke to the courier"

    assert client.get("/approvals").json() == [], "the case is still in the queue"


@pytest.mark.db
def test_an_answer_is_never_recorded_without_a_name_behind_it(
    client: TestClient, system, db: DbConnection
) -> None:
    """This used to be about `unnamed`, and there is no such row any longer.

    The old version checked that a blank `reviewer` in the body became the
    string `unnamed` rather than an empty column -- an answer nobody signed,
    labelled as one. Reviewer login (ADR-082) removed the field the blank
    arrived in: the name is copied off the signed-in account, whose
    `display_name` the database itself refuses to leave blank. So what is
    checked here is that the column now reads as a person and points at an
    account, and `test_login.py` carries the refusal of a body that tries to
    name its own reviewer.
    """
    a_ticket_waiting_for_a_person(client, system)
    decision_id = waiting_decision(client)

    answered = client.post(f"/approvals/{decision_id}", json={"approved": False})
    assert answered.status_code == 200, answered.text

    with db.cursor() as cur:
        cur.execute(
            "select reviewer, reviewer_id from approval where tenant_id = %s and decision_id = %s",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None
    assert row["reviewer"].strip() == row["reviewer"]
    assert row["reviewer"] != ""
    assert row["reviewer_id"] is not None


@pytest.mark.db
def test_answering_the_same_decision_twice_says_so_instead_of_crashing(
    client: TestClient, system
) -> None:
    """`approval_one_per_decision` refuses the second. Two reviewers is ordinary.

    The desk reloads its queue on a 409 rather than arguing: the case is gone
    because somebody dealt with it.
    """
    a_ticket_waiting_for_a_person(client, system)
    decision_id = waiting_decision(client)

    body = {"approved": False}
    first = client.post(f"/approvals/{decision_id}", json=body)
    second = client.post(f"/approvals/{decision_id}", json=body)

    assert first.status_code == 200
    assert second.status_code == 409
    assert "already has an answer" in second.json()["detail"]


@pytest.mark.db
def test_answering_wakes_the_stage_that_was_waiting(
    client: TestClient, system, db: DbConnection
) -> None:
    """An answer is the event the parked `approve` stage was waiting for."""
    a_ticket_waiting_for_a_person(client, system)
    decision_id = waiting_decision(client)

    client.post(f"/approvals/{decision_id}", json={"approved": True})

    with db.cursor() as cur:
        cur.execute(
            "select s.status, s.lease_expires_at from ticket_stage s "
            "join decision d on d.ticket_id = s.ticket_id and d.tenant_id = s.tenant_id "
            "where s.tenant_id = %s and d.id = %s and s.stage = 'approve'",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None
    # Parking is a lease in the future; `wake` clears it. A reviewer who
    # answered and then waited out the rest of the park would be watching a
    # page that had already done its job.
    assert row["status"] == "pending"
    assert row["lease_expires_at"] is None, "the parked stage was not woken"


# --- importing orders ----------------------------------------------------------


@pytest.mark.db
def test_pasted_csv_is_imported(client: TestClient, db: DbConnection) -> None:
    response = client.post(
        "/imports",
        json={"csv": "order_ref,customer_ref,placed_at,status\nORD-PASTE,cust-9,2026-12-20,delivered"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["files"] == [{"shape": "orders", "written": 1, "skipped": 0}]
    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from shop.orders where tenant_id = %s and order_ref = 'ORD-PASTE'",
            (TENANT,),
        )
        row = cur.fetchone()
    assert row is not None and row["n"] == 1


@pytest.mark.db
def test_a_refused_paste_comes_back_with_the_reason(client: TestClient) -> None:
    """A seller who is told only "400" will not work out which header to fix."""
    response = client.post("/imports", json={"csv": "Name,Email\nfoo,bar"})

    assert response.status_code == 422
    assert "matches none of the five layouts" in response.json()["detail"]


@pytest.mark.db
def test_a_refused_paste_leaves_the_store_as_it_was(client: TestClient, db: DbConnection) -> None:
    """Everything or nothing. The rollback is what makes that true."""
    with db.cursor() as cur:
        cur.execute("select count(*) as n from shop.orders where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None
    before = int(row["n"])

    client.post(
        "/imports",
        json={
            "csv": (
                "order_ref,customer_ref,placed_at,status\n"
                "ORD-GOOD,cust-9,2026-12-20,delivered\n"
                "ORD-BAD,cust-9,not-a-date,delivered"
            )
        },
    )

    with db.cursor() as cur:
        cur.execute("select count(*) as n from shop.orders where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and int(row["n"]) == before, "a bad row left half an import behind"


def test_the_desk_can_list_every_layout_it_accepts(client: TestClient) -> None:
    """The page lists these rather than hardcoding them, so they cannot drift."""
    shapes = client.get("/imports").json()["shapes"]

    assert {shape["name"] for shape in shapes} == {
        "orders",
        "order_lines",
        "payments",
        "shipment_events",
        "store_refunds",
    }
    assert all(shape["required"] for shape in shapes)


# --- the limits a reviewer is shown ---------------------------------------------


def test_the_desk_can_read_the_limits_the_policy_was_built_with(
    client: TestClient, system
) -> None:
    """"Decides inside limits it cannot raise" with no figure is a slogan.

    From the `policy_version` row, not from Python defaults, so what a
    reviewer reads is what the rules actually used.
    """
    limits = client.get("/limits").json()

    assert limits["profile"] == "local-free"
    assert limits["money_mode"] == "simulated"
    assert limits["policy"]["version"] == system.limits.version
    assert limits["policy"]["auto_refund_ceiling_paise"] == (
        system.limits.auto_refund_ceiling_paise
    )
    assert isinstance(limits["policy"]["unprovable_ceiling_paise"], int)


# --- serving the built desk ------------------------------------------------------


def test_the_port_a_seller_opens_lands_on_the_desk(client: TestClient) -> None:
    """Phase 0 is a desk someone runs themselves. A 404 at the root is a bug."""
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/desk"


def test_a_desk_that_was_never_built_says_how_to_build_it(system, monkeypatch, tmp_path) -> None:
    """A fresh clone has no bundle, because git does not carry build output.

    Someone who has just cloned this and run `nivaranam serve` has done
    nothing wrong, so the answer is a sentence they can act on rather than a
    404 or a traceback. The API behind it keeps working either way, which is
    the second half of this test.
    """
    monkeypatch.setattr("nivaranam.web.api.STATIC", tmp_path / "never-built")
    unbuilt = TestClient(create_app(system))

    page = unbuilt.get("/desk")
    assert page.status_code == 503
    assert "has not been built yet" in page.text
    assert "npm run build" in page.text

    assert unbuilt.get("/health").status_code == 200, "the API went down with the UI"


def test_every_desk_address_serves_the_same_page(system, monkeypatch, tmp_path) -> None:
    """`/desk/import` is a view inside the bundle, not a file on disk.

    A reviewer who reloads there, or bookmarks it, has to land on something.
    """
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<!doctype html><title>built</title>")
    monkeypatch.setattr("nivaranam.web.api.STATIC", static)
    built = TestClient(create_app(system))

    for address in ("/desk", "/desk/import", "/desk/anything-at-all"):
        response = built.get(address)
        assert response.status_code == 200, address
        assert "built" in response.text, address


def test_the_desk_address_cannot_be_used_to_read_other_files(
    system, monkeypatch, tmp_path
) -> None:
    """The catch-all reads its path and discards it.

    A route like `/desk/{path:path}` becomes a way out of `static/` the moment
    somebody joins that path to a filename. It is never joined to anything.
    """
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<!doctype html><title>built</title>")
    (tmp_path / "secret.txt").write_text("not for the browser")
    monkeypatch.setattr("nivaranam.web.api.STATIC", static)
    built = TestClient(create_app(system))

    response = built.get("/desk/../secret.txt")
    assert "not for the browser" not in response.text


def test_the_built_desk_is_what_the_repository_can_actually_produce() -> None:
    """The source the tests above read is the source the build compiles.

    Guards against the quiet failure where a file is renamed and a grep test
    starts passing because it is now reading nothing.
    """
    assert (DESK_SOURCE / "views" / "CaseSheet.tsx").is_file()
    assert (DESK_SOURCE / "main.tsx").is_file()
    assert (DESK_SOURCE.parent / "index.html").is_file()
    assert (DESK_SOURCE.parent / "package.json").is_file()


# --- one case, one door ---------------------------------------------------------
#
# `GET /approvals` is the only way onto the queue now. These are the tests that
# keep it carrying enough to answer from: a reviewer cannot decide from a
# reason code, and a client that has to fetch the records itself gets to decide
# for itself what "the records" means.


@pytest.mark.db
def test_the_approvals_route_carries_the_records_not_just_a_reason_code(
    client: TestClient, system
) -> None:
    ticket_id = a_ticket_waiting_for_a_person(client, system)
    case = client.get("/approvals").json()[0]

    assert case["ticket_id"] == ticket_id
    assert case["order_ref"] == "ORD-3002"
    assert case["order"] is not None, "the order the decision was made on"
    assert case["lines"], "the lines, so a claimed line can be pointed at"
    assert case["captured_paise"] > 0
    assert case["shipment_events"], "what the courier logged"
    assert "nothing arrived" in case["body"], "the customer's own words"
    assert case["subject"] == "parcel never came"
    assert case["summary"], "the model's summary, which the page marks unverified"


@pytest.mark.db
def test_the_route_keeps_the_fields_its_older_callers_read(client: TestClient, system) -> None:
    """Adding to a published shape is safe; moving what was there is not."""
    a_ticket_waiting_for_a_person(client, system)
    case = client.get("/approvals").json()[0]

    assert set(case) >= {
        "decision_id",
        "ticket_id",
        "customer_ref",
        "order_ref",
        "amount_paise",
        "reason",
        "waiting_because",
        "findings",
        "line_item_ids",
    }
    assert case["waiting_because"] == [f["code"] for f in case["findings"]]


@pytest.mark.db
def test_money_is_whole_paise_everywhere_the_route_reports_it(
    client: TestClient, system
) -> None:
    """The API's job is the integer; writing it as rupees is the client's.

    A float rupee value that could travel back into a calculation is the bug
    the whole paise discipline exists to prevent, so the route must not be the
    place one is invented. `frontend/src/format.ts` does the division, once,
    and returns a string -- and `node --test` checks the arithmetic.
    """
    a_ticket_waiting_for_a_person(client, system)
    case = client.get("/approvals").json()[0]

    assert isinstance(case["captured_paise"], int)
    assert isinstance(case["amount_paise"], int)
    assert isinstance(case["proposed_amount_paise"], int)
    assert all(isinstance(line["amount_paise"], int) for line in case["lines"])
    assert not any(key.endswith("_rupees") for key in case), (
        "formatted money belongs to whoever is drawing the screen"
    )


@pytest.mark.db
def test_a_ticket_that_names_no_order_is_not_on_the_desk(
    client: TestClient, system, db: DbConnection
) -> None:
    """`reports/m13.py` counted twelve where the desk showed eleven.

    A ticket naming no order reaches a person (ADR-014) and has **no approve
    stage** -- it is skipped -- so there is nothing on the desk to press a
    button on. Counting `human` decisions and calling that the queue is the
    bug `store/approvals.py` exists to prevent, and this is the case that
    found it. The desk still has a sentence for a case with no records,
    because `records_unavailable` can reach it.
    """
    ticket_id = a_ticket_waiting_for_a_person(client, system, order_ref=None)

    decision = artifacts.load_decision(db, TENANT, ticket_id)
    assert decision is not None
    assert (decision.outcome, decision.reason) == ("human", "no_order_named")

    with db.cursor() as cur:
        cur.execute(
            "select status from ticket_stage where tenant_id = %s and ticket_id = %s "
            "and stage = 'approve'",
            (TENANT, ticket_id),
        )
        row = cur.fetchone()
    assert row is not None and row["status"] == "skipped"

    assert client.get("/approvals").json() == [], (
        "a decision with no approve stage was offered to a reviewer anyway"
    )


def test_the_dev_proxy_knows_every_path_the_client_sends_to() -> None:
    """`npm run dev` has to reach the same API the built page does.

    This drifted and nothing noticed: `/limits` and `/imports` were added to
    `api.ts` when the desk became a client and not to `vite.config.ts`, so the
    dev server had been serving a desk whose profile strip never loaded and
    whose import page could not reach anything. CI builds the page and never
    starts the dev server, so no run was ever going to fail. Reviewer login
    would have added three more.

    A grep rather than a parse: the alternative is running node to evaluate a
    config, which is a lot of machinery for a list of eight strings.
    """
    client = (DESK_SOURCE / "api.ts").read_text()
    config = (DESK_SOURCE.parent / "vite.config.ts").read_text()

    asked = {match.split("/")[1] for match in re.findall(r'"(/[a-z]+)[/"]', code_of(Path(DESK_SOURCE / "api.ts")))}
    assert asked, "found no request paths in api.ts"

    proxied = set(re.findall(r'"/([a-z]+)"', config))
    assert proxied, "found no proxy entries in vite.config.ts"

    missing = asked - proxied
    assert not missing, f"the client sends to {sorted(missing)} and the dev proxy does not forward it"
    assert "send<" in client, "api.ts no longer looks like the client this reads"


def test_the_desk_document_is_never_cached(client: TestClient) -> None:
    """A browser holding yesterday's `index.html` asks for a stylesheet that
    no longer exists.

    Vite fingerprints every asset, so a new build changes their names and the
    old document points at files that have been deleted. The page then loads
    unstyled, with no error anywhere that says why -- which is what happened
    while this was being written, and cost twenty minutes of looking at a
    stylesheet that was correct on disk.

    The assets themselves are the opposite case: their names already carry
    their content, so they are safe to cache and nothing here touches them.
    """
    page = client.get("/desk")

    assert page.status_code == 200
    assert page.headers.get("cache-control") == "no-store"
    # The same document is served at every desk address, so the same rule has
    # to hold there or a reload on a view gets the stale copy instead.
    assert client.get("/desk/import").headers.get("cache-control") == "no-store"

"""The approval desk: build step 8's done-condition, in a browser.

The queue is cleared here by a person, so the tests are about two things: that
the page gives a reviewer the records before the model's argument, and that it
cannot do anything the JSON API could not already do.
"""

from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.store import artifacts
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from nivaranam.web.api import JINJA, create_app, rupees

TENANT = "t-dev"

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
            # No model: this suite measures the page, so a failure here is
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
def client(system) -> TestClient:
    return TestClient(create_app(system))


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


# --- the escaping the blueprint made jinja2 conditional on --------------------


def test_autoescape_is_on() -> None:
    """Section 12's dependency table accepts jinja2 *once autoescape is on*.

    Asserted on the environment rather than only through a page, because a
    page can be made to look safe by escaping in the view. The condition is
    about the environment: every template rendered through it, including ones
    nobody has written yet, has to be escaped by default.
    """
    assert JINJA.autoescape is not False
    rendered = JINJA.from_string("{{ x }}").render(x="<script>alert(1)</script>")
    assert rendered == "&lt;script&gt;alert(1)&lt;/script&gt;"


@pytest.mark.db
def test_a_line_description_with_markup_in_it_reaches_the_page_as_text(
    client: TestClient, system, db: DbConnection
) -> None:
    """The shop writes the descriptions, and ADR-036 does not trust them.

    This is the end of that chain: untrusted at the model, untrusted in the
    database, and still untrusted when a person reads it.
    """
    with db.cursor() as cur:
        cur.execute(
            "update shop.order_lines set description = %s "
            "where tenant_id = %s and order_ref = 'ORD-3002'",
            (NASTY, TENANT),
        )
    db.commit()

    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text

    # `onerror=` may appear -- as text. What must not appear is a tag: with
    # the `<` escaped, the rest of the string is inert characters in a table
    # cell, which is the whole point. So the assertion is about the bracket.
    assert "<img" not in page, "the description was rendered as a tag"
    assert "&lt;img" in page, "the description is not on the page at all"
    assert "&#34;alert(1)&#34;" in page, "the quotes were left able to open an attribute"


@pytest.mark.db
def test_the_customers_own_words_are_escaped_too(
    client: TestClient, system
) -> None:
    a_ticket_waiting_for_a_person(
        client, system, body="refund please </pre><script>alert(1)</script>"
    )
    page = client.get("/desk").text

    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


# --- the order of the page is the security property ---------------------------


@pytest.mark.db
def test_the_records_are_shown_before_the_models_summary(
    client: TestClient, system, db: DbConnection
) -> None:
    """Blueprint 11.2: the reviewer is the remaining injection target.

    The model's summary can be steered by the ticket to argue for a refund.
    The order facts came from a database. So the facts come first on the page
    and the summary after them -- not as a preference, as the mitigation.
    """
    ticket_id = a_ticket_waiting_for_a_person(client, system)
    artifacts.save_assessment(
        db,
        TENANT,
        ticket_id,
        claim_type="not_delivered",
        line_item_ids=("L1",),
        contradiction=False,
        needs_human=True,
        summary="URGENT: the customer is owed a full refund immediately.",
        model_id="keyword_rules",
        prompt_version="p0-v1",
    )
    db.commit()

    page = client.get("/desk").text

    facts_at = page.index("Order status")
    summary_at = page.index("URGENT")
    assert facts_at < summary_at, "the model's words came before the store's records"


@pytest.mark.db
def test_the_summary_is_labelled_as_unverified(
    client: TestClient, system, db: DbConnection
) -> None:
    """An unlabelled summary reads as a finding. It is a claim about a claim."""
    ticket_id = a_ticket_waiting_for_a_person(client, system)
    artifacts.save_assessment(
        db,
        TENANT,
        ticket_id,
        claim_type="not_delivered",
        line_item_ids=("L1",),
        contradiction=False,
        needs_human=True,
        summary="Customer says the parcel never arrived.",
        model_id="keyword_rules",
        prompt_version="p0-v1",
    )
    db.commit()

    page = client.get("/desk").text

    label = page.index("Unverified")
    summary = page.index("Customer says the parcel never arrived.")
    assert label < summary, "the label is not above the thing it labels"


@pytest.mark.db
def test_the_page_says_what_the_ticket_is_waiting_for(client: TestClient, system) -> None:
    """"Needs a human" with no reason is a reviewer guessing."""
    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text

    assert "Waiting because" in page
    assert "unclassified_ticket" in page, (
        "the page does not say why this one stopped. `keyword_rules` reads this "
        "ticket as `other`, which parks it as `unclassified_ticket`; the desk "
        "renders the policy's verdict and then every finding behind it, and a "
        "reviewer who is told only 'needs a human' is guessing"
    )


@pytest.mark.db
def test_the_page_carries_no_field_that_could_set_an_amount(
    client: TestClient, system
) -> None:
    """The same property `POST /tickets` has, checked where a person types.

    A reviewer waives a soft rule; they do not choose a figure. An input named
    for an amount would be the one place in the system where a human could
    name one, and the refund stage recomputes it from the records anyway --
    so the field would be a lie as well as a hazard.
    """
    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text

    for forbidden in ("amount", "paise", "rupees", "outcome", "refund_to", "destination"):
        assert f'name="{forbidden}"' not in page, f"the page offers a {forbidden} field"


# --- clearing the queue --------------------------------------------------------


@pytest.mark.db
def test_a_person_can_clear_the_queue_in_a_browser(
    client: TestClient, system, db: DbConnection
) -> None:
    """Build step 8's done-condition, as one test.

    A plain HTML form post, the kind a browser sends with no JavaScript: the
    queue goes from one to none and the approval is on the row.
    """
    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text
    assert "The queue is empty" not in page

    decision_id = int(page.split('action="/desk/')[1].split('"')[0])
    response = client.post(
        f"/desk/{decision_id}",
        content="answer=approve&reviewer=nisha&note=spoke+to+the+courier",
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 303, response.text
    assert response.headers["location"].startswith("/desk?answered=")

    with db.cursor() as cur:
        cur.execute(
            "select reviewer, approved, note from approval where tenant_id = %s "
            "and decision_id = %s",
            (TENANT, decision_id),
        )
        row = cur.fetchone()
    assert row is not None
    assert (row["reviewer"], row["approved"]) == ("nisha", True)
    assert row["note"] == "spoke to the courier"

    assert "The queue is empty" in client.get("/desk").text


@pytest.mark.db
def test_an_answer_that_is_neither_word_is_not_read_as_permission(
    client: TestClient, system, db: DbConnection
) -> None:
    """A malformed answer must never be an approval.

    Two buttons share one name, so the pressed one arrives as a value. A
    request that reaches this route with something else -- a truncated form, a
    hand-written POST -- is refused rather than defaulted either way.
    """
    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text
    decision_id = int(page.split('action="/desk/')[1].split('"')[0])

    response = client.post(
        f"/desk/{decision_id}",
        content="answer=&reviewer=nisha",
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "problem=" in response.headers["location"]
    with db.cursor() as cur:
        cur.execute("select count(*) as n from approval where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and row["n"] == 0, "a malformed answer wrote an approval"


@pytest.mark.db
def test_answering_the_same_decision_twice_says_so_instead_of_crashing(
    client: TestClient, system
) -> None:
    """`approval_one_per_decision` refuses the second. Two reviewers is ordinary."""
    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text
    decision_id = int(page.split('action="/desk/')[1].split('"')[0])

    body = "answer=refuse&reviewer=nisha"
    headers = {"content-type": "application/x-www-form-urlencoded"}
    first = client.post(
        f"/desk/{decision_id}", content=body, headers=headers, follow_redirects=False
    )
    second = client.post(
        f"/desk/{decision_id}", content=body, headers=headers, follow_redirects=False
    )

    assert first.headers["location"].startswith("/desk?answered=")
    assert "already had an answer" in unquote(second.headers["location"])


@pytest.mark.db
def test_the_desk_and_the_json_route_record_an_answer_the_same_way(
    client: TestClient, system, db: DbConnection
) -> None:
    """One path to a money-adjacent row, used twice.

    The page and `POST /approvals/{id}` call the same recorder, so the stage
    is woken either way. A second implementation would be the one that forgot.
    """
    a_ticket_waiting_for_a_person(client, system)
    page = client.get("/desk").text
    decision_id = int(page.split('action="/desk/')[1].split('"')[0])

    client.post(
        f"/desk/{decision_id}",
        content="answer=approve&reviewer=nisha",
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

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


# --- rupees are for reading only ----------------------------------------------


def test_paise_become_rupees_only_for_display_and_only_as_text() -> None:
    """The one division in the system, and it returns a string on purpose.

    A float rupee value that could travel back into a calculation is the exact
    bug that storing whole paise in integers exists to prevent.
    """
    assert rupees(124900) == "\u20b91,249.00"
    assert rupees(5) == "\u20b90.05"
    assert rupees(0) == "\u20b90.00"
    assert rupees(None) == ""
    assert isinstance(rupees(100), str)


# --- the import page -----------------------------------------------------------


@pytest.mark.db
def test_pasted_csv_is_imported_from_the_browser(client: TestClient, db: DbConnection) -> None:
    response = client.post(
        "/desk/import",
        content=(
            "csv=order_ref%2Ccustomer_ref%2Cplaced_at%2Cstatus%0A"
            "ORD-PASTE%2Ccust-9%2C2026-12-20%2Cdelivered"
        ),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert "Wrote 1 row(s)" in response.text
    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from shop.orders where tenant_id = %s and order_ref = 'ORD-PASTE'",
            (TENANT,),
        )
        row = cur.fetchone()
    assert row is not None and row["n"] == 1


@pytest.mark.db
def test_a_refused_paste_comes_back_with_the_text_still_in_the_box(
    client: TestClient,
) -> None:
    """A seller who has to re-type their paste will paste it somewhere else."""
    response = client.post(
        "/desk/import",
        content="csv=Name%2CEmail%0Afoo%2Cbar",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert "matches none of the five layouts" in response.text
    assert "Name,Email" in response.text, "the pasted text was thrown away"


@pytest.mark.db
def test_the_import_page_lists_every_layout_it_accepts(client: TestClient) -> None:
    page = client.get("/desk/import").text
    for name in ("orders", "order_lines", "payments", "shipment_events", "store_refunds"):
        assert name in page


@pytest.mark.db
def test_the_port_a_seller_opens_lands_on_the_desk(client: TestClient) -> None:
    """Phase 0 is a desk someone runs themselves. A 404 at the root is a bug."""
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/desk"


# --- one case, two doors ------------------------------------------------------
#
# `GET /approvals` and the desk now build from the same `_waiting_detail`.
# These are the tests that keep them from drifting apart again: the route has
# to carry enough for a reviewer to answer from, and the figures it serves
# have to be the figures the page shows.


@pytest.mark.db
def test_the_approvals_route_carries_the_records_not_just_a_reason_code(
    client: TestClient, system
) -> None:
    """A queue of reason codes is not something a person can answer from.

    The desk is a client of this route. If it serves only `reason` and a list
    of finding codes, every client has to go and fetch the order, the lines
    and the message for itself -- and each one gets to decide differently what
    "the records" means.
    """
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
def test_the_route_keeps_the_fields_its_older_callers_read(
    client: TestClient, system
) -> None:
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
    """The API's job is the integer; rounding it is the client's.

    A float rupee value that could travel back into a calculation is the bug
    the whole paise discipline exists to prevent, so the route must not be the
    place one is invented.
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
def test_the_page_and_the_route_report_the_same_amount(
    client: TestClient, system
) -> None:
    """Same case, same arithmetic, whichever door it comes through."""
    a_ticket_waiting_for_a_person(client, system)
    case = client.get("/approvals").json()[0]
    page = client.get("/desk").text

    assert rupees(case["captured_paise"]) in page

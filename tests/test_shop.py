"""The showcase shop: a visitor buys something, pays, then complains about it.

This is the part of the demonstration a stranger touches, so the tests are
about the lines it must not cross rather than about the happy path, which is
one test near the top.

Five of them are load-bearing:

- **Nothing is booked before the provider confirms.** An order written on the
  browser's word is an order that may not have been paid for, and the refund
  stage would later try to send money back along a payment that does not
  exist.
- **The price is the server's.** A basket posted with its own prices is a
  visitor deciding what a lamp costs.
- **Tickets stay synthetic.** `data_origin` is what `nivaranam check` counts
  for real tickets, and a demo visitor is not a customer.
- **The money mode is `test`.** Simulated money with a real gateway payment
  would be two records disagreeing; live money in a shop selling invented
  goods would be a charge for nothing.
- **`payment_ref` is Razorpay's own id.** That is the one field that decides
  whether a refund can reach the payment it came from.

Nothing dials a socket: the till talks to `FakeRazorpay`.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from nivaranam.store.db import DbConnection
from nivaranam.storefront.catalogue import CATALOGUE
from nivaranam.storefront.till import Till
from nivaranam.storefront.web import MONEY_KEYS, _came_out, create_shop

from tests.conftest import POLICY
from tests.razorpay_fake import BASE_URL, SECRET, TEST_KEY_ID, FakeRazorpay

SHOP = "t-shop-web"

LAMP = next(item for item in CATALOGUE if item.sku == "SKU-LAMP-01")
MUG = next(item for item in CATALOGUE if item.sku == "SKU-MUG-01")


def register(conn: DbConnection, *, money_mode: str = "test") -> None:
    with conn.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s) "
            "on conflict (tenant_id) do update set money_mode = excluded.money_mode",
            (SHOP, "Lamploom Demo", money_mode),
        )
        cur.execute(
            "insert into policy_version (version, auto_refund_ceiling_paise, "
            "unprovable_ceiling_paise, unprovable_daily_store_cap_paise, "
            "unprovable_window_days, damage_claim_window_days, "
            "customer_refund_window_days, max_refunds_in_window, not_delivered_grace_days) "
            "values (%s, 200000, 50000, 500000, 90, 7, 90, 3, 3) on conflict do nothing",
            (POLICY,),
        )
    conn.commit()


@pytest.fixture
def fake() -> FakeRazorpay:
    return FakeRazorpay()


@pytest.fixture
def shop(db: DbConnection, db_url: str, fake: FakeRazorpay) -> TestClient:
    register(db)
    till = Till(TEST_KEY_ID, SECRET, BASE_URL, transport=fake.transport())
    app = create_shop(
        database_url=db_url, tenant_id=SHOP, till=till, policy_version=POLICY
    )
    return TestClient(app)


def buy(client: TestClient, fake: FakeRazorpay, skus: list[str]) -> dict:
    """Walk the whole counter: open an order, pay it, book it."""
    opened = client.post("/api/checkout", json={"skus": skus})
    assert opened.status_code == 200, opened.text
    order_id = opened.json()["order_id"]
    payment_id, signature = fake.pay(order_id)
    booked = client.post(
        "/api/paid",
        json={"order_id": order_id, "payment_id": payment_id, "signature": signature},
    )
    assert booked.status_code == 200, booked.text
    return booked.json()


# --- the counter --------------------------------------------------------------


def test_the_catalogue_is_the_shops_own_and_carries_its_prices(shop: TestClient) -> None:
    body = shop.get("/api/catalogue").json()

    assert len(body["items"]) == len(CATALOGUE)
    lamp = next(item for item in body["items"] if item["sku"] == LAMP.sku)
    assert lamp["amount_paise"] == LAMP.amount_paise
    assert lamp["description"] == LAMP.description


def test_buying_two_things_opens_one_order_for_their_total(
    shop: TestClient, fake: FakeRazorpay
) -> None:
    opened = shop.post("/api/checkout", json={"skus": [LAMP.sku, MUG.sku]}).json()

    assert opened["amount_paise"] == LAMP.amount_paise + MUG.amount_paise
    assert opened["currency"] == "INR"
    assert opened["key_id"] == TEST_KEY_ID
    assert opened["order_id"] in fake.orders


def test_a_price_the_page_sends_is_ignored(shop: TestClient) -> None:
    """The basket is skus. What a lamp costs is not the visitor's to say."""
    opened = shop.post(
        "/api/checkout",
        json={"skus": [LAMP.sku], "amount_paise": 100, "total": 100},
    )

    assert opened.status_code == 200
    assert opened.json()["amount_paise"] == LAMP.amount_paise


def test_a_basket_with_nothing_in_it_is_refused(shop: TestClient) -> None:
    assert shop.post("/api/checkout", json={"skus": []}).status_code == 422


def test_a_sku_the_shop_does_not_sell_is_refused(shop: TestClient) -> None:
    refused = shop.post("/api/checkout", json={"skus": ["SKU-NOT-A-THING"]})

    assert refused.status_code == 400
    assert "SKU-NOT-A-THING" in refused.json()["detail"]


def test_what_happened_to_the_order_is_the_visitors_to_choose(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    """It is a pretend shop: the visitor picks the story, and the records are
    written to agree with it. An order that says `delivered` with no delivery
    event makes H3 and S3 read differently from the same order with one."""
    opened = shop.post(
        "/api/checkout", json={"skus": [LAMP.sku], "happened": "never_arrived"}
    ).json()
    payment_id, signature = fake.pay(opened["order_id"])
    booked = shop.post(
        "/api/paid",
        json={
            "order_id": opened["order_id"],
            "payment_id": payment_id,
            "signature": signature,
        },
    ).json()

    with db.cursor() as cur:
        cur.execute(
            "select status from shop.orders where tenant_id = %s and order_ref = %s",
            (SHOP, booked["order_ref"]),
        )
        row = cur.fetchone()
        cur.execute(
            "select count(*) as n from shop.shipment_events where tenant_id = %s "
            "and order_ref = %s and kind = 'delivered'",
            (SHOP, booked["order_ref"]),
        )
        delivered = cur.fetchone()

    assert row is not None and row["status"] == "in_transit"
    assert delivered is not None and delivered["n"] == 0


def test_a_delivered_order_carries_its_delivery_event(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    booked = buy(shop, fake, [LAMP.sku])

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from shop.shipment_events where tenant_id = %s "
            "and order_ref = %s and kind = 'delivered'",
            (SHOP, booked["order_ref"]),
        )
        row = cur.fetchone()

    assert row is not None and row["n"] == 1


def test_one_thing_the_visitor_describes_themselves_can_be_bought(
    shop: TestClient,
) -> None:
    opened = shop.post(
        "/api/checkout",
        json={
            "skus": [],
            "custom": {"description": "Hand-knotted rug", "amount_paise": 249900},
        },
    )

    assert opened.status_code == 200
    assert opened.json()["amount_paise"] == 249900


def test_a_custom_line_priced_above_the_shops_ceiling_is_refused(
    shop: TestClient, fake: FakeRazorpay
) -> None:
    """422, because the ceiling is on the field rather than in a hand-written
    check further in. What matters is that nothing reached the provider."""
    refused = shop.post(
        "/api/checkout",
        json={"skus": [], "custom": {"description": "A yacht", "amount_paise": 9_000_000}},
    )

    assert refused.status_code == 422
    assert fake.orders == {}


# --- paying -------------------------------------------------------------------


def test_a_confirmed_payment_books_an_order_with_the_providers_amount(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    """`order_ledger` is ours and the pipeline fills it when it gathers the
    case. What the shop writes is the merchant's own book, and the captured
    figure there has to be the provider's."""
    booked = buy(shop, fake, [LAMP.sku])

    with db.cursor() as cur:
        cur.execute(
            "select amount_paise, captured from shop.payments "
            "where tenant_id = %s and order_ref = %s",
            (SHOP, booked["order_ref"]),
        )
        row = cur.fetchone()

    assert row is not None
    assert row["amount_paise"] == LAMP.amount_paise
    assert row["captured"] is True


def test_the_payment_reference_written_is_the_providers_own_id(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    """Without this a refund has nowhere to go: the adapter puts
    `payment_ref` straight into Razorpay's URL path."""
    booked = buy(shop, fake, [MUG.sku])

    with db.cursor() as cur:
        cur.execute(
            "select payment_ref from shop.payments where tenant_id = %s and order_ref = %s",
            (SHOP, booked["order_ref"]),
        )
        row = cur.fetchone()

    assert row is not None
    assert row["payment_ref"].startswith("pay_")


def test_a_payment_that_does_not_verify_books_nothing(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    opened = shop.post("/api/checkout", json={"skus": [LAMP.sku]}).json()
    payment_id, _ = fake.pay(opened["order_id"])

    refused = shop.post(
        "/api/paid",
        json={
            "order_id": opened["order_id"],
            "payment_id": payment_id,
            "signature": "0" * 64,
        },
    )

    assert refused.status_code == 400
    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from shop.orders where tenant_id = %s", (SHOP,)
        )
        row = cur.fetchone()
    assert row is not None and row["n"] == 0


def test_paying_the_same_order_twice_leaves_one_order(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    opened = shop.post("/api/checkout", json={"skus": [LAMP.sku]}).json()
    payment_id, signature = fake.pay(opened["order_id"])
    body = {
        "order_id": opened["order_id"],
        "payment_id": payment_id,
        "signature": signature,
    }

    first = shop.post("/api/paid", json=body)
    second = shop.post("/api/paid", json=body)

    assert first.json()["order_ref"] == second.json()["order_ref"]
    with db.cursor() as cur:
        cur.execute("select count(*) as n from shop.orders where tenant_id = %s", (SHOP,))
        row = cur.fetchone()
    assert row is not None and row["n"] == 1


# --- complaining --------------------------------------------------------------


def test_a_complaint_raises_a_ticket_against_the_order(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    booked = buy(shop, fake, [LAMP.sku])

    raised = shop.post(
        "/api/complaint",
        json={
            "order_ref": booked["order_ref"],
            "subject": "The lamp arrived broken",
            "body": "It was in two pieces in the box. I would like my money back.",
        },
    )

    assert raised.status_code == 200
    with db.cursor() as cur:
        cur.execute(
            "select order_ref, data_origin, source from ticket where id = %s",
            (raised.json()["ticket_id"],),
        )
        row = cur.fetchone()
    assert row is not None
    assert row["order_ref"] == booked["order_ref"]


def test_every_ticket_the_shop_raises_is_synthetic(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    """`nivaranam check` counts `data_origin = 'real'`. A demo visitor is not
    a customer, and this is the column that says so."""
    booked = buy(shop, fake, [MUG.sku])
    raised = shop.post(
        "/api/complaint",
        json={
            "order_ref": booked["order_ref"],
            "subject": "Never turned up",
            "body": "Three weeks and nothing.",
        },
    )

    with db.cursor() as cur:
        cur.execute(
            "select data_origin from ticket where id = %s", (raised.json()["ticket_id"],)
        )
        row = cur.fetchone()
    assert row is not None and row["data_origin"] == "synthetic"


def test_a_complaint_about_an_order_the_shop_never_booked_is_refused(
    shop: TestClient,
) -> None:
    refused = shop.post(
        "/api/complaint",
        json={
            "order_ref": "ORD-SOMEBODY-ELSES",
            "subject": "Refund please",
            "body": "I would like my money back for this.",
        },
    )

    assert refused.status_code == 404


def test_a_complaint_about_somebody_elses_order_is_refused(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection, db_url: str
) -> None:
    """Two browsers, two shoppers. One must not write in about the other's
    order: the desk would show a reviewer a case that names the wrong buyer."""
    booked = buy(shop, fake, [LAMP.sku])
    till = Till(TEST_KEY_ID, SECRET, BASE_URL, transport=fake.transport())
    other = TestClient(
        create_shop(
            database_url=db_url, tenant_id=SHOP, till=till, policy_version=POLICY
        )
    )

    refused = other.post(
        "/api/complaint",
        json={
            "order_ref": booked["order_ref"],
            "subject": "Refund please",
            "body": "I would like my money back for this order.",
        },
    )

    assert refused.status_code == 404


def test_an_empty_complaint_is_refused(
    shop: TestClient, fake: FakeRazorpay
) -> None:
    booked = buy(shop, fake, [LAMP.sku])

    refused = shop.post(
        "/api/complaint",
        json={"order_ref": booked["order_ref"], "subject": "", "body": ""},
    )

    assert refused.status_code == 422


# --- the money mode -----------------------------------------------------------


def test_a_shop_over_simulated_money_refuses_to_open(
    db: DbConnection, db_url: str, fake: FakeRazorpay
) -> None:
    """Pretend money on our side and a real sandbox payment on theirs are two
    records that disagree about the same order."""
    register(db, money_mode="simulated")
    till = Till(TEST_KEY_ID, SECRET, BASE_URL, transport=fake.transport())
    client = TestClient(
        create_shop(
            database_url=db_url, tenant_id=SHOP, till=till, policy_version=POLICY
        )
    )

    refused = client.post("/api/checkout", json={"skus": [LAMP.sku]})

    assert refused.status_code == 503
    assert "simulated" in refused.json()["detail"]


def test_a_shop_over_live_money_refuses_to_open(
    db: DbConnection, db_url: str, fake: FakeRazorpay
) -> None:
    register(db, money_mode="live")
    till = Till(TEST_KEY_ID, SECRET, BASE_URL, transport=fake.transport())
    client = TestClient(
        create_shop(
            database_url=db_url, tenant_id=SHOP, till=till, policy_version=POLICY
        )
    )

    refused = client.post("/api/checkout", json={"skus": [LAMP.sku]})

    assert refused.status_code == 503
    assert "live" in refused.json()["detail"]


def test_a_store_that_is_not_registered_at_all_refuses_to_open(
    db_url: str, fake: FakeRazorpay
) -> None:
    till = Till(TEST_KEY_ID, SECRET, BASE_URL, transport=fake.transport())
    client = TestClient(
        create_shop(
            database_url=db_url,
            tenant_id="t-no-such-store",
            till=till,
            policy_version=POLICY,
        )
    )

    refused = client.post("/api/checkout", json={"skus": [LAMP.sku]})

    assert refused.status_code == 503


# --- what the page is told ----------------------------------------------------


def test_the_shop_never_hands_the_page_the_key_secret(
    shop: TestClient, fake: FakeRazorpay
) -> None:
    opened = shop.post("/api/checkout", json={"skus": [LAMP.sku]})
    booked = buy(shop, fake, [MUG.sku])

    assert SECRET not in opened.text
    assert SECRET not in str(booked)
    assert SECRET not in shop.get("/api/catalogue").text


# --- where the data went ------------------------------------------------------


def test_the_flow_of_a_ticket_lists_all_six_stages_in_order(
    shop: TestClient, fake: FakeRazorpay, db: DbConnection
) -> None:
    booked = buy(shop, fake, [LAMP.sku])
    raised = shop.post(
        "/api/complaint",
        json={
            "order_ref": booked["order_ref"],
            "subject": "Broken",
            "body": "It arrived in two pieces and I would like a refund.",
        },
    ).json()

    flow = shop.get(f"/api/flow/{raised['ticket_id']}")

    assert flow.status_code == 200
    body = flow.json()
    assert [stage["stage"] for stage in body["stages"]] == [
        "gather",
        "assess",
        "decide",
        "approve",
        "refund",
        "reply",
    ]
    assert all(stage["status"] == "pending" for stage in body["stages"])
    assert body["ticket"]["order_ref"] == booked["order_ref"]


def test_the_flow_of_a_ticket_carries_the_words_the_visitor_wrote(
    shop: TestClient, fake: FakeRazorpay
) -> None:
    """The page shows what went in. That is the visitor's own text, read back
    from the database rather than kept in the browser.

    It comes back as one field because the ticket is one field: `intake` joins
    the form's subject line onto the body, and nothing downstream knows they
    were ever apart. The page must not pretend otherwise.
    """
    booked = buy(shop, fake, [LAMP.sku])
    raised = shop.post(
        "/api/complaint",
        json={
            "order_ref": booked["order_ref"],
            "subject": "Never turned up",
            "body": "Three weeks and nothing at all.",
        },
    ).json()

    body = shop.get(f"/api/flow/{raised['ticket_id']}").json()

    assert "subject" not in body["ticket"]
    assert body["ticket"]["body"] == (
        "Never turned up\n\nThree weeks and nothing at all."
    )


def test_the_flow_of_a_ticket_in_another_store_is_not_served(
    shop: TestClient, db: DbConnection
) -> None:
    """The showcase may only show its own traffic. A desk ticket from the
    store that holds the evidence must not be readable from an open page."""
    with db.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values "
            "('t-elsewhere', 'Somewhere Else', 'simulated') on conflict do nothing"
        )
        cur.execute(
            "insert into customer (tenant_id, customer_ref) values "
            "('t-elsewhere', 'cust-x') on conflict do nothing"
        )
        cur.execute(
            "insert into ticket (tenant_id, customer_ref, order_ref, body, source, "
            "data_origin, pipeline_version) values ('t-elsewhere', 'cust-x', null, "
            "'private', 'test', 'synthetic', 1) returning id"
        )
        row = cur.fetchone()
    db.commit()
    assert row is not None

    assert shop.get(f"/api/flow/{row['id']}").status_code == 404


def test_a_flow_for_a_ticket_that_does_not_exist_is_a_404(shop: TestClient) -> None:
    assert shop.get("/api/flow/99999999").status_code == 404


def test_the_queue_lists_the_showcases_own_recent_tickets(
    shop: TestClient, fake: FakeRazorpay
) -> None:
    booked = buy(shop, fake, [MUG.sku])
    raised = shop.post(
        "/api/complaint",
        json={
            "order_ref": booked["order_ref"],
            "subject": "Wrong colour",
            "body": "I ordered the black one and a white one arrived.",
        },
    ).json()

    queue = shop.get("/api/queue").json()

    waiting = {entry["ticket_id"]: entry for entry in queue["tickets"]}
    assert raised["ticket_id"] in waiting
    entry = waiting[raised["ticket_id"]]
    # The label is the body's first line, which is a label only because this
    # shop's form put one there.
    assert entry["first_line"] == "Wrong colour"
    assert entry["order_ref"] == booked["order_ref"]
    assert (entry["done"], entry["stages"]) == (0, 6)


def test_the_limits_the_hall_shows_come_from_the_stores_policy_row(
    shop: TestClient,
) -> None:
    """The hall draws its ceiling from here. Hard-coding it in the page would
    make it a drawing of the system rather than a window onto it."""
    limits = shop.get("/api/limits").json()

    assert limits["auto_refund_ceiling_paise"] == 200000
    assert limits["policy_version"] == POLICY
    assert limits["rules"] == 8
    assert limits["hard_rules"] == 5


# --- the pages themselves -----------------------------------------------------


def test_the_hall_is_served_at_the_shops_root(shop: TestClient) -> None:
    """One process, one port. The pages come from the app that answers them,
    so there is no second server to start and no CORS to configure."""
    page = shop.get("/")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "<title>" in page.text


@pytest.mark.parametrize("path", ["/shop", "/flow"])
def test_the_other_two_pages_are_served_at_clean_paths(
    shop: TestClient, path: str
) -> None:
    """The nav links are `./shop` and `./flow`, not `./shop.html`. These are
    three separate documents, so each has its own address."""
    page = shop.get(path)

    assert page.status_code == 200, page.text
    assert page.headers["content-type"].startswith("text/html")


def test_a_page_that_does_not_exist_is_a_404_and_not_the_hall(
    shop: TestClient,
) -> None:
    """No single-page fallback. Serving the hall for `/fl0w` would hide a
    broken link behind a page that looks fine."""
    assert shop.get("/nowhere").status_code == 404


def test_every_asset_the_hall_asks_for_is_served(shop: TestClient) -> None:
    """Not one asset: all of them.

    The build renames every file with a content hash, so a page that asks for
    a name the mount cannot find is the exact failure this catches -- and it
    is silent in a browser, which simply renders an unstyled page.
    """
    page = shop.get("/").text
    asked = set(re.findall(r'(?:href|src)="(\./assets/[^"]+)"', page))

    assert len(asked) >= 4, page  # stylesheet, two modules, a font, a favicon

    for asset in sorted(asked):
        served = shop.get(asset.lstrip("."))
        assert served.status_code == 200, asset


def test_with_no_build_present_the_root_says_how_to_build_it(
    db: DbConnection, db_url: str, fake: FakeRazorpay, tmp_path
) -> None:
    """A fresh clone has no `static/`. The shop still starts, and the page it
    serves names the one command that fixes it rather than a 500 or an empty
    directory listing."""
    register(db)
    till = Till(TEST_KEY_ID, SECRET, BASE_URL, transport=fake.transport())
    app = create_shop(
        database_url=db_url,
        tenant_id=SHOP,
        till=till,
        policy_version=POLICY,
        static_dir=tmp_path / "not-built",
    )
    page = TestClient(app).get("/")

    assert page.status_code == 200
    assert "build:showcase" in page.text


# --- the one rule about what an amount looks like -----------------------------


def test_every_money_line_leaves_here_as_plain_paise() -> None:
    """The page formats amounts; this module must not.

    `rupees()` in the frontend is the single rule for the rupee sign, Indian
    grouping and two decimals. A second copy of it here is how one screen ends
    up saying 1,23,456 and another 123,456 for the same money -- which is
    exactly what this replaced: an f-string that wrote `Rs 499.00`.

    So every key named in `MONEY_KEYS` has to arrive as digits, and every
    money line `_came_out` produces has to be under one of those keys.
    """
    decision = {
        "outcome": "refund",
        "reason": "refund_proven",
        "amount_paise": 49900,
        "proposed_amount_paise": 120000,
        "findings": ["S1"],
        "unprovable": False,
        "policy_version": POLICY,
    }
    refund = {
        "state": "succeeded",
        "amount_paise": 49900,
        "gateway_ref": "rfnd_test",
        "unprovable": False,
    }

    decided = dict(_came_out("decide", None, decision, None, None, None))
    refunded = dict(_came_out("refund", None, decision, None, refund, None))

    for key in MONEY_KEYS:
        assert key in decided or key in refunded, f"{key} is never produced"

    for key, value in {**decided, **refunded}.items():
        if key in MONEY_KEYS:
            assert value.isdigit(), f"{key} is {value!r}, which the page cannot format"
        else:
            assert not value.isdigit() or key == "amount", key

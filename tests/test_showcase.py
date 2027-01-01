"""The showcase: the desk and the shop on one port.

`showcase.py` is a composition root, which is the only kind of module allowed
to know both of these. That is not a loophole in the import table, it is the
table working: `web/` still cannot see `storefront`, so the pipeline still
cannot reach its own traffic generator. What a composition root knows, the
system does not.

Everything here is about the seams. The two apps are tested on their own in
`test_desk.py`, `test_login.py` and `test_shop.py`; this suite asks whether
mounting them together changed anything it should not have -- whether a gated
desk route is still gated, whether the shop is still refused over the wrong
money, and whether the whole thing still refuses to listen anywhere but this
laptop.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nivaranam.bootstrap import StartupRefused, build
from nivaranam.showcase import SHOWCASE_PREFIX, RefusedToShowcase, build_showcase
from nivaranam.store.db import DbConnection

from tests.conftest import POLICY, TENANT, seed_store
from tests.razorpay_fake import BASE_URL, LIVE_KEY_ID, SECRET, TEST_KEY_ID, FakeRazorpay

SHOP = "t-showcase-shop"


@pytest.fixture
def fake() -> FakeRazorpay:
    return FakeRazorpay()


def a_store(conn: DbConnection, tenant_id: str, money_mode: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s) "
            "on conflict (tenant_id) do update set money_mode = excluded.money_mode",
            (tenant_id, "Showcase Store", money_mode),
        )
    conn.commit()


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    seed_store(db)
    a_store(db, SHOP, "test")
    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
            "investigator": "keyword_rules",
            "tenant_id": TENANT,
            "store_name": "Dev Store",
            "inbox_dir": tmp_path / "inbox",
            "policy_version": POLICY,
            "worker_threads": 1,
        }
    )
    try:
        yield built
    finally:
        built.close()


@pytest.fixture
def showcase(system, fake: FakeRazorpay) -> TestClient:
    app = build_showcase(
        system,
        shop_tenant_id=SHOP,
        key_id=TEST_KEY_ID,
        key_secret=SECRET,
        base_url=BASE_URL,
        transport=fake.transport(),
    )
    return TestClient(app)


# --- the seam -----------------------------------------------------------------


def test_the_desk_is_at_the_root_and_the_shop_is_under_its_own_prefix(
    showcase: TestClient,
) -> None:
    assert showcase.get("/health").status_code == 200
    assert showcase.get(f"{SHOWCASE_PREFIX}/health").json()["shop"] == SHOP


def test_the_shop_takes_an_order_through_the_mount(
    showcase: TestClient, fake: FakeRazorpay
) -> None:
    opened = showcase.post(
        f"{SHOWCASE_PREFIX}/api/checkout", json={"skus": ["SKU-LAMP-01"]}
    )

    assert opened.status_code == 200, opened.text
    assert opened.json()["order_id"] in fake.orders


def test_a_desk_route_that_needs_a_reviewer_is_still_gated_through_the_mount(
    showcase: TestClient,
) -> None:
    """Mounting must not open a door. The approval page releases refunds."""
    assert showcase.get("/approvals").status_code == 401
    assert showcase.get("/limits").status_code == 401
    assert showcase.get("/me").status_code == 401


def test_the_shop_cannot_reach_the_desks_api_and_the_desk_cannot_reach_the_shops(
    showcase: TestClient,
) -> None:
    """Two apps on one port, not one app with more routes."""
    assert showcase.get(f"{SHOWCASE_PREFIX}/approvals").status_code == 404
    assert showcase.get("/api/catalogue").status_code == 404


# --- what it refuses to be ----------------------------------------------------


def test_a_live_razorpay_key_is_refused_before_the_shop_is_built(system) -> None:
    with pytest.raises(RefusedToShowcase) as refusal:
        build_showcase(
            system, shop_tenant_id=SHOP, key_id=LIVE_KEY_ID, key_secret=SECRET
        )

    assert "live" in str(refusal.value)
    assert SECRET not in str(refusal.value)


def test_no_razorpay_credentials_is_a_refusal_that_names_the_fix(system) -> None:
    with pytest.raises(RefusedToShowcase) as refusal:
        build_showcase(system, shop_tenant_id=SHOP, key_id="", key_secret="")

    assert "RAZORPAY_KEY_ID" in str(refusal.value)


def test_the_shop_and_the_desk_may_not_be_the_same_store(system) -> None:
    """The desk's store is where the evidence lives. A demonstration shop
    writing into it would put visitor traffic beside the frozen hundred."""
    with pytest.raises(RefusedToShowcase) as refusal:
        build_showcase(
            system,
            shop_tenant_id=system.settings.tenant_id,
            key_id=TEST_KEY_ID,
            key_secret=SECRET,
        )

    assert system.settings.tenant_id in str(refusal.value)


def test_it_refuses_to_listen_anywhere_but_this_laptop(
    db: DbConnection, db_url: str, tmp_path: Path
) -> None:
    """The same rule `bootstrap` puts on the desk, for the same reason and
    one more: the shop opens a real sandbox till."""
    a_store(db, SHOP, "test")
    # `StartupRefused` is a `SystemExit`, so it is a `BaseException` and
    # `pytest.raises(Exception)` walks straight past it.
    with pytest.raises(StartupRefused) as refusal:
        build(
            {
                "profile": "local-free",
                "database_url": db_url,
                "investigator": "keyword_rules",
                "tenant_id": TENANT,
                "inbox_dir": tmp_path / "inbox",
                "bind": "0.0.0.0",
            }
        )

    assert "127.0.0.1" in str(refusal.value)


# --- the command that starts it -----------------------------------------------


def test_the_command_the_shop_page_names_exists(capsys: pytest.CaptureFixture) -> None:
    """`shop.html` tells a visitor to run `nivaranam showcase`.

    A page that names a command the CLI does not have is a page that wastes
    somebody's first two minutes. This is the cheapest possible guard against
    the two drifting apart, and it needs no database and no socket: argparse
    prints the help and exits.
    """
    from nivaranam.cli import main

    with pytest.raises(SystemExit) as exit_code:
        main(["showcase", "--help"])

    assert exit_code.value.code == 0
    help_text = capsys.readouterr().out
    assert "--shop-tenant" in help_text
    assert "--port" in help_text

"""Database fixtures.

Every test here runs against a real PostgreSQL 18, never a mock and never
SQLite. The whole point of this layer is row locks, composite foreign keys and
CHECK constraints; a fake that had them would be PostgreSQL.

If the database is not up the db tests skip with a message saying how to start
it, rather than failing and looking like a code fault.

**A different database from the one you develop against.** The tests used to
share `nivaranam` with the CLI, and `db` truncates at setup rather than
teardown -- on purpose, so a failure can be examined -- which means the last
test of a run leaves its rows behind. That is harmless inside a run and not
harmless afterwards: `nivaranam check` reported ``forced behaviour:
t-dev=timeout`` on the development store, a row a gateway contract test had
written, and the next `nivaranam run` parked eleven stages on a gateway that
was pretending to time out. Nothing was wrong with the code and nothing said
so. So tests get `nivaranam_test`, created on first use, and `pytest` can no
longer reach into a database someone is demonstrating.
"""

import os
from collections.abc import Iterator
from datetime import date
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql

from nivaranam.store.db import DbConnection, connect
from nivaranam.store.migrate import apply_pending

#: Not `nivaranam`. Override with NIVARANAM_TEST_DATABASE_URL; deliberately
#: not derived from NIVARANAM_DATABASE_URL, because deriving it would quietly
#: follow that variable back onto the development database the day someone
#: points it somewhere unexpected.
DEFAULT_URL = "postgresql://nivaranam:nivaranam-local-only@127.0.0.1:5433/nivaranam_test"

# The shop tables go first: nothing in `public` points at them, but the
# seeder fills both and a test that left shop rows behind would see the
# previous test's store.
SHOP_TABLES = [
    ("shop", "refunds"),
    ("shop", "shipment_events"),
    ("shop", "payments"),
    ("shop", "order_lines"),
    ("shop", "orders"),
    # The simulator's own records. Leaving these behind made a contract test
    # find a refund a *previous* test had sent, under the same idempotency
    # key, and report it as already settled -- which is exactly the behaviour
    # that test was there to check, so it looked like a code fault.
    ("gateway", "refunds"),
    ("gateway", "behaviour"),
]

TABLES = [
    "refund_line",
    "refund",
    "approval",
    "decision",
    "assessment",
    "case_file",
    "reply",
    "event",
    "ticket_stage",
    "ticket",
    "daily_budget",
    "order_ledger",
    "customer",
    "policy_version",
    "tenant",
]


def database_url() -> str:
    return os.environ.get("NIVARANAM_TEST_DATABASE_URL", DEFAULT_URL)


def _create_database(url: str) -> None:
    """Create the test database if it is not there yet.

    Connects to `postgres` on the same server, because you cannot create a
    database from inside the one you are creating. Autocommit because
    `create database` refuses to run in a transaction.
    """
    parts = urlsplit(url)
    name = parts.path.lstrip("/")
    maintenance = urlunsplit(parts._replace(path="/postgres"))
    with psycopg.connect(maintenance, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("select 1 from pg_database where datname = %s", (name,))
        if cur.fetchone() is None:
            cur.execute(sql.SQL("create database {}").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def db_url() -> str:
    url = database_url()
    try:
        _create_database(url)
        with connect(url) as probe:
            apply_pending(probe)
            probe.commit()
    except psycopg.OperationalError as exc:
        pytest.skip(f"no database at {url}: {exc.__class__.__name__}. Start it with `docker compose up -d db`")
    return url


@pytest.fixture
def db(db_url: str) -> Iterator[DbConnection]:
    """A clean database per test. Truncates rather than re-migrating."""
    conn = connect(db_url)
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL("truncate {} restart identity cascade").format(
                sql.SQL(", ").join(
                    [sql.Identifier(table) for table in TABLES]
                    + [sql.Identifier(*parts) for parts in SHOP_TABLES]
                )
            )
        )
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


# --- seeding -----------------------------------------------------------------

POLICY = "p0-test"
TENANT = "t1"
CUSTOMER = "cust-1"
ORDER = "ORD-1"


def seed_store(
    conn: DbConnection,
    *,
    tenant_id: str = TENANT,
    customer_ref: str = CUSTOMER,
    order_ref: str = ORDER,
    captured_paise: int = 120_000,
    external_refunded_paise: int = 0,
    money_mode: str = "simulated",
) -> None:
    """One store, one customer, one order with money on it."""
    with conn.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s) "
            "on conflict do nothing",
            (tenant_id, "Test Store", money_mode),
        )
        cur.execute(
            "insert into customer (tenant_id, customer_ref) values (%s, %s) on conflict do nothing",
            (tenant_id, customer_ref),
        )
        cur.execute(
            "insert into order_ledger (tenant_id, order_ref, customer_ref, currency, "
            "captured_paise, external_refunded_paise) values (%s, %s, %s, 'INR', %s, %s) "
            "on conflict do nothing",
            (tenant_id, order_ref, customer_ref, captured_paise, external_refunded_paise),
        )
        cur.execute(
            "insert into policy_version (version, auto_refund_ceiling_paise, "
            "unprovable_ceiling_paise, unprovable_daily_store_cap_paise, unprovable_window_days, "
            "damage_claim_window_days, customer_refund_window_days, max_refunds_in_window, "
            "not_delivered_grace_days) "
            "values (%s, 200000, 50000, 500000, 90, 7, 90, 3, 3) on conflict do nothing",
            (POLICY,),
        )
    conn.commit()


def seed_ticket(conn: DbConnection, *, tenant_id: str = TENANT, order_ref: str = ORDER) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "insert into ticket (tenant_id, customer_ref, order_ref, body, source, "
            "data_origin, pipeline_version) "
            "values (%s, %s, %s, 'it never arrived', 'test', 'synthetic', 1) returning id",
            (tenant_id, CUSTOMER, order_ref),
        )
        row = cur.fetchone()
    conn.commit()
    assert row is not None
    return int(row["id"])


def seed_decision(
    conn: DbConnection,
    ticket_id: int,
    *,
    tenant_id: str = TENANT,
    outcome: str = "refund",
    amount_paise: int = 120_000,
    money_mode: str = "simulated",
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
            "money_mode, policy_version, reason) "
            "values (%s, %s, %s, %s, 'INR', %s, %s, 'test') returning id",
            (tenant_id, ticket_id, outcome, amount_paise, money_mode, POLICY),
        )
        row = cur.fetchone()
    conn.commit()
    assert row is not None
    return int(row["id"])


def ledger(conn: DbConnection, *, tenant_id: str = TENANT, order_ref: str = ORDER) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            "select * from order_ledger where tenant_id = %s and order_ref = %s",
            (tenant_id, order_ref),
        )
        row = cur.fetchone()
    assert row is not None
    return dict(row)


def budget_today(conn: DbConnection, *, tenant_id: str = TENANT) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "select unprovable_refunded_paise from daily_budget where tenant_id = %s and day = %s",
            (tenant_id, date.today()),
        )
        row = cur.fetchone()
    return int(row["unprovable_refunded_paise"]) if row else 0

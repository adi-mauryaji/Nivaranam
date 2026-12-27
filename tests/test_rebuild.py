"""`nivaranam rebuild` and `--check`.

Two of the three counters guard money, so a disagreement between a counter and
the rows it came from is not cosmetic: it means the number that decides
whether a refund fits no longer matches the refunds that exist.
"""

import psycopg
import pytest

from nivaranam.store.db import DbConnection

from nivaranam.store.migrate import MigrationDrift, apply_pending, discover
from nivaranam.store.rebuild import rebuild
from tests.conftest import (
    CUSTOMER,
    ORDER,
    TENANT,
    budget_today,
    ledger,
    seed_decision,
    seed_store,
    seed_ticket,
)
from nivaranam.store.refunds import RefundLine, reserve_refund

pytestmark = pytest.mark.db


def a_reserved_refund(conn: DbConnection, amount_paise: int, *, unprovable: bool = False, key: str = "k", line_id: str = "L1") -> None:
    ticket_id = seed_ticket(conn)
    decision_id = seed_decision(conn, ticket_id, amount_paise=amount_paise)
    reserve_refund(
        conn,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=decision_id,
        amount_paise=amount_paise,
        currency="INR",
        money_mode="simulated",
        lines=(RefundLine(line_id=line_id, amount_paise=amount_paise),),
        idempotency_key=key,
        unprovable=unprovable,
    )
    conn.commit()


def test_a_clean_database_agrees(db: DbConnection) -> None:
    seed_store(db)
    a_reserved_refund(db, 10_000)

    report = rebuild(db, check_only=True)

    assert report.agrees, [str(d) for d in report.disagreements]


def test_check_finds_a_tampered_ledger_and_changes_nothing(db: DbConnection) -> None:
    seed_store(db)
    a_reserved_refund(db, 10_000)

    with db.cursor() as cur:
        cur.execute(
            "update order_ledger set refunded_paise = 0 where tenant_id = %s and order_ref = %s",
            (TENANT, ORDER),
        )
    db.commit()

    report = rebuild(db, check_only=True)

    assert not report.agrees
    assert any(d.counter == "order_ledger.refunded_paise" for d in report.disagreements)
    assert report.repaired == 0
    # --check must not have written anything.
    assert ledger(db)["refunded_paise"] == 0


def test_rebuild_repairs_the_ledger_from_refund_rows(db: DbConnection) -> None:
    seed_store(db)
    a_reserved_refund(db, 10_000)

    with db.cursor() as cur:
        cur.execute(
            "update order_ledger set refunded_paise = 0 where tenant_id = %s and order_ref = %s",
            (TENANT, ORDER),
        )
    db.commit()

    report = rebuild(db)

    assert report.repaired == 1
    assert ledger(db)["refunded_paise"] == 10_000
    assert rebuild(db, check_only=True).agrees


def test_a_failed_refund_releases_its_reservation(db: DbConnection) -> None:
    """Only a definite `failed` stops counting. `unknown` money stays spent."""
    seed_store(db)
    a_reserved_refund(db, 10_000)

    with db.cursor() as cur:
        cur.execute("update refund set state = 'failed'")
    db.commit()

    rebuild(db)

    assert ledger(db)["refunded_paise"] == 0


def test_an_unknown_refund_still_counts_as_spent(db: DbConnection) -> None:
    seed_store(db)
    a_reserved_refund(db, 10_000)

    with db.cursor() as cur:
        cur.execute("update refund set state = 'unknown'")
    db.commit()

    rebuild(db)

    assert ledger(db)["refunded_paise"] == 10_000


def test_the_unprovable_budget_is_rebuilt_from_refund_rows(db: DbConnection) -> None:
    seed_store(db)
    a_reserved_refund(db, 20_000, unprovable=True, key="u1", line_id="L1")
    a_reserved_refund(db, 5_000, unprovable=False, key="p1", line_id="L2")

    with db.cursor() as cur:
        cur.execute("update daily_budget set unprovable_refunded_paise = 999")
    db.commit()

    rebuild(db)

    assert budget_today(db) == 20_000


def test_ticket_status_is_derived_from_its_stages(db: DbConnection) -> None:
    seed_store(db)
    ticket_id = seed_ticket(db)

    with db.cursor() as cur:
        for stage, status in [
            ("gather", "done"),
            ("assess", "done"),
            ("decide", "done"),
            ("approve", "pending"),
            ("refund", "pending"),
            ("reply", "pending"),
        ]:
            cur.execute(
                "insert into ticket_stage (tenant_id, ticket_id, stage, status) "
                "values (%s, %s, %s, %s)",
                (TENANT, ticket_id, stage, status),
            )
    db.commit()

    rebuild(db)

    with db.cursor() as cur:
        cur.execute("select status from ticket where id = %s", (ticket_id,))
        row = cur.fetchone()

    assert row is not None and row["status"] == "awaiting_approval"


def test_a_failed_stage_makes_the_ticket_failed(db: DbConnection) -> None:
    seed_store(db)
    ticket_id = seed_ticket(db)

    with db.cursor() as cur:
        cur.execute(
            "insert into ticket_stage (tenant_id, ticket_id, stage, status, error_code) "
            "values (%s, %s, 'gather', 'failed', 'records_unavailable')",
            (TENANT, ticket_id),
        )
    db.commit()

    rebuild(db)

    with db.cursor() as cur:
        cur.execute("select status from ticket where id = %s", (ticket_id,))
        row = cur.fetchone()

    assert row is not None and row["status"] == "failed"


# --- migrations ---------------------------------------------------------------


def test_migrations_are_idempotent(db: DbConnection) -> None:
    assert apply_pending(db) == []


def test_an_edited_migration_is_refused(db: DbConnection, tmp_path) -> None:
    """The schema in front of you must be the schema the file describes."""
    first = discover()[0]
    (tmp_path / first.filename).write_text(first.sql + "\n-- an innocent extra comment\n")

    with pytest.raises(MigrationDrift) as caught:
        apply_pending(db, tmp_path)

    assert first.filename in str(caught.value)


# --- the schema rule the Postgres skill insists on -------------------------------


def test_every_foreign_key_column_leads_an_index(db: DbConnection) -> None:
    """Postgres does not index foreign keys for you.

    An unindexed FK makes joins and cascades scan the whole table. This is the
    skill's own detection query, run against the live schema rather than read
    off the migration file.
    """
    with db.cursor() as cur:
        cur.execute(
            """
            select c.conrelid::regclass::text as table_name, a.attname as fk_column
            from pg_constraint c
            join pg_attribute a
              on a.attrelid = c.conrelid and a.attnum = c.conkey[1]
            where c.contype = 'f'
              and c.connamespace = 'public'::regnamespace
              and not exists (
                select 1 from pg_index i
                where i.indrelid = c.conrelid and i.indkey[0] = a.attnum
              )
            order by 1, 2
            """
        )
        missing = [(r["table_name"], r["fk_column"]) for r in cur.fetchall()]

    assert missing == [], f"foreign key columns with no leading index: {missing}"

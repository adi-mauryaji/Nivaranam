"""The money rules, attacked directly in SQL.

These bypass `nivaranam/policy/` entirely and go at the tables with raw
inserts, which is the point: if the Python layer were the only thing standing
between a bug and a payment, every test in this file would pass.

The blueprint lists the first three as measured on a prototype. Here they are
measured again, on PostgreSQL 18.7, against the schema that ships.
"""

import psycopg
import pytest

from nivaranam.store.db import DbConnection

from tests.conftest import POLICY, TENANT, seed_decision, seed_store, seed_ticket

pytestmark = pytest.mark.db

OTHER_TENANT = "t2"


def insert_refund(
    conn: DbConnection,
    *,
    decision_id: int,
    amount_paise: int,
    tenant_id: str = TENANT,
    order_ref: str = "ORD-1",
    decision_outcome: str = "refund",
    idempotency_key: str = "k",
    line_id: str | None = None,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "insert into refund (tenant_id, order_ref, decision_id, decision_outcome, "
            "amount_paise, currency, money_mode, state, idempotency_key) "
            "values (%s, %s, %s, %s, %s, 'INR', 'simulated', 'reserved', %s) returning id",
            (tenant_id, order_ref, decision_id, decision_outcome, amount_paise, idempotency_key),
        )
        row = cur.fetchone()
        assert row is not None
        refund_id = int(row["id"])

        if line_id is not None:
            cur.execute(
                "insert into refund_line (tenant_id, refund_id, order_ref, line_id, amount_paise) "
                "values (%s, %s, %s, %s, %s)",
                (tenant_id, refund_id, order_ref, line_id, amount_paise),
            )
    return refund_id


# --- the blueprint's three attacks -------------------------------------------


def test_a_refund_whose_amount_differs_from_its_decision_is_rejected(
    db: DbConnection,
) -> None:
    seed_store(db)
    ticket_id = seed_ticket(db)
    decision_id = seed_decision(db, ticket_id, amount_paise=120_000)

    with pytest.raises(psycopg.errors.ForeignKeyViolation) as caught:
        insert_refund(db, decision_id=decision_id, amount_paise=119_999)

    assert caught.value.diag.constraint_name == "refund_matches_its_decision"


def test_a_refund_pointing_at_a_deny_decision_is_rejected(db: DbConnection) -> None:
    seed_store(db)
    ticket_id = seed_ticket(db)
    denied = seed_decision(db, ticket_id, outcome="deny", amount_paise=0)

    # The decision row itself cannot even name money, so the attack has to
    # claim an amount the decision does not have.
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as caught:
        insert_refund(db, decision_id=denied, amount_paise=120_000)

    assert caught.value.diag.constraint_name == "refund_matches_its_decision"


def test_a_second_refund_for_one_decision_is_rejected(db: DbConnection) -> None:
    seed_store(db)
    ticket_id = seed_ticket(db)
    decision_id = seed_decision(db, ticket_id, amount_paise=120_000)

    insert_refund(db, decision_id=decision_id, amount_paise=120_000, idempotency_key="first")
    db.commit()

    with pytest.raises(psycopg.errors.UniqueViolation) as caught:
        insert_refund(db, decision_id=decision_id, amount_paise=120_000, idempotency_key="second")

    assert caught.value.diag.constraint_name == "refund_one_per_decision"


# --- the rest of H4 and H5 ----------------------------------------------------


def test_one_order_line_can_be_refunded_once_ever(db: DbConnection) -> None:
    """H4's strong half: across every refund and every decision, not just one."""
    seed_store(db, captured_paise=500_000)
    ticket_id = seed_ticket(db)
    first = seed_decision(db, ticket_id, amount_paise=1_000)
    second = seed_decision(db, ticket_id, amount_paise=1_000)

    insert_refund(db, decision_id=first, amount_paise=1_000, idempotency_key="a", line_id="L1")
    db.commit()

    with pytest.raises(psycopg.errors.UniqueViolation) as caught:
        insert_refund(db, decision_id=second, amount_paise=1_000, idempotency_key="b", line_id="L1")

    assert caught.value.diag.constraint_name == "refund_line_once_per_order"


def test_a_non_refund_decision_cannot_name_an_amount(db: DbConnection) -> None:
    """H5 in the decision table, before any refund row exists."""
    seed_store(db)
    ticket_id = seed_ticket(db)

    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with db.cursor() as cur:
            cur.execute(
                "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
                "money_mode, policy_version, reason) "
                "values (%s, %s, 'deny', 50000, 'INR', 'simulated', %s, 'attack')",
                (TENANT, ticket_id, POLICY),
            )

    assert caught.value.diag.constraint_name == "decision_only_refund_carries_money"


def test_a_refund_decision_must_name_a_positive_amount(db: DbConnection) -> None:
    seed_store(db)
    ticket_id = seed_ticket(db)

    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with db.cursor() as cur:
            cur.execute(
                "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
                "money_mode, policy_version, reason) "
                "values (%s, %s, 'refund', 0, 'INR', 'simulated', %s, 'attack')",
                (TENANT, ticket_id, POLICY),
            )

    assert caught.value.diag.constraint_name == "decision_refund_names_an_amount"


def test_the_ledger_refuses_to_go_over_the_capture(db: DbConnection) -> None:
    """H3's database half, reached by writing the counter directly."""
    seed_store(db, captured_paise=120_000)

    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with db.cursor() as cur:
            cur.execute(
                "update order_ledger set refunded_paise = 120001 "
                "where tenant_id = %s and order_ref = 'ORD-1'",
                (TENANT,),
            )

    assert caught.value.diag.constraint_name == "order_ledger_never_over_refunded"


# --- the keys that cannot be added later ---------------------------------------


def test_policy_version_rows_cannot_be_edited(db: DbConnection) -> None:
    """An old decision has to stay explainable, so the numbers it used are frozen."""
    seed_store(db)

    with pytest.raises(psycopg.errors.RestrictViolation):
        with db.cursor() as cur:
            cur.execute(
                "update policy_version set auto_refund_ceiling_paise = 999999 where version = %s",
                (POLICY,),
            )
    db.rollback()

    with pytest.raises(psycopg.errors.RestrictViolation):
        with db.cursor() as cur:
            cur.execute("delete from policy_version where version = %s", (POLICY,))


def test_a_repeated_external_id_cannot_make_a_second_ticket(db: DbConnection) -> None:
    seed_store(db)

    def insert(external_id: str) -> None:
        with db.cursor() as cur:
            cur.execute(
                "insert into ticket (tenant_id, external_id, customer_ref, order_ref, body, "
                "source, data_origin, pipeline_version) "
                "values (%s, %s, 'cust-1', 'ORD-1', 'hi', 'email', 'synthetic', 1)",
                (TENANT, external_id),
            )

    insert("msg-1")
    db.commit()

    with pytest.raises(psycopg.errors.UniqueViolation) as caught:
        insert("msg-1")

    assert caught.value.diag.constraint_name == "ticket_external_id_key"


def test_tickets_without_an_external_id_are_not_treated_as_duplicates(
    db: DbConnection,
) -> None:
    """Several NULLs are distinct in a unique index, which is what we want."""
    seed_store(db)
    seed_ticket(db)
    seed_ticket(db)

    with db.cursor() as cur:
        cur.execute("select count(*) as n from ticket where external_id is null")
        row = cur.fetchone()

    assert row is not None and row["n"] == 2


def test_a_refund_cannot_reach_across_stores(db: DbConnection) -> None:
    """Every foreign key carries tenant_id, so store A cannot touch store B's order."""
    seed_store(db)
    seed_store(db, tenant_id=OTHER_TENANT, customer_ref="cust-9", order_ref="ORD-9")
    ticket_id = seed_ticket(db)
    decision_id = seed_decision(db, ticket_id, amount_paise=120_000)

    # Store A's decision, pointed at store B's order.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        insert_refund(db, decision_id=decision_id, amount_paise=120_000, order_ref="ORD-9")


def test_a_ticket_cannot_name_another_stores_customer(db: DbConnection) -> None:
    seed_store(db)
    seed_store(db, tenant_id=OTHER_TENANT, customer_ref="cust-9", order_ref="ORD-9")

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with db.cursor() as cur:
            cur.execute(
                "insert into ticket (tenant_id, customer_ref, order_ref, body, source, "
                "data_origin, pipeline_version) "
                "values (%s, 'cust-9', 'ORD-1', 'hi', 'email', 'synthetic', 1)",
                (TENANT,),
            )


def test_money_mode_cannot_be_an_invented_value(db: DbConnection) -> None:
    """Afterwards nobody can tell a pretend refund from a real one."""
    seed_store(db)
    ticket_id = seed_ticket(db)

    with pytest.raises(psycopg.errors.CheckViolation):
        with db.cursor() as cur:
            cur.execute(
                "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
                "money_mode, policy_version, reason) "
                "values (%s, %s, 'refund', 1, 'INR', 'pretend', %s, 'attack')",
                (TENANT, ticket_id, POLICY),
            )

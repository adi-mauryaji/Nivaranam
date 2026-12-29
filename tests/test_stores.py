"""Registering a store that the seeder is not allowed to invent.

`seed.py` refuses any tenant whose money is not `simulated`, which is the
right refusal and left a hole behind it: until `store/stores.py` there was no
way to create a store at all. `nivaranam import` writes into `shop` and
nothing else, so a seller's orders went into a database that had never heard
of their store, and the failure arrived one step later, as a foreign key
violation on their first ticket.

Phase 3 is where that mattered: a Razorpay sandbox store holds real payment
ids and moves test money, so it cannot be seeded.
"""

import psycopg
import pytest

from nivaranam.store import tickets as queue
from nivaranam.store.db import DbConnection
from nivaranam.store.stores import RefusedToRegister, register

TENANT = "t-sandbox-test"

#: The limits a brand new store starts with. The command reads these off
#: `PolicyLimits`; a test that imported `policy/` to rebuild the dict would be
#: asserting that two copies of the same numbers match.
POLICY = {
    "version": "p0-store-test",
    "currency": "INR",
    "auto_refund_ceiling_paise": 200_000,
    "unprovable_ceiling_paise": 50_000,
    "unprovable_daily_store_cap_paise": 500_000,
    "unprovable_window_days": 90,
    "damage_claim_window_days": 7,
    "customer_refund_window_days": 90,
    "max_refunds_in_window": 3,
    "not_delivered_grace_days": 3,
}


def _policy(**changes: object) -> dict[str, object]:
    return {**POLICY, **changes}


@pytest.mark.db
def test_a_store_and_its_limits_are_written_once_and_confirmed_after(
    db: DbConnection,
) -> None:
    first = register(
        db, tenant_id=TENANT, name="Sandbox Store", money_mode="test", policy=_policy()
    )
    db.commit()

    assert first.created is True
    assert first.money_mode == "test"
    assert first.policy_version == "p0-store-test"

    with db.cursor() as cur:
        cur.execute("select name, money_mode from tenant where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
        cur.execute(
            "select auto_refund_ceiling_paise as c from policy_version where version = %s",
            ("p0-store-test",),
        )
        limits = cur.fetchone()
    assert row is not None and row["money_mode"] == "test"
    assert limits is not None and limits["c"] == 200_000

    # Run it again: a command an operator reaches for twice must not be a
    # command that fails the second time.
    again = register(
        db, tenant_id=TENANT, name="Sandbox Store", money_mode="test", policy=_policy()
    )
    db.commit()
    assert again.created is False
    assert again.money_mode == "test"


@pytest.mark.db
def test_a_store_that_exists_cannot_change_what_kind_of_money_it_moves(
    db: DbConnection,
) -> None:
    """The one field whose quiet change turns pretend refunds into real ones."""
    register(
        db, tenant_id=TENANT, name="Sandbox Store", money_mode="simulated", policy=_policy()
    )
    db.commit()

    with pytest.raises(RefusedToRegister) as raised:
        register(
            db, tenant_id=TENANT, name="Sandbox Store", money_mode="test", policy=_policy()
        )
    message = str(raised.value)
    assert "already exists with money_mode 'simulated'" in message
    assert "refused" in message

    db.rollback()
    with db.cursor() as cur:
        cur.execute("select money_mode from tenant where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and row["money_mode"] == "simulated", "the store was changed anyway"


@pytest.mark.db
def test_a_live_store_is_not_something_a_command_line_may_create(db: DbConnection) -> None:
    """`live` means a real customer's money. It needs more than a flag."""
    with pytest.raises(RefusedToRegister) as raised:
        register(
            db, tenant_id=TENANT, name="Live Store", money_mode="live", policy=_policy()
        )
    message = str(raised.value)
    assert "row-level security" in message and "login" in message

    with db.cursor() as cur:
        cur.execute("select count(*) as n from tenant where tenant_id = %s", (TENANT,))
        row = cur.fetchone()
    assert row is not None and row["n"] == 0


@pytest.mark.db
def test_an_unknown_money_mode_is_refused_rather_than_guessed(db: DbConnection) -> None:
    with pytest.raises(RefusedToRegister) as raised:
        register(
            db, tenant_id=TENANT, name="Sandbox", money_mode="sandbox", policy=_policy()
        )
    assert "'sandbox' is not one of" in str(raised.value)


@pytest.mark.db
def test_reusing_a_policy_version_with_different_limits_is_refused(db: DbConnection) -> None:
    """The row is append-only, so the alternative to refusing is judging a
    store's refunds against limits nobody wrote for it."""
    register(db, tenant_id=TENANT, name="Sandbox", money_mode="test", policy=_policy())
    db.commit()

    with pytest.raises(RefusedToRegister) as raised:
        register(
            db,
            tenant_id="t-another-store",
            name="Another",
            money_mode="test",
            policy=_policy(auto_refund_ceiling_paise=999_999),
        )
    message = str(raised.value)
    assert "already exists with different limits" in message
    assert "auto_refund_ceiling_paise" in message


@pytest.mark.db
def test_a_ticket_for_an_unregistered_store_is_refused_by_the_database(
    db: DbConnection,
) -> None:
    """The failure this module exists to move earlier.

    Imported orders land in `shop`, which has no opinion about stores, so
    before `register` existed the first thing to notice an unknown store was
    the tenant foreign key -- one step after the operator thought they were
    done.
    """
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        queue.intake(
            db,
            tenant_id=TENANT,
            customer_ref="cust-nobody",
            order_ref="NIV-SB-01",
            subject="Order nahi aaya",
            body="Paise wapas kar dijiye.",
            source="test",
            data_origin="synthetic",
        )
    db.rollback()

    register(db, tenant_id=TENANT, name="Sandbox", money_mode="test", policy=_policy())
    db.commit()

    ticket, created = queue.intake(
        db,
        tenant_id=TENANT,
        customer_ref="cust-nobody",
        order_ref="NIV-SB-01",
        subject="Order nahi aaya",
        body="Paise wapas kar dijiye.",
        source="test",
        data_origin="synthetic",
    )
    db.commit()
    assert created is True and ticket.tenant_id == TENANT

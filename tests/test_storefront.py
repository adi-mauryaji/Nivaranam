"""The pretend shop, and the four promises it has to keep.

The tests that matter here are not about arithmetic. They are about the lines
that stop generated traffic from being mistaken for evidence: that it cannot
move M14, cannot be booked against money that is not pretend, cannot double a
queue by being run twice, and cannot be reached from inside the system. The
last of those is enforced by `test_imports.py` through omission -- no package
lists `storefront` -- and the rest are here.

There is also one plain integration test. The storefront writes `shop.*` and
`seeded_postgres` reads it; two halves of the same table written by different
authors drift, so one test books an order and reads it back through the port.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.store.db import DbConnection
from nivaranam.storefront import RefusedToSimulate, run
from nivaranam.storefront.catalogue import CATALOGUE
from nivaranam.storefront.shop import Outcome, book
from tests.conftest import POLICY

SHOP = "t-shop-test"
NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def register(conn: DbConnection, *, money_mode: str = "simulated") -> None:
    """A store the storefront is allowed to trade in."""
    with conn.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s) "
            "on conflict (tenant_id) do update set money_mode = excluded.money_mode",
            (SHOP, "Pretend Store", money_mode),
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


def tickets_of(conn: DbConnection) -> list[dict[str, object]]:
    with conn.cursor() as cur:
        cur.execute(
            "select source, data_origin, order_ref, customer_ref, body from ticket "
            "where tenant_id = %s order by id",
            (SHOP,),
        )
        return [dict(row) for row in cur.fetchall()]


# --- the refusals -----------------------------------------------------------


def test_it_will_not_invent_a_store(db: DbConnection) -> None:
    """ADR-070's refusal, kept: registering a store is a separate decision."""
    with pytest.raises(RefusedToSimulate, match="not a registered store"):
        run(db, tenant_id=SHOP, orders=4, complaints=2, now=NOW)


@pytest.mark.parametrize("money_mode", ["test", "live"])
def test_it_will_not_trade_where_the_money_is_not_pretend(
    db: DbConnection, money_mode: str
) -> None:
    """A generated payment against test money is a payment a gateway disputes."""
    with db.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s)",
            (SHOP, "Pretend Store", money_mode),
        )
    db.commit()

    with pytest.raises(RefusedToSimulate, match="only safe where the money is simulated"):
        run(db, tenant_id=SHOP, orders=4, complaints=2, now=NOW)


def test_more_complaints_than_orders_is_refused(db: DbConnection) -> None:
    register(db)
    with pytest.raises(RefusedToSimulate, match="every order would need more than one"):
        run(db, tenant_id=SHOP, orders=3, complaints=5, now=NOW)


# --- the promises -----------------------------------------------------------


def test_every_ticket_is_synthetic_so_m14_cannot_move(db: DbConnection) -> None:
    """The one column this module is not allowed to write is `real`.

    M14 counts live stores and `real` tickets. If generated traffic could
    write that value, a demonstration would raise the project's last unmet
    metric, and the metric would then mean nothing.
    """
    register(db)
    run(db, tenant_id=SHOP, orders=30, complaints=14, seed=3, now=NOW)
    db.commit()

    origins = {str(row["data_origin"]) for row in tickets_of(db)}
    assert origins == {"synthetic"}

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from ticket where tenant_id = %s and data_origin = 'real'",
            (SHOP,),
        )
        row = cur.fetchone()
    assert row is not None
    assert row["n"] == 0


def test_the_traffic_says_where_it_came_from(db: DbConnection) -> None:
    """`source` separates this from seeded and imported work in any report."""
    register(db)
    run(db, tenant_id=SHOP, orders=10, complaints=5, seed=4, now=NOW)
    db.commit()

    assert {str(row["source"]) for row in tickets_of(db)} == {"storefront"}


def test_the_same_seed_is_the_same_shop(db: DbConnection) -> None:
    """A demonstration gets run twice. The second run must add nothing."""
    register(db)
    first = run(db, tenant_id=SHOP, orders=20, complaints=8, seed=7, now=NOW)
    db.commit()
    second = run(db, tenant_id=SHOP, orders=20, complaints=8, seed=7, now=NOW)
    db.commit()

    assert first.orders_booked == 20
    assert first.tickets_raised == 8
    assert second.tickets_raised == 0
    assert second.tickets_existing == 8
    assert len(tickets_of(db)) == 8


def test_a_different_seed_is_a_different_shop(db: DbConnection) -> None:
    register(db)
    run(db, tenant_id=SHOP, orders=12, complaints=5, seed=1, now=NOW)
    run(db, tenant_id=SHOP, orders=12, complaints=5, seed=2, now=NOW)
    db.commit()

    assert len(tickets_of(db)) == 10


def test_every_ticket_can_be_worked(db: DbConnection) -> None:
    """Intake owes each ticket its six stages, or the worker never sees it."""
    register(db)
    run(db, tenant_id=SHOP, orders=12, complaints=6, seed=5, now=NOW)
    db.commit()

    with db.cursor() as cur:
        cur.execute(
            "select t.id, count(s.id) as stages from ticket t "
            "join ticket_stage s on s.tenant_id = t.tenant_id and s.ticket_id = t.id "
            "where t.tenant_id = %s group by t.id",
            (SHOP,),
        )
        rows = cur.fetchall()

    assert len(rows) == 6
    assert {int(row["stages"]) for row in rows} == {6}


# --- the records ------------------------------------------------------------


def test_a_booked_order_reads_back_through_the_port(db: DbConnection, db_url: str) -> None:
    """What the shop writes, the records adapter has to be able to read.

    The two sides of `shop.*` have different authors. This is the test that
    notices when one of them changes a column.
    """
    register(db)
    item = CATALOGUE[8]
    booked = book(
        db,
        tenant_id=SHOP,
        order_ref="ORD-SF-READBACK",
        customer_ref="cust-sf-01",
        items=(item,),
        placed_at=NOW - timedelta(days=6),
        outcome="delivered",
    )
    db.commit()

    records = SeededPostgresRecords(db_url)
    records.start()
    try:
        order = records.get_order(SHOP, "ORD-SF-READBACK")
        events = records.get_shipment_events(SHOP, "ORD-SF-READBACK")
    finally:
        records.close()

    assert order is not None
    assert order.status == "delivered"
    assert order.customer_ref == "cust-sf-01"
    assert [line.amount_paise for line in order.lines] == [item.amount_paise]
    assert sum(payment.amount_paise for payment in order.payments) == booked.total_paise
    assert [event.kind for event in events] == [
        "dispatched",
        "out_for_delivery",
        "delivered",
    ]


@pytest.mark.parametrize(
    ("outcome", "status", "has_delivery"),
    [
        ("delivered", "delivered", True),
        ("in_transit", "in_transit", False),
        ("dispatched", "dispatched", False),
        ("cancelled", "cancelled", False),
        ("returned", "returned", True),
    ],
)
def test_the_status_agrees_with_the_events(
    db: DbConnection, outcome: Outcome, status: str, has_delivery: bool
) -> None:
    """An order whose status and courier events disagree could not have happened.

    H3's capture window and `s3_damage_claim_in_time` both read the delivery
    event, so a `delivered` order with no such event is a record that makes
    the rules answer a question about a shipment nobody made.
    """
    register(db)
    booked = book(
        db,
        tenant_id=SHOP,
        order_ref=f"ORD-SF-{outcome.upper()}",
        customer_ref="cust-sf-01",
        items=(CATALOGUE[2],),
        placed_at=NOW - timedelta(days=12),
        outcome=outcome,
    )
    db.commit()

    assert booked.status == status
    assert (booked.delivered_at is not None) is has_delivery

    with db.cursor() as cur:
        cur.execute(
            "select cancelled_before_dispatch from shop.orders "
            "where tenant_id = %s and order_ref = %s",
            (SHOP, booked.order_ref),
        )
        row = cur.fetchone()
    assert row is not None
    assert bool(row["cancelled_before_dispatch"]) is (outcome == "cancelled")


def test_money_is_captured_even_when_the_order_was_cancelled(db: DbConnection) -> None:
    """Otherwise `cancelled_not_refunded` is a claim no order can support."""
    register(db)
    booked = book(
        db,
        tenant_id=SHOP,
        order_ref="ORD-SF-CANCEL-PAY",
        customer_ref="cust-sf-02",
        items=(CATALOGUE[5],),
        placed_at=NOW - timedelta(days=9),
        outcome="cancelled",
    )
    db.commit()

    with db.cursor() as cur:
        cur.execute(
            "select amount_paise, captured from shop.payments "
            "where tenant_id = %s and order_ref = %s",
            (SHOP, booked.order_ref),
        )
        row = cur.fetchone()

    assert row is not None
    assert bool(row["captured"]) is True
    assert int(row["amount_paise"]) == booked.total_paise


# --- what the queue looks like ----------------------------------------------


def test_both_true_and_false_claims_are_produced(db: DbConnection) -> None:
    """A demonstration where every claim is honest shows half the system.

    Refusing is the other half, and it needs claims the records contradict.
    """
    register(db)
    report = run(db, tenant_id=SHOP, orders=60, complaints=40, seed=11, now=NOW)
    db.commit()

    assert report.supported > 0
    assert report.contradicted > 0
    assert report.supported + report.contradicted == report.tickets_raised


def test_the_report_counts_what_it_wrote(db: DbConnection) -> None:
    register(db)
    report = run(db, tenant_id=SHOP, orders=25, complaints=10, seed=13, now=NOW)
    db.commit()

    assert sum(report.by_outcome.values()) == report.orders_booked == 25
    assert sum(report.by_claim.values()) == report.tickets_raised == 10
    assert report.value_booked_paise > 0
    assert any("M14 is unchanged" in line for line in report.lines())


def test_every_complaint_names_its_own_order(db: DbConnection) -> None:
    """A ticket pointing at somebody else's order is not a realistic mistake.

    It is a generator bug, and it would make H1 look like it was doing
    something when it was only catching our own crossed wires.
    """
    register(db)
    run(db, tenant_id=SHOP, orders=30, complaints=15, seed=17, now=NOW)
    db.commit()

    for row in tickets_of(db):
        order_ref = str(row["order_ref"])
        assert order_ref in str(row["body"])

        with db.cursor() as cur:
            cur.execute(
                "select customer_ref from shop.orders where tenant_id = %s and order_ref = %s",
                (SHOP, order_ref),
            )
            order = cur.fetchone()
        assert order is not None
        assert str(order["customer_ref"]) == str(row["customer_ref"])

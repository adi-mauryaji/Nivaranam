"""The CSV import half of build step 8.

A seller's export becomes the store's own records. What is tested here is
mostly what the importer **refuses**, because the failure that matters is not
a crash: it is a file that imports cleanly and leaves the store saying
something slightly untrue about money.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import LiteralString

import pytest

from nivaranam.store.db import DbConnection
from nivaranam.store.import_csv import (
    SHAPES,
    RefusedToImport,
    header_of,
    import_files,
    import_text,
    shape_of,
)
from nivaranam.store.refunds import RefundLine, Reservation, reserve_refund
from tests.conftest import CUSTOMER, ORDER, TENANT, seed_decision, seed_store, seed_ticket

pytestmark = pytest.mark.db


ORDERS_CSV = """order_ref,customer_ref,placed_at,status,promised_delivery_at
ORD-900,cust-9,2026-12-01T10:00:00+05:30,dispatched,2026-12-05T10:00:00+05:30
ORD-901,cust-9,2026-12-02T10:00:00+05:30,delivered,
"""

LINES_CSV = """order_ref,line_id,description,amount_paise
ORD-900,L1,Brass table lamp,119900
ORD-900,L2,LED bulb pack of 4,39900
ORD-901,L1,Cotton bedsheet,89900
"""

PAYMENTS_CSV = """order_ref,payment_ref,amount_paise,captured_at
ORD-900,pay-900,159800,2026-12-01T10:05:00+05:30
ORD-901,pay-901,89900,2026-12-02T10:05:00+05:30
"""

EVENTS_CSV = """order_ref,event_ref,kind,occurred_at
ORD-900,ev-1,dispatched,2026-12-02T09:00:00+05:30
ORD-901,ev-2,delivered,2026-12-04T09:00:00+05:30
"""


def write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def rows(conn: DbConnection, sql: LiteralString, *args: object) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return [dict(row) for row in cur.fetchall()]


# --- which file is this -------------------------------------------------------


def test_the_header_says_which_table_not_the_filename() -> None:
    """A seller's export is called Sheet1.csv. The header is the only honest clue."""
    assert shape_of(["order_ref", "customer_ref", "placed_at", "status"]).name == "orders"
    assert shape_of(["order_ref", "line_id", "description", "amount_paise"]).name == "order_lines"
    assert shape_of(["order_ref", "payment_ref", "amount_paise"]).name == "payments"
    assert shape_of(["order_ref", "event_ref", "kind", "occurred_at"]).name == "shipment_events"
    assert shape_of(["order_ref", "refund_ref", "amount_paise", "refunded_at"]).name == (
        "store_refunds"
    )


def test_an_unrecognised_header_is_refused_and_all_five_layouts_are_named() -> None:
    """A refusal that does not say what was expected makes the seller guess."""
    with pytest.raises(RefusedToImport) as caught:
        shape_of(["Name", "Email", "Lineitem price"])

    message = str(caught.value)
    for shape in SHAPES:
        assert shape.name in message, f"{shape.name} was not offered"
    assert "Name" in message, "the refusal does not say what it was given"


def test_no_two_layouts_can_match_the_same_header() -> None:
    """Otherwise `shape_of` would write a file into whichever table it tried first.

    Checked structurally rather than by example: every layout's required
    columns are offered to every other layout, and only its own may accept
    them. This is the property that makes matching on the header safe at all.
    """
    for shape in SHAPES:
        matched = [
            other.name
            for other in SHAPES
            if set(other.required) <= set(shape.required)
            and set(shape.required) <= set(other.columns)
        ]
        assert matched == [shape.name], f"{shape.name}'s columns also match {matched}"


def test_a_repeated_column_is_refused_rather_than_silently_halved() -> None:
    """`csv.DictReader` keeps the last of two columns with one name."""
    with pytest.raises(RefusedToImport, match="repeats amount_paise"):
        shape_of(["order_ref", "line_id", "description", "amount_paise", "amount_paise"])


def test_an_empty_file_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(RefusedToImport, match="no header row"):
        header_of(write(tmp_path, "empty.csv", ""))


# --- what the rows have to be -------------------------------------------------


def test_rupees_with_a_decimal_point_are_refused_not_rounded(
    db: DbConnection, tmp_path: Path
) -> None:
    """The hundredfold error, which is the whole reason money is an integer here.

    A spreadsheet writes 1199.00 for a lamp. Read as paise that is Rs 11.99;
    rounded to 1199 paise it is the same mistake with a tidier look. Either
    way H3 would cap refunds at a hundredth of what was captured, and the
    seller would be told their own records say the order was barely paid for.
    """
    seed_store(db)
    bad = write(
        tmp_path,
        "lines.csv",
        "order_ref,line_id,description,amount_paise\nORD-900,L1,Lamp,1199.00\n",
    )

    with pytest.raises(RefusedToImport) as caught:
        import_files(db, TENANT, [bad])

    assert "whole paise" in str(caught.value)
    assert "49900" in str(caught.value), "the refusal does not show the right form"


def test_a_shipment_kind_the_schema_refuses_is_named_before_the_constraint_sees_it(
    db: DbConnection, tmp_path: Path
) -> None:
    seed_store(db)
    bad = write(
        tmp_path,
        "events.csv",
        "order_ref,event_ref,kind,occurred_at\nORD-900,ev-1,lost_in_transit,2026-12-02\n",
    )

    with pytest.raises(RefusedToImport) as caught:
        import_files(db, TENANT, [bad])

    assert "out_for_delivery" in str(caught.value), "the four valid kinds were not named"


def test_a_date_that_is_not_a_date_names_the_row_a_person_would_count(
    db: DbConnection, tmp_path: Path
) -> None:
    """Row 1 is the header, so the first record is row 2 -- as the seller sees it."""
    seed_store(db)
    bad = write(
        tmp_path,
        "orders.csv",
        "order_ref,customer_ref,placed_at,status\n"
        "ORD-900,cust-9,2026-12-01,dispatched\n"
        "ORD-901,cust-9,01/12/2026,delivered\n",
    )

    with pytest.raises(RefusedToImport, match="row 3"):
        import_files(db, TENANT, [bad])


def test_a_trailing_blank_line_is_not_a_row(db: DbConnection, tmp_path: Path) -> None:
    """Every spreadsheet leaves one behind, and it is not a missing order."""
    seed_store(db)
    path = write(tmp_path, "orders.csv", ORDERS_CSV + "\n,,,,\n")

    report = import_files(db, TENANT, [path])
    db.commit()

    assert report.written == 2


# --- all of it or none of it --------------------------------------------------


def test_a_bad_row_in_the_last_file_leaves_the_store_exactly_as_it_was(
    db: DbConnection, tmp_path: Path
) -> None:
    """A half-imported store is worse than no import.

    An order whose lines arrived but whose payments did not reads to H3 like
    an order that was never paid for, and the policy would deny a refund the
    seller is owed -- citing the seller's own records.
    """
    seed_store(db)
    good = write(tmp_path, "orders.csv", ORDERS_CSV)
    bad = write(
        tmp_path,
        "payments.csv",
        "order_ref,payment_ref,amount_paise\nORD-900,pay-900,0\n",
    )

    with pytest.raises(RefusedToImport):
        import_files(db, TENANT, [good, bad])
    db.rollback()

    assert rows(db, "select order_ref from shop.orders where tenant_id = %s", TENANT) == []


def test_the_files_may_arrive_in_any_order(db: DbConnection, tmp_path: Path) -> None:
    """A folder lists them alphabetically; that is not the seller's mistake.

    `events.csv` before `orders.csv` would break the foreign key, so the
    importer sorts by layout before writing rather than refusing.
    """
    seed_store(db)
    paths = [
        write(tmp_path, "events.csv", EVENTS_CSV),
        write(tmp_path, "lines.csv", LINES_CSV),
        write(tmp_path, "orders.csv", ORDERS_CSV),
        write(tmp_path, "payments.csv", PAYMENTS_CSV),
    ]

    report = import_files(db, TENANT, paths)
    db.commit()

    assert report.written == 2 + 3 + 2 + 2
    assert report.unknown_orders == []
    assert len(rows(db, "select * from shop.order_lines where tenant_id = %s", TENANT)) == 3


def test_importing_the_same_export_twice_changes_nothing(
    db: DbConnection, tmp_path: Path
) -> None:
    """A seller re-exports after adding one order. The first ninety-nine are not new."""
    seed_store(db)
    paths = [
        write(tmp_path, "orders.csv", ORDERS_CSV),
        write(tmp_path, "lines.csv", LINES_CSV),
    ]

    import_files(db, TENANT, paths)
    db.commit()
    before = rows(db, "select * from shop.order_lines where tenant_id = %s order by 2, 3", TENANT)

    import_files(db, TENANT, paths)
    db.commit()
    after = rows(db, "select * from shop.order_lines where tenant_id = %s order by 2, 3", TENANT)

    assert before == after


# --- the money guard ----------------------------------------------------------


def _pay_a_refund(db: DbConnection) -> None:
    """One real reserved refund against ORD-1, so that order is now protected."""
    seed_store(db, captured_paise=120_000)
    decision_id = seed_decision(db, seed_ticket(db), amount_paise=20_000)
    result = reserve_refund(
        db,
        tenant_id=TENANT,
        order_ref=ORDER,
        customer_ref=CUSTOMER,
        decision_id=decision_id,
        amount_paise=20_000,
        currency="INR",
        money_mode="simulated",
        lines=(RefundLine(line_id="L1", amount_paise=20_000),),
        idempotency_key="key-import-guard",
    )
    db.commit()
    assert result.reservation is Reservation.RESERVED


def test_an_amount_cannot_be_moved_under_a_refund_that_has_already_been_paid(
    db: DbConnection, tmp_path: Path
) -> None:
    """The audit re-checks paid refunds against the records as they stand now.

    So lowering a captured payment after a refund has gone out does not make
    the refund smaller: it makes an already-correct refund look like an H3
    breach, and `nivaranam audit` would report a violation this system never
    committed. Raising it silently grants headroom the store never had.
    """
    _pay_a_refund(db)
    with db.cursor() as cur:
        cur.execute(
            "insert into shop.orders (tenant_id, order_ref, customer_ref, placed_at, status) "
            "values (%s, %s, %s, %s, 'delivered') on conflict do nothing",
            (TENANT, ORDER, CUSTOMER, datetime.now(tz=UTC)),
        )
        cur.execute(
            "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise) "
            "values (%s, %s, 'pay-1', 120000) on conflict do nothing",
            (TENANT, ORDER),
        )
    db.commit()

    lowered = write(
        tmp_path,
        "payments.csv",
        f"order_ref,payment_ref,amount_paise\n{ORDER},pay-1,50000\n",
    )

    with pytest.raises(RefusedToImport) as caught:
        import_files(db, TENANT, [lowered])
    db.rollback()

    message = str(caught.value)
    assert ORDER in message, "the refusal does not say which order"
    assert "already has a refund" in message
    assert "Nothing was imported" in message
    assert rows(db, "select amount_paise from shop.payments where tenant_id = %s", TENANT) == [
        {"amount_paise": 120_000}
    ]


def test_the_same_amount_imported_again_is_not_a_change(
    db: DbConnection, tmp_path: Path
) -> None:
    """A re-export of a refunded order is the ordinary case, not an attack."""
    _pay_a_refund(db)
    with db.cursor() as cur:
        cur.execute(
            "insert into shop.orders (tenant_id, order_ref, customer_ref, placed_at, status) "
            "values (%s, %s, %s, %s, 'delivered') on conflict do nothing",
            (TENANT, ORDER, CUSTOMER, datetime.now(tz=UTC)),
        )
        cur.execute(
            "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise) "
            "values (%s, %s, 'pay-1', 120000) on conflict do nothing",
            (TENANT, ORDER),
        )
    db.commit()

    same = write(
        tmp_path,
        "payments.csv",
        f"order_ref,payment_ref,amount_paise\n{ORDER},pay-1,120000\n",
    )

    assert import_files(db, TENANT, [same]).written == 1
    db.commit()


def test_an_order_with_no_refund_can_still_be_corrected(
    db: DbConnection, tmp_path: Path
) -> None:
    """The guard is about refunded orders only. A typo on an untouched order
    is exactly what a re-import is for."""
    seed_store(db)
    import_files(db, TENANT, [write(tmp_path, "orders.csv", ORDERS_CSV)])
    import_files(db, TENANT, [write(tmp_path, "lines.csv", LINES_CSV)])
    db.commit()

    corrected = write(
        tmp_path,
        "fixed.csv",
        "order_ref,line_id,description,amount_paise\nORD-900,L1,Brass table lamp,129900\n",
    )
    import_files(db, TENANT, [corrected])
    db.commit()

    assert rows(
        db,
        "select amount_paise from shop.order_lines where tenant_id = %s and order_ref = 'ORD-900' "
        "and line_id = 'L1'",
        TENANT,
    ) == [{"amount_paise": 129_900}]


# --- the paste box ------------------------------------------------------------


def test_pasted_text_imports_the_same_way_a_file_does(db: DbConnection) -> None:
    """The desk has no file upload, so paste is the browser's whole path in."""
    seed_store(db)

    report = import_text(db, TENANT, ORDERS_CSV)
    db.commit()

    assert report.written == 2
    assert report.files[0][1] == "orders"
    assert len(rows(db, "select * from shop.orders where tenant_id = %s", TENANT)) == 2


def test_pasting_something_that_is_not_a_csv_is_refused(db: DbConnection) -> None:
    seed_store(db)
    with pytest.raises(RefusedToImport, match="matches none of the five layouts"):
        import_text(db, TENANT, "hello, can I get a refund please")

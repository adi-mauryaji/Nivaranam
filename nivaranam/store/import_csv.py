"""A seller's CSV export, read into the store's own schema.

This is the import half of build step 8. Phase 0 is a decision desk, not an
automatic refunder: a small seller brings their orders in from a CSV file,
pastes a complaint, and gets the verdict, the amount, the rules behind it and
a ready reply (blueprint section 9).

**Five files, not one.** A shop order is one row in `shop.orders`, zero or
more lines, zero or more payments, zero or more shipment events and zero or
more refunds the store made by hand. A single flat CSV can only carry that by
repeating the order's fields on every line row and then guessing which
repeated payment is a duplicate and which is a second charge -- and a wrong
guess there changes what H3 believes was captured. So each file carries one
table, the header says which, and a header that matches none of them is
refused by name.

**Nothing is written to `public`.** Only the `shop` schema, which is what
0002_shop.sql says this schema is for. `order_ledger` -- the money record H3
reads -- is deliberately not touched: `store/case.py` refreshes it from the
store on every gather, so an importer that also wrote it would be a second
writer of the same mirror, disagreeing whenever a seller imported between a
gather and a refund.

**The whole import is one transaction.** A half-imported store is worse than
no import: an order whose lines arrived but whose payments did not looks to
H3 like an order that was never paid for, and the policy would deny a refund
the seller is owed. The caller commits; a refusal leaves nothing behind.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from nivaranam.store.db import DbConnection


class RefusedToImport(Exception):
    """The file is not something this importer will write to a store.

    Separate from a row-level complaint: this is raised before anything is
    written, and the message names what was expected.
    """


#: The shipment event kinds the schema's CHECK constraint allows. Listed here
#: so a bad kind is a refusal naming the four, rather than a constraint
#: violation naming a constraint.
SHIPMENT_KINDS = ("dispatched", "out_for_delivery", "delivered", "return_received")


@dataclass(frozen=True, slots=True)
class Shape:
    """One CSV layout: which table it fills and which columns it must have."""

    name: str
    table: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()

    @property
    def columns(self) -> tuple[str, ...]:
        return self.required + self.optional


#: The five layouts, keyed by name. A file is matched to exactly one of these
#: by its header: every required column present, and no column that belongs to
#: none of them. Two shapes can never match the same header, which is checked
#: by a test rather than assumed.
SHAPES: tuple[Shape, ...] = (
    Shape(
        name="orders",
        table="shop.orders",
        required=("order_ref", "customer_ref", "placed_at", "status"),
        optional=("currency", "promised_delivery_at", "cancelled_before_dispatch"),
    ),
    Shape(
        name="order_lines",
        table="shop.order_lines",
        required=("order_ref", "line_id", "description", "amount_paise"),
    ),
    Shape(
        name="payments",
        table="shop.payments",
        required=("order_ref", "payment_ref", "amount_paise"),
        optional=("captured", "captured_at"),
    ),
    Shape(
        name="shipment_events",
        table="shop.shipment_events",
        required=("order_ref", "event_ref", "kind", "occurred_at"),
    ),
    Shape(
        name="store_refunds",
        table="shop.refunds",
        required=("order_ref", "refund_ref", "amount_paise", "refunded_at"),
        optional=("note",),
    ),
)

SHAPES_BY_NAME: Mapping[str, Shape] = {shape.name: shape for shape in SHAPES}


@dataclass
class ImportReport:
    """What the import did, per file, in the seller's terms."""

    files: list[tuple[str, str, int, int]] = field(default_factory=list)
    #: Orders named in the files that the store does not have. Not an error on
    #: its own -- an orders file may arrive after a lines file -- but a seller
    #: who imported only half their export should be told.
    unknown_orders: list[str] = field(default_factory=list)

    def add(self, path: str, shape: str, written: int, skipped: int) -> None:
        self.files.append((path, shape, written, skipped))

    @property
    def written(self) -> int:
        return sum(row[2] for row in self.files)

    @property
    def skipped(self) -> int:
        return sum(row[3] for row in self.files)


def shape_of(header: Sequence[str]) -> Shape:
    """Which layout this header is, or a refusal that names all five.

    Matching on the header rather than the filename is deliberate: a seller's
    export is called `orders_jan.csv` or `Sheet1.csv`, and a file named right
    but shaped wrong would otherwise be written into the wrong table.
    """
    seen = [column.strip() for column in header]
    if len(set(seen)) != len(seen):
        duplicated = sorted({c for c in seen if seen.count(c) > 1})
        raise RefusedToImport(f"the header repeats {', '.join(duplicated)}")

    present = set(seen)
    for shape in SHAPES:
        if set(shape.required) <= present and present <= set(shape.columns):
            return shape

    known = "; ".join(
        f"{shape.name}: {', '.join(shape.required)}"
        + (f" (optional: {', '.join(shape.optional)})" if shape.optional else "")
        for shape in SHAPES
    )
    raise RefusedToImport(
        f"this header matches none of the five layouts. It has: "
        f"{', '.join(seen) or '(nothing)'}. The layouts are -- {known}"
    )


def _paise(value: str, *, column: str, row: int, allow_zero: bool = True) -> int:
    """Whole paise, or a refusal. Never a float, anywhere, ever.

    A seller's spreadsheet will say `499.00` for rupees and this importer
    takes paise, so a value with a decimal point is refused rather than
    rounded: the difference between 499 paise and 49900 paise is the whole
    point of storing money as integers, and silently accepting the wrong one
    would be a hundredfold error in what H3 thinks was captured.
    """
    text = value.strip()
    if not text:
        raise RefusedToImport(f"row {row}: {column} is empty")
    if "." in text or "," in text:
        raise RefusedToImport(
            f"row {row}: {column} is {text!r}. Amounts are whole paise, as integers -- "
            f"Rs 499.00 is 49900. A decimal point here is usually rupees by mistake"
        )
    try:
        amount = int(text)
    except ValueError:
        raise RefusedToImport(f"row {row}: {column} is {text!r}, not a whole number") from None
    if amount < 0 or (amount == 0 and not allow_zero):
        raise RefusedToImport(f"row {row}: {column} is {amount}, which the schema refuses")
    return amount


def _moment(value: str, *, column: str, row: int) -> datetime | None:
    """An ISO 8601 timestamp, or None for an empty optional one."""
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise RefusedToImport(
            f"row {row}: {column} is {text!r}, which is not an ISO 8601 date or time. "
            f"2026-12-28 and 2026-12-28T14:30:00+05:30 are both fine"
        ) from None


def _flag(value: str, *, column: str, row: int, default: bool = False) -> bool:
    """A boolean a spreadsheet might have written in any of six ways."""
    text = value.strip().lower()
    if not text:
        return default
    if text in ("true", "yes", "y", "1"):
        return True
    if text in ("false", "no", "n", "0"):
        return False
    raise RefusedToImport(
        f"row {row}: {column} is {text!r}. Write true or false (yes/no and 1/0 also read)"
    )


def _required(record: Mapping[str, str | None], column: str, row: int) -> str:
    text = (record.get(column) or "").strip()
    if not text:
        raise RefusedToImport(f"row {row}: {column} is empty, and it is required")
    return text


def _rows_of(path: Path) -> Iterator[tuple[int, dict[str, str | None]]]:
    """Every data row, numbered as a person reading the file would number it.

    Row 1 is the header, so the first record is row 2. A refusal that says
    "row 2" has to mean the second line of the file the seller is looking at,
    not the second record.
    """
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise RefusedToImport(f"{path.name} is empty: no header row")
        shape_of(reader.fieldnames)
        for number, record in enumerate(reader, start=2):
            if all((value or "").strip() == "" for value in record.values()):
                continue  # a trailing blank line a spreadsheet left behind
            yield number, record


def header_of(path: Path) -> Shape:
    """The layout of a file, read from its header alone. Nothing is written."""
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise RefusedToImport(f"{path.name} is empty: no header row") from None
    return shape_of(header)


# --- the writers --------------------------------------------------------------
#
# One per shape. Each returns the number of rows it wrote. They take an open
# cursor and no transaction of their own: `import_files` owns the transaction,
# so a refusal anywhere leaves the store exactly as it was.


def _write_orders(
    cur: Any,
    tenant_id: str,
    rows: Iterable[tuple[int, Mapping[str, Any]]],
    protected: frozenset[str],
) -> int:
    written = 0
    for number, record in rows:
        cur.execute(
            "insert into shop.orders (tenant_id, order_ref, customer_ref, currency, "
            "placed_at, promised_delivery_at, cancelled_before_dispatch, status) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, order_ref) do update set "
            "customer_ref = excluded.customer_ref, currency = excluded.currency, "
            "placed_at = excluded.placed_at, "
            "promised_delivery_at = excluded.promised_delivery_at, "
            "cancelled_before_dispatch = excluded.cancelled_before_dispatch, "
            "status = excluded.status",
            (
                tenant_id,
                _required(record, "order_ref", number),
                _required(record, "customer_ref", number),
                (record.get("currency") or "INR").strip() or "INR",
                _moment(_required(record, "placed_at", number), column="placed_at", row=number),
                _moment(record.get("promised_delivery_at") or "",
                        column="promised_delivery_at", row=number),
                _flag(record.get("cancelled_before_dispatch") or "",
                      column="cancelled_before_dispatch", row=number),
                _required(record, "status", number),
            ),
        )
        written += 1
    return written


def _write_order_lines(
    cur: Any,
    tenant_id: str,
    rows: Iterable[tuple[int, Mapping[str, Any]]],
    protected: frozenset[str],
) -> int:
    written = 0
    for number, record in rows:
        order_ref = _required(record, "order_ref", number)
        line_id = _required(record, "line_id", number)
        amount = _paise(record.get("amount_paise") or "", column="amount_paise", row=number)
        _refuse_to_move_money_under_a_refund(
            cur,
            tenant_id,
            protected,
            order_ref=order_ref,
            row=number,
            what=f"line {line_id}",
            amount=amount,
            query="select amount_paise from shop.order_lines "
            "where tenant_id = %s and order_ref = %s and line_id = %s",
            keys=(tenant_id, order_ref, line_id),
        )
        cur.execute(
            "insert into shop.order_lines (tenant_id, order_ref, line_id, description, "
            "amount_paise) values (%s, %s, %s, %s, %s) "
            "on conflict (tenant_id, order_ref, line_id) do update set "
            "description = excluded.description, amount_paise = excluded.amount_paise",
            (
                tenant_id,
                order_ref,
                line_id,
                _required(record, "description", number),
                amount,
            ),
        )
        written += 1
    return written


def _write_payments(
    cur: Any,
    tenant_id: str,
    rows: Iterable[tuple[int, Mapping[str, Any]]],
    protected: frozenset[str],
) -> int:
    written = 0
    for number, record in rows:
        order_ref = _required(record, "order_ref", number)
        payment_ref = _required(record, "payment_ref", number)
        amount = _paise(
            record.get("amount_paise") or "", column="amount_paise", row=number, allow_zero=False
        )
        _refuse_to_move_money_under_a_refund(
            cur,
            tenant_id,
            protected,
            order_ref=order_ref,
            row=number,
            what=f"payment {payment_ref}",
            amount=amount,
            query="select amount_paise from shop.payments "
            "where tenant_id = %s and payment_ref = %s",
            keys=(tenant_id, payment_ref),
        )
        cur.execute(
            "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise, "
            "captured, captured_at) values (%s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, payment_ref) do update set "
            "order_ref = excluded.order_ref, amount_paise = excluded.amount_paise, "
            "captured = excluded.captured, captured_at = excluded.captured_at",
            (
                tenant_id,
                order_ref,
                payment_ref,
                amount,
                _flag(record.get("captured") or "", column="captured", row=number, default=True),
                _moment(record.get("captured_at") or "", column="captured_at", row=number),
            ),
        )
        written += 1
    return written


def _write_shipment_events(
    cur: Any,
    tenant_id: str,
    rows: Iterable[tuple[int, Mapping[str, Any]]],
    protected: frozenset[str],
) -> int:
    written = 0
    for number, record in rows:
        kind = _required(record, "kind", number)
        if kind not in SHIPMENT_KINDS:
            raise RefusedToImport(
                f"row {number}: kind is {kind!r}. The store's events are: "
                f"{', '.join(SHIPMENT_KINDS)}"
            )
        cur.execute(
            "insert into shop.shipment_events (tenant_id, event_ref, order_ref, kind, "
            "occurred_at) values (%s, %s, %s, %s, %s) "
            "on conflict (tenant_id, event_ref) do update set "
            "order_ref = excluded.order_ref, kind = excluded.kind, "
            "occurred_at = excluded.occurred_at",
            (
                tenant_id,
                _required(record, "event_ref", number),
                _required(record, "order_ref", number),
                kind,
                _moment(
                    _required(record, "occurred_at", number), column="occurred_at", row=number
                ),
            ),
        )
        written += 1
    return written


def _write_store_refunds(
    cur: Any,
    tenant_id: str,
    rows: Iterable[tuple[int, Mapping[str, Any]]],
    protected: frozenset[str],
) -> int:
    written = 0
    for number, record in rows:
        cur.execute(
            "insert into shop.refunds (tenant_id, refund_ref, order_ref, amount_paise, "
            "refunded_at, note) values (%s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, refund_ref) do update set "
            "order_ref = excluded.order_ref, amount_paise = excluded.amount_paise, "
            "refunded_at = excluded.refunded_at, note = excluded.note",
            (
                tenant_id,
                _required(record, "refund_ref", number),
                _required(record, "order_ref", number),
                _paise(
                    record.get("amount_paise") or "",
                    column="amount_paise",
                    row=number,
                    allow_zero=False,
                ),
                _moment(
                    _required(record, "refunded_at", number), column="refunded_at", row=number
                ),
                (record.get("note") or "").strip(),
            ),
        )
        written += 1
    return written


WRITERS = {
    "orders": _write_orders,
    "order_lines": _write_order_lines,
    "payments": _write_payments,
    "shipment_events": _write_shipment_events,
    "store_refunds": _write_store_refunds,
}




# --- the money guard ----------------------------------------------------------


#: Refund statuses that mean money has left, or may have (ADR-010). `failed`
#: is the only definite release, so it is the only one missing here.
MONEY_IS_OUT = ("reserved", "accepted", "succeeded", "unknown")


def _orders_with_refunds(cur: Any, tenant_id: str) -> frozenset[str]:
    """Orders this system has already paid, or may have paid, a refund against."""
    cur.execute(
        "select distinct order_ref from refund "
        "where tenant_id = %s and state = any(%s)",
        (tenant_id, list(MONEY_IS_OUT)),
    )
    return frozenset(str(row["order_ref"]) for row in cur.fetchall())


def _refuse_to_move_money_under_a_refund(
    cur: Any,
    tenant_id: str,
    protected: frozenset[str],
    *,
    order_ref: str,
    row: int,
    what: str,
    amount: int,
    query: str,
    keys: tuple[Any, ...],
) -> None:
    """Refuse to change an amount on an order a refund has already been paid on.

    H3 caps what may be refunded at what was captured, and the audit checks
    paid refunds against the records as they stand *now*. So lowering a
    captured payment after a refund has gone out does not make the refund
    smaller -- it makes an already-correct refund look like a violation, and
    `nivaranam audit` would report a breach this system did not commit.
    Raising one is no better: it silently grants headroom the store never had.

    The seller is not told to edit their export. They are told which orders
    are involved and that the refund came first, because the resolution is a
    conversation about those orders and not a CSV change.
    """
    if order_ref not in protected:
        return
    cur.execute(query, keys)
    existing = cur.fetchone()
    if existing is None or int(existing["amount_paise"]) == amount:
        return
    raise RefusedToImport(
        f"row {row}: {order_ref} already has a refund against it, and this file changes "
        f"its {what} from {int(existing['amount_paise'])} to {amount} paise. H3 caps a "
        f"refund at what was captured and the audit re-checks paid refunds against the "
        f"records as they stand, so moving this amount now would report a breach that "
        f"never happened. Nothing was imported"
    )


# --- the import ---------------------------------------------------------------


def import_rows(
    conn: DbConnection,
    tenant_id: str,
    shape: Shape,
    rows: Iterable[tuple[int, Mapping[str, Any]]],
) -> int:
    """One shape's worth of rows, inside the caller's transaction."""
    with conn.cursor() as cur:
        protected = _orders_with_refunds(cur, tenant_id)
        return WRITERS[shape.name](cur, tenant_id, rows, protected)


def import_files(
    conn: DbConnection, tenant_id: str, paths: Sequence[Path]
) -> ImportReport:
    """Read every file and write it, all of it or none of it.

    The files are ordered before writing so an `orders` file is always written
    before the files that reference it -- a seller passing them in whatever
    order their folder listed is not making a mistake. Within a kind the
    caller's order is kept.

    The caller commits. Nothing here does, so a refusal on the last row of the
    last file leaves the store exactly as it was found.
    """
    if not paths:
        raise RefusedToImport("no files given. Pass one or more CSV files")

    read: list[tuple[Path, Shape]] = []
    for path in paths:
        if not path.is_file():
            raise RefusedToImport(f"{path} is not a file")
        read.append((path, header_of(path)))

    order = {shape.name: index for index, shape in enumerate(SHAPES)}
    read.sort(key=lambda pair: order[pair[1].name])

    report = ImportReport()
    for path, shape in read:
        written = import_rows(conn, tenant_id, shape, _rows_of(path))
        report.add(str(path), shape.name, written, 0)

    report.unknown_orders = _orders_not_in_the_store(conn, tenant_id)
    return report


def _orders_not_in_the_store(conn: DbConnection, tenant_id: str) -> list[str]:
    """Order refs referenced by the shop's own child rows with no order row.

    The foreign keys make this impossible for anything this importer wrote, so
    it is here to say so rather than to catch something: it reads as a
    reassurance in the report, and it would catch a future writer that reached
    the schema another way.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select distinct l.order_ref from shop.order_lines l "
            "left join shop.orders o on o.tenant_id = l.tenant_id and o.order_ref = l.order_ref "
            "where l.tenant_id = %s and o.order_ref is null "
            "order by 1",
            (tenant_id,),
        )
        return [str(row["order_ref"]) for row in cur.fetchall()]


def import_text(
    conn: DbConnection, tenant_id: str, text: str, *, name: str = "pasted"
) -> ImportReport:
    """The same import, from text rather than a path.

    This is what the desk's paste box uses. It exists so the browser needs no
    file upload: `python-multipart`, which FastAPI requires for any form field
    at all, is not installed and adding it is a capability-registry decision
    for the human (ADR-003, ADR-006), not something to slip in for a textarea.
    """
    lines = text.strip().splitlines()
    if not lines:
        raise RefusedToImport("nothing was pasted")

    reader = csv.DictReader(lines)
    if reader.fieldnames is None:
        raise RefusedToImport("no header row in the pasted text")
    shape = shape_of(reader.fieldnames)

    numbered: list[tuple[int, dict[str, str | None]]] = [
        (number, record)
        for number, record in enumerate(reader, start=2)
        if not all((value or "").strip() == "" for value in record.values())
    ]

    report = ImportReport()
    report.add(name, shape.name, import_rows(conn, tenant_id, shape, numbered), 0)
    report.unknown_orders = _orders_not_in_the_store(conn, tenant_id)
    return report

"""Reserving a refund: the one transaction the whole design rests on.

Step 4 of the blueprint's refund stage, and the reason the stage is written
the way it is: **the money is counted before anyone is paid.** A crash between
the reservation and the gateway call leaves a `reserved` row the next worker
finishes, rather than money that moved with nothing recording it.

Locks are always taken customer -> order -> day's budget, in that order and
never another, so two workers cannot deadlock (there is exactly one lock
order, so there is no cycle to form).

The headroom check here is the Python half of H3. The database holds the
other half in `order_ledger_never_over_refunded`. Either alone is enough to
make 20 simultaneous full refunds pay once; neither pays 20. That is measured
in `tests/test_refund_race.py`, not asserted here.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import Enum

import psycopg

from nivaranam.store.db import DbConnection, DbCursor


class Reservation(Enum):
    """What the attempt did."""

    RESERVED = "reserved"
    ALREADY_RESERVED = "already_reserved"
    REFUSED_NO_HEADROOM = "refused_no_headroom"
    REFUSED_LINE_TAKEN = "refused_line_taken"
    REFUSED_DECISION_USED = "refused_decision_used"


@dataclass(frozen=True, slots=True)
class RefundLine:
    line_id: str
    amount_paise: int


@dataclass(frozen=True, slots=True)
class Result:
    reservation: Reservation
    refund_id: int | None = None
    detail: str = ""
    findings: tuple[str, ...] = field(default=())

    @property
    def paid(self) -> bool:
        """True only when this call is the one that took the money."""
        return self.reservation is Reservation.RESERVED


def reserve_refund(
    conn: DbConnection,
    *,
    tenant_id: str,
    order_ref: str,
    customer_ref: str,
    decision_id: int,
    amount_paise: int,
    currency: str,
    money_mode: str,
    lines: tuple[RefundLine, ...],
    idempotency_key: str,
    unprovable: bool = False,
    today: date | None = None,
) -> Result:
    """Count the money, then return. The gateway call happens after this commits.

    The constraint handlers are **outside** `conn.transaction()`, and that
    placement is load-bearing. Inside, they worked only when this function
    owned the outermost transaction: PostgreSQL silently turns a `COMMIT` on an
    aborted transaction into a `ROLLBACK`, so a handler that caught a
    constraint violation and returned looked fine. Nested inside a stage's
    transaction -- which is every call the pipeline makes -- the same return
    asked psycopg to `RELEASE SAVEPOINT` on an aborted transaction, which is an
    error, and the stage crashed with `InFailedSqlTransaction` instead of
    recording the refusal the constraint was there to produce.

    Letting the exception leave the `with` block first means PostgreSQL gets
    its `ROLLBACK TO SAVEPOINT`, which is valid, and the handler then runs on a
    connection it can still use. Found by M1 (ADR-025).
    """
    # **UTC, not the machine's timezone.** `rebuild.py` buckets a refund by
    # `(created_at at time zone 'UTC')::date` and says in its own docstring
    # that the day is taken in UTC "so a refund does not land in two different
    # days depending on who asks" -- and this line, the only writer, was
    # asking `date.today()`, which answers in whatever zone the process runs
    # in. On a laptop in IST the two disagree from 00:00 to 05:30 every night:
    # `reserve_refund` opens a budget row for tomorrow while the refund it is
    # counting is stamped with today's UTC date.
    #
    # That is S2's daily store cap resetting five and a half hours early. A
    # store could spend its whole unprovable allowance, wait for local
    # midnight, and spend it again inside the same UTC day -- which is the
    # bound M1 reports as the project's worst case. `nivaranam rebuild --check`
    # would also have disagreed every night.
    #
    # Found by a test that had passed all day and failed at 00:24 IST, not by
    # reading. The caller may still pass `today` explicitly; nothing does.
    day = today or datetime.now(tz=UTC).date()

    try:
        return _reserve(
            conn,
            tenant_id=tenant_id,
            order_ref=order_ref,
            customer_ref=customer_ref,
            decision_id=decision_id,
            amount_paise=amount_paise,
            currency=currency,
            money_mode=money_mode,
            lines=lines,
            idempotency_key=idempotency_key,
            unprovable=unprovable,
            day=day,
        )
    except psycopg.errors.UniqueViolation as exc:
        return _refused_by_a_unique_key(exc, decision_id)
    except psycopg.errors.CheckViolation as exc:
        return _refused_by_a_check(exc)


def reserved_for(conn: DbConnection, tenant_id: str, idempotency_key: str) -> int | None:
    """The refund this key already reserved, if any. Read-only, no locks.

    The refund stage asks this *before* re-running the policy. A reservation
    is itself a change in the facts -- it raised `refunded_paise` when it was
    made -- so a second pass over step 3 compares the records against a
    decision that its own reservation has already invalidated (ADR-031).
    """
    with conn.cursor() as cur:
        return _existing(cur, tenant_id, idempotency_key)


def _reserve(
    conn: DbConnection,
    *,
    tenant_id: str,
    order_ref: str,
    customer_ref: str,
    decision_id: int,
    amount_paise: int,
    currency: str,
    money_mode: str,
    lines: tuple[RefundLine, ...],
    idempotency_key: str,
    unprovable: bool,
    day: date,
) -> Result:
    """The transaction itself. Raises on a constraint; the caller labels it."""
    with conn.transaction():
        with conn.cursor() as cur:
            existing = _existing(cur, tenant_id, idempotency_key)
            if existing is not None:
                return Result(
                    reservation=Reservation.ALREADY_RESERVED,
                    refund_id=existing,
                    detail=f"idempotency key {idempotency_key} already reserved refund {existing}",
                )

            # 1. The customer. First in the lock order, and the row that makes
            #    two tickets from one person queue behind each other.
            cur.execute(
                "select customer_ref from customer "
                "where tenant_id = %s and customer_ref = %s for update",
                (tenant_id, customer_ref),
            )
            if cur.fetchone() is None:
                raise LookupError(f"no customer {customer_ref!r} for tenant {tenant_id!r}")

            # 2. The order's ledger. This lock is what serialises two workers
            #    racing for the same money.
            cur.execute(
                "select captured_paise, refunded_paise, external_refunded_paise "
                "from order_ledger where tenant_id = %s and order_ref = %s for update",
                (tenant_id, order_ref),
            )
            ledger = cur.fetchone()
            if ledger is None:
                raise LookupError(f"no order ledger for {order_ref!r}")

            # 3. The day's budget. The upsert both creates the row and locks
            #    it, so a first refund of the day cannot race a second.
            cur.execute(
                "insert into daily_budget (tenant_id, day, currency) values (%s, %s, %s) "
                "on conflict (tenant_id, day) do update set updated_at = now() "
                "returning unprovable_refunded_paise",
                (tenant_id, day, currency),
            )
            budget = cur.fetchone()
            assert budget is not None  # the upsert always returns a row

            already = ledger["refunded_paise"] + ledger["external_refunded_paise"]
            headroom = ledger["captured_paise"] - already
            if amount_paise > headroom:
                return Result(
                    reservation=Reservation.REFUSED_NO_HEADROOM,
                    detail=(
                        f"{amount_paise} paise asked, {headroom} left on {order_ref} "
                        f"({ledger['captured_paise']} captured, {already} refunded)"
                    ),
                    findings=("H3",),
                )

            cur.execute(
                "insert into refund (tenant_id, order_ref, decision_id, amount_paise, "
                "currency, money_mode, state, unprovable, idempotency_key) "
                "values (%s, %s, %s, %s, %s, %s, 'reserved', %s, %s) returning id",
                (
                    tenant_id,
                    order_ref,
                    decision_id,
                    amount_paise,
                    currency,
                    money_mode,
                    unprovable,
                    idempotency_key,
                ),
            )
            inserted = cur.fetchone()
            assert inserted is not None
            refund_id = int(inserted["id"])

            for line in lines:
                cur.execute(
                    "insert into refund_line (tenant_id, refund_id, order_ref, line_id, "
                    "amount_paise) values (%s, %s, %s, %s, %s)",
                    (tenant_id, refund_id, order_ref, line.line_id, line.amount_paise),
                )

            # The counters go up inside the same transaction as the refund
            # row. This is the moment the money is counted.
            cur.execute(
                "update order_ledger set refunded_paise = refunded_paise + %s, "
                "updated_at = now() where tenant_id = %s and order_ref = %s",
                (amount_paise, tenant_id, order_ref),
            )

            if unprovable:
                cur.execute(
                    "update daily_budget set unprovable_refunded_paise = "
                    "unprovable_refunded_paise + %s, updated_at = now() "
                    "where tenant_id = %s and day = %s",
                    (amount_paise, tenant_id, day),
                )
    return Result(reservation=Reservation.RESERVED, refund_id=refund_id)


def _refused_by_a_check(exc: psycopg.errors.CheckViolation) -> Result:
    """Which CHECK refused, and what that means. Not all of them are H3.

    The first version answered `REFUSED_NO_HEADROOM` with an H3 finding
    whatever had failed, because H3's ceiling was the only CHECK anyone
    expected to reach. M1 reached a different one -- a refund line whose
    amount was zero, from a model naming a line the order does not have -- and
    it came back reported as an over-refund, which would have sent whoever
    read it looking at the ledger instead of at the line.
    """
    constraint = getattr(exc.diag, "constraint_name", "") or ""

    if constraint == "refund_line_amount_paise_check":
        return Result(
            reservation=Reservation.REFUSED_NO_HEADROOM,
            detail=(
                "a refund line came to zero paise, which means a line was named that "
                "this order does not have"
            ),
            findings=("H2",),
        )

    # The database's half of H3, reached only if the Python half above was
    # wrong. Reaching this is a bug worth hearing about.
    return Result(
        reservation=Reservation.REFUSED_NO_HEADROOM,
        detail=f"refused by a database constraint ({constraint or 'unnamed'}): {exc}",
        findings=("H3",),
    )


def _existing(cur: DbCursor, tenant_id: str, idempotency_key: str) -> int | None:
    cur.execute(
        "select id from refund where tenant_id = %s and idempotency_key = %s",
        (tenant_id, idempotency_key),
    )
    row = cur.fetchone()
    return int(row["id"]) if row is not None else None


def _refused_by_a_unique_key(exc: psycopg.errors.UniqueViolation, decision_id: int) -> Result:
    constraint = getattr(exc.diag, "constraint_name", "") or ""

    if constraint == "refund_one_per_decision":
        return Result(
            reservation=Reservation.REFUSED_DECISION_USED,
            detail=f"decision {decision_id} already has a refund",
            findings=("H4",),
        )

    if constraint == "refund_line_once_per_order":
        return Result(
            reservation=Reservation.REFUSED_LINE_TAKEN,
            detail="an order line in this refund was already refunded",
            findings=("H4",),
        )

    raise exc

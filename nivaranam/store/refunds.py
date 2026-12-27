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
from datetime import date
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
    """Count the money, then return. The gateway call happens after this commits."""
    day = today or date.today()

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

            try:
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

            except psycopg.errors.UniqueViolation as exc:
                return _refused_by_a_unique_key(exc, decision_id)
            except psycopg.errors.CheckViolation as exc:
                # The database's half of H3, reached only if the Python half
                # above was wrong. Reaching this is a bug worth hearing about.
                return Result(
                    reservation=Reservation.REFUSED_NO_HEADROOM,
                    detail=f"refused by a database constraint: {exc}",
                    findings=("H3",),
                )

    return Result(reservation=Reservation.RESERVED, refund_id=refund_id)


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

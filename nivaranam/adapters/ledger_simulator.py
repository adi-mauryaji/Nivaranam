"""`ledger_simulator`: a RefundGateway that moves no real money.

It is a fake, and it is written to fail the way a real gateway fails, because
a fake that only succeeds proves nothing. Specifically:

- It is **durable**. Its rows live in a `gateway` schema, not in memory. M2
  kills the worker with `kill -9` at twenty points and requires that nothing
  is paid twice; a restarted worker asks `lookup` with the same key, and a
  simulator that forgot on restart would say "never seen it" and pay again.
- It can return **`unknown`**. A timeout is the state that carries the whole
  safety argument: it is not a rejection, the money stays counted as spent,
  and only `lookup` settles it. `gateway.behaviour` lets a test ask for that
  without patching anything.
- It can return **`accepted`**, since ADR-061. A refund the gateway took and
  has not finished is the state the port always had and no adapter could
  produce, which is how the pipeline came to collapse it onto `succeeded` and
  tell a customer their money was back. A test asks for `accept`, then moves
  `gateway.refunds.status` on by hand to play the provider finishing -- that
  row belongs to the gateway, so a test writing it is the provider changing
  its mind, not a test reaching into our tables.
- Its **idempotency is the gateway's**, not the caller's. A second `send`
  with the same key returns the first result instead of writing a second row,
  which is what a real gateway's key is supposed to do -- and the Razorpay
  note in the blueprint warns that the real one may not honour it in test
  mode, which is why `lookup` exists as the second line of defence.

`money_mode = live` with this adapter is refused at startup, in
`bootstrap.py`. Nothing here needs to check it, and a check here would be the
second place that decision lives.
"""

import secrets

import psycopg
from psycopg.rows import DictRow, dict_row

from nivaranam.ports.errors import RefundGatewayUnavailable
from nivaranam.ports.health import Health
from nivaranam.ports.refunds import RefundInstruction, RefundResult, RefundStatus

NAME = "ledger_simulator"


class LedgerSimulatorGateway:
    """Satisfies `RefundGateway`. Holds its own connection (R11)."""

    def __init__(self, database_url: str) -> None:
        self._url = database_url
        self._conn: psycopg.Connection[DictRow] | None = None

    # --- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._conn = psycopg.Connection[DictRow].connect(
            self._url, autocommit=True, row_factory=dict_row
        )

    def health(self) -> Health:
        try:
            with self._open().cursor() as cur:
                cur.execute("select count(*) as n from gateway.refunds")
                row = cur.fetchone()
                sent = int(row["n"]) if row else 0
                cur.execute("select tenant_id, mode from gateway.behaviour order by tenant_id")
                quirks = [f"{r['tenant_id']}={r['mode']}" for r in cur.fetchall()]
        except (psycopg.Error, RefundGatewayUnavailable) as exc:
            return Health(name=NAME, ok=False, detail=exc.__class__.__name__)

        detail = f"{sent} simulated refund(s)"
        if quirks:
            detail += f"; forced behaviour: {', '.join(quirks)}"
        return Health(name=NAME, ok=True, detail=detail)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _open(self) -> psycopg.Connection[DictRow]:
        if self._conn is None or self._conn.closed:
            raise RefundGatewayUnavailable("the refund gateway is not started")
        return self._conn

    # --- the gateway --------------------------------------------------------

    def send(self, instruction: RefundInstruction) -> RefundResult:
        conn = self._open()

        try:
            with conn.cursor() as cur:
                # The gateway recognises its own key first. A caller retrying
                # after a crash must get the first answer, not a second refund.
                cur.execute(
                    "select gateway_ref, status, detail from gateway.refunds "
                    "where payment_ref = %s and idempotency_key = %s",
                    (instruction.payment_ref, instruction.idempotency_key),
                )
                seen = cur.fetchone()
                if seen is not None:
                    return RefundResult(
                        status=RefundStatus(seen["status"]),
                        gateway_ref=seen["gateway_ref"],
                        detail=seen["detail"] or "already sent; same idempotency key",
                    )

                cur.execute(
                    "select mode, detail from gateway.behaviour where tenant_id = %s",
                    (instruction.tenant_id,),
                )
                forced = cur.fetchone()
                mode = str(forced["mode"]) if forced else "settle"
                forced_detail = str(forced["detail"]) if forced else ""

                if mode == "reject":
                    status, detail = RefundStatus.REJECTED, forced_detail or "refused by the gateway"
                elif mode == "accept":
                    # Taken, not finished. A real provider moves this to
                    # settled or failed on its own time, which a test
                    # reproduces by updating `gateway.refunds.status`
                    # directly -- the row is the gateway's, not ours
                    # (ADR-061).
                    status, detail = (
                        RefundStatus.ACCEPTED,
                        forced_detail or "accepted; the gateway has not finished it",
                    )
                elif mode == "timeout":
                    # The request was sent. Whether it landed is unknown, and
                    # the row is written precisely so `lookup` can find it --
                    # which is what makes this different from an exception.
                    status, detail = RefundStatus.UNKNOWN, forced_detail or "no answer before the timeout"
                else:
                    status, detail = RefundStatus.SETTLED, forced_detail

                gateway_ref = f"sim_{secrets.token_hex(10)}"
                cur.execute(
                    "insert into gateway.refunds (gateway_ref, tenant_id, order_ref, "
                    "payment_ref, amount_paise, currency, money_mode, status, "
                    "idempotency_key, detail) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        gateway_ref,
                        instruction.tenant_id,
                        instruction.order_ref,
                        instruction.payment_ref,
                        instruction.amount_paise,
                        instruction.currency,
                        instruction.money_mode.value,
                        status.value,
                        instruction.idempotency_key,
                        detail,
                    ),
                )
        except psycopg.errors.UniqueViolation:
            # Two workers sent the same refund at the same instant. The loser
            # reads the winner's row rather than reporting a failure: both
            # asked for one refund and one refund exists.
            winner = self._replay(instruction.payment_ref, instruction.idempotency_key)
            if winner is None:  # pragma: no cover - the key is what we just collided on
                raise RefundGatewayUnavailable(
                    f"{NAME}: the idempotency key collided and then vanished"
                ) from None
            return winner
        except psycopg.Error as exc:
            raise RefundGatewayUnavailable(f"{NAME}: {exc.__class__.__name__}") from exc

        return RefundResult(status=status, gateway_ref=gateway_ref, detail=detail)

    def lookup(self, payment_ref: str, idempotency_key: str) -> RefundResult | None:
        """Did this refund ever land? `None` means the gateway has no record.

        This is how an `unknown` is settled. A real gateway answers it by
        listing the payment's refunds and matching on the key, which is
        exactly what the blueprint's Razorpay note says to do rather than
        trusting the idempotency header alone.
        """
        try:
            return self._replay(payment_ref, idempotency_key)
        except psycopg.Error as exc:
            raise RefundGatewayUnavailable(f"{NAME}: {exc.__class__.__name__}") from exc

    def _replay(self, payment_ref: str, idempotency_key: str) -> RefundResult | None:
        with self._open().cursor() as cur:
            cur.execute(
                "select gateway_ref, status, detail from gateway.refunds "
                "where payment_ref = %s and idempotency_key = %s",
                (payment_ref, idempotency_key),
            )
            row = cur.fetchone()

        if row is None:
            return None

        return RefundResult(
            status=RefundStatus(row["status"]),
            gateway_ref=row["gateway_ref"],
            detail=row["detail"],
        )

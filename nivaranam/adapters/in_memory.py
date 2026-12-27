"""The in-memory fakes, one per port that has a second implementation.

These exist for the contract suite (R6): every port is run against at least
two implementations, so a test that passes only because of one adapter's
quirk is visible. They hold state in a dict and are not durable, which is
deliberate -- `ledger_simulator` is the one that has to survive `kill -9`,
and keeping these simple is what makes the difference between the two
testable.

A fake here is allowed to be simple. It is not allowed to be *lenient*: each
one enforces the same invariants its real counterpart does, because a fake
that accepts what the real adapter rejects moves the bug to production.
"""

from datetime import datetime

from nivaranam.ports.commerce import OrderRecord, OrderSummary, ShipmentEvent
from nivaranam.ports.errors import RecordsUnavailable
from nivaranam.ports.health import Health
from nivaranam.ports.refunds import RefundInstruction, RefundResult, RefundStatus
from nivaranam.ports.reply import DeliveryResult, DeliveryStatus, OutboundReply


class InMemoryRecords:
    """Satisfies `CommerceRecords`.

    `unavailable` makes it raise instead of answering, so the R10 distinction
    -- "no such order" against "the store did not answer" -- can be tested
    without unplugging anything.
    """

    def __init__(
        self,
        orders: dict[tuple[str, str], OrderRecord] | None = None,
        events: dict[tuple[str, str], list[ShipmentEvent]] | None = None,
    ) -> None:
        self.orders = orders or {}
        self.events = events or {}
        self.unavailable = False
        self.started = False

    def start(self) -> None:
        self.started = True

    def health(self) -> Health:
        return Health(
            name="in_memory",
            ok=not self.unavailable,
            detail=f"{len(self.orders)} order(s) held",
        )

    def close(self) -> None:
        self.started = False

    def _check(self) -> None:
        if self.unavailable:
            raise RecordsUnavailable("in_memory: forced unavailable")
        if not self.started:
            raise RecordsUnavailable("in_memory: not started")

    def get_order(self, tenant_id: str, order_ref: str) -> OrderRecord | None:
        self._check()
        return self.orders.get((tenant_id, order_ref))

    def list_orders(
        self, tenant_id: str, customer_ref: str, since: datetime
    ) -> list[OrderSummary]:
        self._check()
        return [
            OrderSummary(
                order_ref=order.order_ref,
                status=order.status,
                placed_at=order.placed_at,
                total_paise=sum(line.amount_paise for line in order.lines),
            )
            for (owner, _), order in sorted(self.orders.items())
            if owner == tenant_id
            and order.customer_ref == customer_ref
            and order.placed_at >= since
        ]

    def get_shipment_events(self, tenant_id: str, order_ref: str) -> list[ShipmentEvent]:
        self._check()
        return list(self.events.get((tenant_id, order_ref), ()))


class InMemoryGateway:
    """Satisfies `RefundGateway`.

    Keyed the same way the real one is -- `(payment_ref, idempotency_key)` --
    so a test that passes here would pass there. `next_status` forces the
    answer, including `unknown`.
    """

    def __init__(self) -> None:
        self.sent: dict[tuple[str, str], RefundResult] = {}
        self.instructions: list[RefundInstruction] = []
        self.next_status = RefundStatus.SETTLED
        self.started = False

    def start(self) -> None:
        self.started = True

    def health(self) -> Health:
        return Health(name="in_memory", ok=self.started, detail=f"{len(self.sent)} sent")

    def close(self) -> None:
        self.started = False

    def send(self, instruction: RefundInstruction) -> RefundResult:
        key = (instruction.payment_ref, instruction.idempotency_key)
        if key in self.sent:
            return self.sent[key]

        self.instructions.append(instruction)
        result = RefundResult(
            status=self.next_status,
            gateway_ref=f"mem_{len(self.sent) + 1}",
            detail="",
        )
        self.sent[key] = result
        return result

    def lookup(self, payment_ref: str, idempotency_key: str) -> RefundResult | None:
        return self.sent.get((payment_ref, idempotency_key))


class InMemoryChannel:
    """Satisfies `ReplyChannel`. De-duplicates on the key, as `inbox_log` does."""

    def __init__(self) -> None:
        self.messages: dict[str, OutboundReply] = {}
        self.started = False

    def start(self) -> None:
        self.started = True

    def health(self) -> Health:
        return Health(name="in_memory", ok=self.started, detail=f"{len(self.messages)} sent")

    def close(self) -> None:
        self.started = False

    def send(self, message: OutboundReply) -> DeliveryResult:
        if message.dedupe_key in self.messages:
            return DeliveryResult(status=DeliveryStatus.DUPLICATE, detail="already sent")
        self.messages[message.dedupe_key] = message
        return DeliveryResult(status=DeliveryStatus.SENT)

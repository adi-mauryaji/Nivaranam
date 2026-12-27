"""`CommerceRecords`: read what the store knows.

Note the name collision, which the blueprint has too: `ports.commerce.OrderRecord`
is the *store's* view, and `policy.types.OrderRecord` is the policy's. They
are deliberately different types.

- The store's one carries `external_refunded_paise` -- refunds store staff
  made by hand -- and knows nothing about Nivaranam.
- The policy's one carries a single `refunded_paise` that is the sum of both
  sources, which is the number H3 divides by.

`pipeline/mapping.py` is the only place that turns one into the other, and it
is the only place that can see both. If this type gained our refunds, every
records adapter would have to know about our tables, and `shopify_admin`
cannot.
"""

from datetime import datetime
from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from nivaranam.ports.health import Health


class ShipmentKind(str, Enum):
    DISPATCHED = "dispatched"
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED = "delivered"
    RETURN_RECEIVED = "return_received"


class ShipmentEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ShipmentKind
    occurred_at: datetime


class OrderLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    line_id: str
    description: str = ""
    #: Whole paise. Never a float, and never a string like "499.00" -- the
    #: swap matrix names that as what breaks when `shopify_admin` lands, so
    #: the conversion belongs in the adapter and the type refuses the problem.
    amount_paise: int = Field(ge=0)


class Payment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payment_ref: str
    amount_paise: int = Field(gt=0)
    captured: bool
    captured_at: datetime | None = None


class OrderRecord(BaseModel):
    """One order, as the store sees it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    order_ref: str
    customer_ref: str
    currency: str = "INR"
    status: str
    placed_at: datetime
    promised_delivery_at: datetime | None = None
    cancelled_before_dispatch: bool = False
    lines: tuple[OrderLine, ...] = ()
    payments: tuple[Payment, ...] = ()
    #: Money the store returned outside Nivaranam. H3 is unsound without it.
    external_refunded_paise: int = Field(default=0, ge=0)

    @property
    def captured_paise(self) -> int:
        return sum(p.amount_paise for p in self.payments if p.captured)


class OrderSummary(BaseModel):
    """Enough to list a customer's orders without fetching each one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    order_ref: str
    status: str
    placed_at: datetime
    total_paise: int = Field(ge=0)


@runtime_checkable
class CommerceRecords(Protocol):
    """Does not expose: any write, free-text search, paging cursors, raw payloads.

    `get_order` returning `None` means the store answered and has no such
    order. `RecordsUnavailable` means the store did not answer. An adapter
    that cannot tell the two apart must raise, not return `None`.
    """

    def get_order(self, tenant_id: str, order_ref: str) -> OrderRecord | None: ...

    def list_orders(
        self, tenant_id: str, customer_ref: str, since: datetime
    ) -> list[OrderSummary]: ...

    def get_shipment_events(self, tenant_id: str, order_ref: str) -> list[ShipmentEvent]: ...

    def start(self) -> None: ...

    def health(self) -> Health: ...

    def close(self) -> None: ...

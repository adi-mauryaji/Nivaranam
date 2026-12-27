"""`RefundGateway`: send money back to where it came from.

The most important line in this file is the one that is missing. There is no
bank account field, no UPI ID, no card number, no payee name. A refund can
only go back to the payment it came from, named by `payment_ref`. A total
compromise of this process -- a model that returns anything it likes, a
prompt injection that is obeyed completely, a bug in the policy -- still
cannot redirect a single paisa to a stranger. It can only ever send a
customer's own money back to that customer.
"""

from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from nivaranam.ports.health import Health


class RefundStatus(str, Enum):
    """`unknown` is the one that carries the safety argument.

    A timeout is `unknown`, never `rejected`. Calling a timeout a rejection
    is how the same refund gets sent twice: the reservation would be released
    and a fresh attempt allowed, while the first request may still be in
    flight. So `unknown` money stays counted as spent until `lookup` proves
    otherwise.
    """

    ACCEPTED = "accepted"
    SETTLED = "settled"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class MoneyMode(str, Enum):
    SIMULATED = "simulated"
    TEST = "test"
    LIVE = "live"


class RefundInstruction(BaseModel):
    """One refund, fully specified, with nowhere to put a destination."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    order_ref: str
    #: The payment this money goes back to. The only destination there is.
    payment_ref: str
    amount_paise: int = Field(gt=0)
    currency: str = "INR"
    money_mode: MoneyMode
    #: Derived from the decision id, so a retry after a crash carries the same
    #: key and the gateway can recognise it.
    idempotency_key: str = Field(min_length=10)


class RefundResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: RefundStatus
    #: The gateway's own id, when it gave one. Absent on `unknown`.
    gateway_ref: str | None = None
    detail: str = ""


@runtime_checkable
class RefundGateway(Protocol):
    """Does not expose: any way to name a destination."""

    def send(self, instruction: RefundInstruction) -> RefundResult: ...

    def lookup(self, payment_ref: str, idempotency_key: str) -> RefundResult | None: ...

    def start(self) -> None: ...

    def health(self) -> Health: ...

    def close(self) -> None: ...

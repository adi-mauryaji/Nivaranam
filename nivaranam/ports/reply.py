"""`ReplyChannel`: deliver one finished message.

The body arrives rendered. No adapter here ever sees model output, because
the message is built from a template in `pipeline/` before it reaches this
port -- so a model cannot write to a customer even if everything upstream of
the template is compromised.
"""

from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from nivaranam.ports.health import Health


class DeliveryStatus(str, Enum):
    SENT = "sent"
    #: The channel recognised the dedupe key and did not send again.
    DUPLICATE = "duplicate"
    FAILED = "failed"


class OutboundReply(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    customer_ref: str
    subject: str
    #: Already rendered from a template. Never model output.
    body: str
    #: A failed reply is retried with the same key, so a crash between
    #: sending and recording does not send a second message. Email has no
    #: de-duplication of its own, which is why this is the channel's problem
    #: and not the worker's.
    dedupe_key: str = Field(min_length=10)


class DeliveryResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: DeliveryStatus
    detail: str = ""


@runtime_checkable
class ReplyChannel(Protocol):
    """Does not expose: model output."""

    def send(self, message: OutboundReply) -> DeliveryResult: ...

    def start(self) -> None: ...

    def health(self) -> Health: ...

    def close(self) -> None: ...

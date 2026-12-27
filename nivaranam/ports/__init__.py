"""The five ports and their types.

Every type an adapter needs is defined here, beside the port that uses it. No
vendor type ever appears in a signature, in either direction: an adapter
translates at its own edge, and a vendor exception that escapes is a bug.

The ports are `Protocol`s rather than base classes. An adapter satisfies one
by having the right methods, so a test fake does not inherit anything and
cannot accidentally pick up behaviour from a base. The cost is that a missing
method is found by the type checker and the contract suite rather than at
import time, which is why both exist.
"""

from nivaranam.ports.commerce import (
    CommerceRecords,
    OrderLine,
    OrderRecord,
    OrderSummary,
    Payment,
    ShipmentEvent,
    ShipmentKind,
)
from nivaranam.ports.errors import (
    LLMInvalidOutput,
    LLMQuotaExhausted,
    LLMUnavailable,
    PortError,
    RecordsUnavailable,
    RefundGatewayUnavailable,
    ReplyUndeliverable,
)
from nivaranam.ports.health import Health
from nivaranam.ports.investigator import (
    CaseFile,
    CaseInvestigator,
    ClaimAssessment,
    ClaimType,
    TicketText,
)
from nivaranam.ports.llm import LLMGateway, StructuredReply, StructuredRequest
from nivaranam.ports.refunds import (
    MoneyMode,
    RefundGateway,
    RefundInstruction,
    RefundResult,
    RefundStatus,
)
from nivaranam.ports.reply import DeliveryResult, DeliveryStatus, OutboundReply, ReplyChannel

#: The five ports, by name. `tests/test_contracts.py` reads this to check
#: every one has at least two implementations under contract (blueprint R6),
#: so adding a sixth port here without adapters fails a test rather than
#: quietly shipping untested.
PORTS = {
    "LLMGateway": LLMGateway,
    "CaseInvestigator": CaseInvestigator,
    "CommerceRecords": CommerceRecords,
    "RefundGateway": RefundGateway,
    "ReplyChannel": ReplyChannel,
}

__all__ = [
    "PORTS",
    "CaseFile",
    "CaseInvestigator",
    "ClaimAssessment",
    "ClaimType",
    "CommerceRecords",
    "DeliveryResult",
    "DeliveryStatus",
    "Health",
    "LLMGateway",
    "LLMInvalidOutput",
    "LLMQuotaExhausted",
    "LLMUnavailable",
    "MoneyMode",
    "OrderLine",
    "OrderRecord",
    "OrderSummary",
    "OutboundReply",
    "Payment",
    "PortError",
    "RecordsUnavailable",
    "RefundGateway",
    "RefundGatewayUnavailable",
    "RefundInstruction",
    "RefundResult",
    "RefundStatus",
    "ReplyChannel",
    "ReplyUndeliverable",
    "ShipmentEvent",
    "ShipmentKind",
    "StructuredReply",
    "StructuredRequest",
    "TicketText",
]

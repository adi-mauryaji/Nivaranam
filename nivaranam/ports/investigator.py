"""`CaseInvestigator`: read a ticket with its records and state the claim.

This is the only port a model sits behind, and it is written to make the
model's influence as small as it can be: it chooses a claim type and names
line items, and that is all. The amount is computed from the records by
`policy/`, which never sees this type.

This port has no lifecycle methods. Its adapters hold no connection of their
own -- a model-backed one is handed an `LLMGateway` that does.
"""

from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from nivaranam.ports.commerce import OrderRecord, ShipmentEvent


class ClaimType(str, Enum):
    """The eight things a ticket can be claiming, and nothing else.

    Mirrors `policy.types.ClaimType` by value. The two cannot be the same
    object -- `policy/` imports no package at all -- so `pipeline/mapping.py`
    converts by value and a test pins the two lists together.
    """

    NOT_DELIVERED = "not_delivered"
    DUPLICATE_CHARGE = "duplicate_charge"
    CANCELLED_NOT_REFUNDED = "cancelled_not_refunded"
    RETURNED_NOT_REFUNDED = "returned_not_refunded"
    DAMAGED_OR_WRONG_ITEM = "damaged_or_wrong_item"
    CHANGED_MIND = "changed_mind"
    STATUS_QUESTION = "status_question"
    OTHER = "other"


class TicketText(BaseModel):
    """The customer's words. Untrusted, and labelled as such by its type.

    Nothing in `policy/` can accept this type, because `policy/` imports
    nothing from here. That is the structural reason the rules cannot read
    the customer's text, rather than a rule saying they must not.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: str = ""
    body: str


class CaseFile(BaseModel):
    """The records as they were at assessment time, kept so a decision can be explained."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    customer_ref: str
    order_ref: str | None = None
    order: OrderRecord | None = None
    shipment_events: tuple[ShipmentEvent, ...] = ()
    #: True when the store could not be reached. The investigator must not
    #: treat missing records as an absent order.
    records_unavailable: bool = False


class ClaimAssessment(BaseModel):
    """What the investigator says is being claimed.

    Does not expose: an amount, an approval, or a confidence score. A model's
    stated confidence is not calibrated, so nothing downstream may depend on
    it -- and there is no field here for it to arrive in.

    `contradiction` and `needs_human` can only make the outcome stricter.
    There is no field that makes it looser; that is checked by a property test
    over the whole input space, not asserted here.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_type: ClaimType
    order_ref: str | None = None
    line_item_ids: tuple[str, ...] = ()
    contradiction: bool = False
    needs_human: bool = False
    #: For a reviewer to read. Never parsed, never matched on, never shown to
    #: the customer -- the reply is rendered from a template instead.
    summary: str = Field(default="", max_length=1000)


@runtime_checkable
class CaseInvestigator(Protocol):
    def assess(self, case: CaseFile, ticket: TicketText) -> ClaimAssessment: ...

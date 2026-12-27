"""Value types the policy reasons about.

Standard library only, by the import rule in the blueprint's package table:
`policy/` must stay importable and testable with no dependency at all, so it
cannot reach into `ports/`, which uses pydantic. The pipeline maps port types
onto these (vault ADR-007).

Every amount is whole paise as an `int`. There is no float anywhere in this
package, and `currency` travels with the amount so a bare number can never be
reinterpreted.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class ClaimType(Enum):
    """The eight things a ticket can be claiming.

    Four are provable from records, one is not provable at all, and three
    involve no money. The model picks one of these and nothing else.
    """

    NOT_DELIVERED = "not_delivered"
    DUPLICATE_CHARGE = "duplicate_charge"
    CANCELLED_NOT_REFUNDED = "cancelled_not_refunded"
    RETURNED_NOT_REFUNDED = "returned_not_refunded"
    DAMAGED_OR_WRONG_ITEM = "damaged_or_wrong_item"
    CHANGED_MIND = "changed_mind"
    STATUS_QUESTION = "status_question"
    OTHER = "other"


class Outcome(Enum):
    """Where a ticket ends up."""

    REFUND = "refund"
    DENY = "deny"
    INFORM = "inform"
    HUMAN = "human"


@dataclass(frozen=True, slots=True)
class OrderLine:
    """One line of an order, as the store's records report it."""

    line_id: str
    amount_paise: int


@dataclass(frozen=True, slots=True)
class Payment:
    """One payment against an order.

    Only captured payments are money that actually moved, so only those count
    towards a duplicate charge or towards H3's ceiling.
    """

    payment_ref: str
    amount_paise: int
    captured: bool = True


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """What the store knows about one order.

    `refunded_paise` and `refunded_line_ids` include refunds made outside
    Nivaranam, by store staff. H3 would be unsound without them.
    """

    tenant_id: str
    order_ref: str
    customer_ref: str
    currency: str
    lines: tuple[OrderLine, ...] = field(default=())
    captured_paise: int = 0
    refunded_paise: int = 0
    refunded_line_ids: tuple[str, ...] = field(default=())
    payments: tuple[Payment, ...] = field(default=())
    promised_delivery_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_before_dispatch: bool = False
    return_logged_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Claim:
    """Who is asking, about which order, as the ticket states it.

    `customer_ref` is only as trustworthy as whoever asserted it. H1 inherits
    that weakness and the blueprint says so; verified identity is a Phase 7
    prerequisite.

    `order_ref` is `None` when the ticket named no order at all, which is
    common: people write in before they look it up. That is a different thing
    from an order that does not exist, and the policy answers it differently.
    There is deliberately no `body` here -- the policy never reads the
    customer's words, and this type is where that is enforced rather than
    remembered.
    """

    tenant_id: str
    customer_ref: str
    order_ref: str | None


@dataclass(frozen=True, slots=True)
class Assessment:
    """What the model said, reduced to the only fields policy may read.

    There is deliberately no amount, no approval and no confidence score. A
    model's stated confidence is not calibrated, so nothing here may depend on
    it. `contradiction` and `needs_human` can only make the outcome stricter.
    """

    claim_type: ClaimType
    line_item_ids: tuple[str, ...] = field(default=())
    contradiction: bool = False
    needs_human: bool = False


@dataclass(frozen=True, slots=True)
class CustomerHistory:
    """What this customer has already been refunded, read fresh every time.

    Deliberately not cached: a stale count would let a fourth refund through.
    """

    refunds_in_window: int = 0
    unprovable_refunds_in_window: int = 0


@dataclass(frozen=True, slots=True)
class StoreDay:
    """The store's spend today on claims the records cannot prove (S2)."""

    unprovable_refunded_today_paise: int = 0


@dataclass(frozen=True, slots=True)
class PolicyLimits:
    """The numbers policy uses, from one `policy_version` row.

    Defaults are the blueprint's placeholders, which it marks as assumptions
    until a real store supplies its own. They are data, never code: changing
    one adds a row, it does not edit this class.
    """

    version: str = "p0-placeholder"
    auto_refund_ceiling_paise: int = 200_000
    unprovable_ceiling_paise: int = 50_000
    unprovable_daily_store_cap_paise: int = 500_000
    unprovable_window_days: int = 90
    damage_claim_window_days: int = 7
    customer_refund_window_days: int = 90
    max_refunds_in_window: int = 3
    not_delivered_grace_days: int = 3

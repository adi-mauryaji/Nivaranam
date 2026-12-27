"""Value types the policy reasons about.

Standard library only, by the import rule in the blueprint's package table:
`policy/` must stay importable and testable with no dependency at all, so it
cannot reach into `ports/`, which uses pydantic. The pipeline maps port types
onto these.

Every amount is whole paise as an `int`. There is no float anywhere in this
package, and `currency` travels with the amount so a bare number can never be
reinterpreted.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class OrderLine:
    """One line of an order, as the store's records report it."""

    line_id: str
    amount_paise: int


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


@dataclass(frozen=True, slots=True)
class Claim:
    """Who is asking, about which order, as the ticket states it.

    `customer_ref` is only as trustworthy as whoever asserted it. H1 inherits
    that weakness and the blueprint says so; verified identity is a Phase 7
    prerequisite.
    """

    tenant_id: str
    customer_ref: str
    order_ref: str

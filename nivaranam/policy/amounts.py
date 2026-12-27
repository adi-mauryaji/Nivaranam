"""Computing refundable amounts from records (hard rule H2)."""

from nivaranam.policy.types import OrderRecord


class UnknownLineItem(Exception):
    """A line item was named that this order does not contain.

    Refused rather than ignored: a silently dropped line id would turn a
    model that names nonsense into a smaller, plausible-looking refund.
    """


def unknown_lines(order: OrderRecord, line_item_ids: tuple[str, ...]) -> tuple[str, ...]:
    """Named lines this order does not have, in a stable order.

    Separate from `amount_for_lines` because it has to be asked for **every**
    claim type, not only the ones whose figure is the sum of the named lines.
    A `duplicate_charge` takes its amount from the payments and a
    `cancelled_not_refunded` from what is still held, so neither used to look
    at the line ids at all -- and an invented one rode along onto the decision
    and into a refund line worth zero paise.

    Found by M1. The symptom was a crash rather than an overpayment, because
    a zero-paise refund line hits a CHECK constraint, but a model naming
    something that does not exist has to be answered by the policy and
    answered the same way whatever it says it is claiming.
    """
    known = {line.line_id for line in order.lines}
    return tuple(sorted({line_id for line_id in line_item_ids if line_id not in known}))


def amount_for_lines(order: OrderRecord, line_item_ids: tuple[str, ...]) -> int:
    """Total, in paise, of the named lines of this order.

    Repeats are counted once, because the line is the unit that gets refunded
    (H4) and naming it twice cannot make it worth more.
    """
    by_id = {line.line_id: line for line in order.lines}
    chosen = dict.fromkeys(line_item_ids)

    unknown = [line_id for line_id in chosen if line_id not in by_id]
    if unknown:
        raise UnknownLineItem(
            f"order {order.order_ref} has no line item(s): {', '.join(sorted(unknown))}"
        )

    return sum(by_id[line_id].amount_paise for line_id in chosen)

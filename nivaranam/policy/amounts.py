"""Computing refundable amounts from records (hard rule H2)."""

from nivaranam.policy.types import OrderRecord


class UnknownLineItem(Exception):
    """A line item was named that this order does not contain.

    Refused rather than ignored: a silently dropped line id would turn a
    model that names nonsense into a smaller, plausible-looking refund.
    """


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

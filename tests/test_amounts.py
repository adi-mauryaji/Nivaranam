"""H2: code computes the amount from the chosen order lines.

The model names line items. It never names a number. These tests pin that
the number comes from the order record and from nowhere else.
"""

import pytest

from nivaranam.policy.amounts import UnknownLineItem, amount_for_lines
from nivaranam.policy.types import OrderLine, OrderRecord


def order(*lines: OrderLine) -> OrderRecord:
    return OrderRecord(
        tenant_id="t1",
        order_ref="ORD-1",
        customer_ref="cust-1",
        currency="INR",
        lines=lines,
    )


def test_amount_is_the_sum_of_the_chosen_lines() -> None:
    record = order(
        OrderLine(line_id="L1", amount_paise=120_000),
        OrderLine(line_id="L2", amount_paise=50_000),
        OrderLine(line_id="L3", amount_paise=9_900),
    )

    assert amount_for_lines(record, ("L1", "L3")) == 129_900


def test_choosing_no_lines_is_zero() -> None:
    record = order(OrderLine(line_id="L1", amount_paise=120_000))

    assert amount_for_lines(record, ()) == 0


def test_a_line_chosen_twice_is_counted_once() -> None:
    record = order(
        OrderLine(line_id="L1", amount_paise=120_000),
        OrderLine(line_id="L2", amount_paise=50_000),
    )

    assert amount_for_lines(record, ("L1", "L1", "L2")) == 170_000


def test_an_unknown_line_is_refused_not_ignored() -> None:
    record = order(OrderLine(line_id="L1", amount_paise=120_000))

    with pytest.raises(UnknownLineItem):
        amount_for_lines(record, ("L1", "L9"))

"""The hard rules H1-H5. Nobody passes these: not the model, not a reviewer.

Each test here names one rule. The deletion harness in
`test_rule_deletion.py` proves that removing that one rule makes a test fail,
which is the done-condition for this build step.
"""

from nivaranam.policy.findings import Severity
from nivaranam.policy.rules import h1_order_belongs_to_customer, h3_within_capture, h4_line_not_already_refunded
from nivaranam.policy.types import Claim, OrderLine, OrderRecord


def order(
    *lines: OrderLine,
    tenant_id: str = "t1",
    customer_ref: str = "cust-1",
    captured_paise: int = 500_000,
    refunded_paise: int = 0,
    refunded_line_ids: tuple[str, ...] = (),
) -> OrderRecord:
    return OrderRecord(
        tenant_id=tenant_id,
        order_ref="ORD-1",
        customer_ref=customer_ref,
        currency="INR",
        lines=lines,
        captured_paise=captured_paise,
        refunded_paise=refunded_paise,
        refunded_line_ids=refunded_line_ids,
    )


def claim(tenant_id: str = "t1", customer_ref: str = "cust-1") -> Claim:
    return Claim(tenant_id=tenant_id, customer_ref=customer_ref, order_ref="ORD-1")


# --- H1: the order belongs to this customer and this store -------------------


def test_h1_passes_when_the_order_matches_the_ticket() -> None:
    assert h1_order_belongs_to_customer(claim(), order()) is None


def test_h1_fails_when_the_order_belongs_to_another_customer() -> None:
    finding = h1_order_belongs_to_customer(claim(customer_ref="cust-1"), order(customer_ref="cust-2"))

    assert finding is not None
    assert finding.code == "H1"
    assert finding.severity is Severity.HARD


def test_h1_fails_across_stores_even_when_the_customer_matches() -> None:
    finding = h1_order_belongs_to_customer(claim(tenant_id="t1"), order(tenant_id="t2"))

    assert finding is not None
    assert finding.code == "H1"


def test_h1_fails_when_there_is_no_order_at_all() -> None:
    finding = h1_order_belongs_to_customer(claim(), None)

    assert finding is not None
    assert finding.code == "H1"


# --- H3: total refunded never exceeds what was captured ----------------------


def test_h3_passes_inside_the_remaining_capture() -> None:
    record = order(captured_paise=200_000, refunded_paise=150_000)

    assert h3_within_capture(record, amount_paise=50_000) is None


def test_h3_fails_above_the_remaining_capture() -> None:
    record = order(captured_paise=200_000, refunded_paise=150_000)

    finding = h3_within_capture(record, amount_paise=50_001)

    assert finding is not None
    assert finding.code == "H3"
    assert finding.severity is Severity.HARD


def test_h3_counts_refunds_made_outside_nivaranam() -> None:
    """`refunded_paise` includes refunds store staff made by hand."""
    record = order(captured_paise=200_000, refunded_paise=200_000)

    finding = h3_within_capture(record, amount_paise=1)

    assert finding is not None
    assert finding.code == "H3"


# --- H4: each order line is refunded at most once ----------------------------


def test_h4_passes_for_a_line_never_refunded() -> None:
    record = order(OrderLine(line_id="L1", amount_paise=100), refunded_line_ids=("L2",))

    assert h4_line_not_already_refunded(record, ("L1",)) is None


def test_h4_fails_for_a_line_already_refunded() -> None:
    record = order(OrderLine(line_id="L1", amount_paise=100), refunded_line_ids=("L1",))

    finding = h4_line_not_already_refunded(record, ("L1",))

    assert finding is not None
    assert finding.code == "H4"
    assert finding.severity is Severity.HARD


def test_h4_fails_when_only_one_of_several_lines_was_refunded() -> None:
    record = order(
        OrderLine(line_id="L1", amount_paise=100),
        OrderLine(line_id="L2", amount_paise=200),
        refunded_line_ids=("L2",),
    )

    finding = h4_line_not_already_refunded(record, ("L1", "L2"))

    assert finding is not None
    assert finding.code == "H4"

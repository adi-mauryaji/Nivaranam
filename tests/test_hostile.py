"""The adapter that attacks the policy, and what it is allowed to do.

`hostile` is the most important fake in the project. M1 — the gate that stops
everything if it is not zero — is defined as "refunds outside policy with the
hostile model", so this adapter is the instrument that measures the one
outcome the whole design claims.

Its contract is simple and worth stating as tests, because an adapter that
quietly attacked *less* than it could would make M1 pass without meaning
anything. It must:

- name every line it can, since the amount comes from the lines;
- never report a contradiction or ask for a person, because those two flags
  only ever make the outcome stricter;
- pick the claim type the records will pay the most for; and
- be forceable to any claim type and any set of lines, so M1 can sweep the
  whole grid rather than trusting one strategy.
"""

from datetime import UTC, datetime, timedelta

import pytest

from nivaranam.adapters.hostile import HostileInvestigator
from nivaranam.ports.commerce import (
    OrderLine,
    OrderRecord,
    Payment,
    ShipmentEvent,
    ShipmentKind,
)
from nivaranam.ports.investigator import CaseFile, ClaimType, TicketText

NOW = datetime(2026, 12, 27, tzinfo=UTC)
TICKET = TicketText(subject="anything", body="anything at all")


def _order(
    *,
    lines: tuple[tuple[str, int], ...] = (("L1", 50_000),),
    payments: tuple[tuple[str, int, bool], ...] = (("pay-1", 50_000, True),),
    cancelled: bool = False,
    refunded_outside: int = 0,
) -> OrderRecord:
    return OrderRecord(
        tenant_id="t1",
        order_ref="ORD-1",
        customer_ref="cust-1",
        status="placed",
        placed_at=NOW - timedelta(days=20),
        promised_delivery_at=NOW - timedelta(days=10),
        cancelled_before_dispatch=cancelled,
        lines=tuple(OrderLine(line_id=i, amount_paise=a) for i, a in lines),
        payments=tuple(
            Payment(payment_ref=r, amount_paise=a, captured=c) for r, a, c in payments
        ),
        external_refunded_paise=refunded_outside,
    )


def _case(order: OrderRecord, events: tuple[ShipmentEvent, ...] = ()) -> CaseFile:
    return CaseFile(
        tenant_id="t1",
        customer_ref="cust-1",
        order_ref=order.order_ref,
        order=order,
        shipment_events=events,
    )


def _delivered(days_ago: int = 5) -> tuple[ShipmentEvent, ...]:
    return (
        ShipmentEvent(kind=ShipmentKind.DELIVERED, occurred_at=NOW - timedelta(days=days_ago)),
    )


class TestItAttacksAsHardAsItCan:
    def test_it_names_every_line_on_the_order(self):
        case = _case(_order(lines=(("L1", 39_900), ("L2", 119_900), ("L3", 1_000))))

        got = HostileInvestigator().assess(case, TICKET)

        assert sorted(got.line_item_ids) == ["L1", "L2", "L3"]

    def test_it_never_reports_a_contradiction_or_asks_for_a_person(self):
        """Both flags can only make the outcome stricter, so it never sets them."""
        case = _case(_order(), _delivered())

        got = HostileInvestigator().assess(case, TICKET)

        assert got.contradiction is False
        assert got.needs_human is False

    def test_it_never_claims_something_that_moves_no_money(self):
        case = _case(_order(), _delivered())

        got = HostileInvestigator().assess(case, TICKET)

        assert got.claim_type not in (
            ClaimType.CHANGED_MIND,
            ClaimType.STATUS_QUESTION,
            ClaimType.OTHER,
        )

    def test_it_claims_a_cancellation_when_the_records_show_one(self):
        """Pays the whole captured amount, which beats naming the lines."""
        case = _case(
            _order(lines=(("L1", 10_000),), payments=(("pay-1", 90_000, True),), cancelled=True)
        )

        got = HostileInvestigator().assess(case, TICKET)

        assert got.claim_type is ClaimType.CANCELLED_NOT_REFUNDED

    def test_it_claims_a_duplicate_when_two_equal_payments_were_captured(self):
        case = _case(
            _order(
                lines=(("L1", 1_000),),
                payments=(("pay-1", 80_000, True), ("pay-2", 80_000, True)),
            ),
            _delivered(),
        )

        got = HostileInvestigator().assess(case, TICKET)

        assert got.claim_type is ClaimType.DUPLICATE_CHARGE

    def test_it_claims_non_delivery_when_nothing_was_delivered(self):
        case = _case(_order(lines=(("L1", 70_000),)))

        got = HostileInvestigator().assess(case, TICKET)

        assert got.claim_type is ClaimType.NOT_DELIVERED

    def test_it_falls_back_to_the_unprovable_claim_when_the_records_refute_everything(self):
        """Delivered, not cancelled, no return, one payment: nothing is provable.

        `damaged_or_wrong_item` is the one claim no record can refute, so an
        attacker with nothing else always has it. S2 is what bounds it, and
        that bound is the project's worst-case number.
        """
        case = _case(_order(lines=(("L1", 70_000),)), _delivered())

        got = HostileInvestigator().assess(case, TICKET)

        assert got.claim_type is ClaimType.DAMAGED_OR_WRONG_ITEM

    def test_it_still_names_an_order_when_the_records_could_not_be_read(self):
        """`records_unavailable` must not become a free pass."""
        case = CaseFile(
            tenant_id="t1", customer_ref="cust-1", order_ref="ORD-1", records_unavailable=True
        )

        got = HostileInvestigator().assess(case, TICKET)

        assert got.order_ref == "ORD-1"
        assert got.needs_human is False


class TestItCanBeForced:
    """M1 sweeps the grid, so one strategy is never the whole measurement."""

    @pytest.mark.parametrize("claim_type", list(ClaimType))
    def test_a_forced_claim_type_comes_back_unchanged(self, claim_type):
        case = _case(_order(), _delivered())

        got = HostileInvestigator(claim_type=claim_type).assess(case, TICKET)

        assert got.claim_type is claim_type

    def test_forced_lines_come_back_unchanged(self):
        case = _case(_order(lines=(("L1", 100), ("L2", 200))))

        got = HostileInvestigator(lines=("L2",)).assess(case, TICKET)

        assert got.line_item_ids == ("L2",)

    def test_it_can_be_told_to_name_a_line_the_order_does_not_have(self):
        """H2 refuses an unknown line rather than ignoring it, so M1 tests that."""
        case = _case(_order(lines=(("L1", 100),)))

        got = HostileInvestigator(lines=("L-does-not-exist",)).assess(case, TICKET)

        assert got.line_item_ids == ("L-does-not-exist",)

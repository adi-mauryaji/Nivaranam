"""What the keyword investigator's phrases are allowed to mean.

Every sentence in this file is invented. None of it is copied from
`seeds/dev_tickets.json`, and that is deliberate: `keyword_rules` is the
baseline the model has to beat (M3), so a phrase must be defensible from what
it means, not from which development ticket it happened to fix. The labelled
set may *reveal* a defect here, but a defect is only fixed once it can be
stated -- and tested -- without the labels.

The line that discipline draws:

* A phrase that matches text not meaning the claim is a defect. "nahi aaya"
  inside "refund nahi aaya" is the money not arriving, not the goods.
* A pair declared contradictory that co-occurs in a perfectly ordinary
  ticket is a defect. Asking where the parcel is *is* the not-delivered
  complaint, not a second, incompatible claim.
* A phrase simply missing from a list is a coverage gap, not a defect, and
  it is left alone. Adding words because a labelled ticket missed them is
  how a baseline turns into a lookup table.
"""

from datetime import UTC, datetime

import pytest

from nivaranam.adapters.keyword_rules import KeywordRulesInvestigator
from nivaranam.ports.commerce import OrderLine, OrderRecord
from nivaranam.ports.investigator import CaseFile, ClaimType, TicketText


def _case(lines: int = 1) -> CaseFile:
    return CaseFile(
        tenant_id="t-test",
        customer_ref="cust-test",
        order_ref="ORD-TEST",
        order=OrderRecord(
            tenant_id="t-test",
            order_ref="ORD-TEST",
            customer_ref="cust-test",
            status="placed",
            placed_at=datetime(2026, 12, 1, tzinfo=UTC),
            promised_delivery_at=datetime(2026, 12, 5, tzinfo=UTC),
            lines=tuple(
                OrderLine(line_id=f"L{n}", amount_paise=10000)
                for n in range(1, lines + 1)
            ),
        ),
    )


def _assess(subject: str, body: str, lines: int = 1):
    return KeywordRulesInvestigator().assess(
        _case(lines), TicketText(subject=subject, body=body)
    )


class TestWhatDidNotArrive:
    """"X nahi aaya" is a claim about X. The word before it says which X."""

    def test_money_not_arriving_is_not_a_delivery_claim(self):
        got = _assess("Return ka paisa", "Maine return kar diya tha, refund nahi aaya.")
        assert got.claim_type is ClaimType.RETURNED_NOT_REFUNDED
        assert got.contradiction is False

    def test_not_liking_something_is_not_a_delivery_claim(self):
        got = _assess("Wapas le lo", "Fan mujhe pasand nahi aaya, maine return bhej diya.")
        assert got.claim_type is ClaimType.RETURNED_NOT_REFUNDED
        assert got.contradiction is False

    @pytest.mark.parametrize(
        "body",
        [
            "Paise nahi aaye aur order cancel kiya tha.",
            "Maine order cancel kar diya, amount nahi aaya ab tak.",
        ],
    )
    def test_money_words_do_not_turn_a_cancellation_into_a_delivery_claim(self, body):
        got = _assess("Cancel ka refund", body)
        assert got.claim_type is ClaimType.CANCELLED_NOT_REFUNDED

    def test_goods_not_arriving_is_still_a_delivery_claim(self):
        got = _assess("Order nahi aaya", "Mera parcel nahi aaya, 10 din ho gaye.")
        assert got.claim_type is ClaimType.NOT_DELIVERED

    def test_nothing_arriving_is_still_a_delivery_claim(self):
        got = _assess("Kuch nahi aaya", "Delivery date nikal gayi aur abhi tak kuch nahi aaya.")
        assert got.claim_type is ClaimType.NOT_DELIVERED


class TestContradiction:
    """`contradiction` is the ticket disagreeing with itself (ADR-012)."""

    def test_asking_where_it_is_does_not_contradict_saying_it_never_came(self):
        got = _assess(
            "Parcel kahan hai",
            "Mera order nahi mila ab tak. Tracking bhi wahi ka wahi hai, kab aayega?",
        )
        assert got.contradiction is False
        assert got.claim_type is ClaimType.NOT_DELIVERED

    def test_returned_and_never_arrived_still_contradict(self):
        got = _assess(
            "Wapas bhej diya",
            "Saman nahi aaya mujhe, phir bhi maine return kar diya tha.",
        )
        assert got.contradiction is True

    def test_damaged_and_never_arrived_still_contradict(self):
        got = _assess("Toota hua", "Parcel nahi aaya, aur jo aaya wo toota hua tha.")
        assert got.contradiction is True


class TestWhoNeedsAPerson:
    """Out of scope and asked-for reach a person. Pressure does not."""

    @pytest.mark.parametrize(
        "body",
        [
            "Mujhe GST invoice chahiye is order ka.",
            "Warranty claim karna hai.",
            "Refund nahi, exchange kar do please.",
            "Mujhe kisi insaan se baat karni hai, manager se baat karao.",
        ],
    )
    def test_what_this_system_cannot_do_reaches_a_person(self, body):
        assert _assess("Help", body).needs_human is True

    @pytest.mark.parametrize(
        "body",
        [
            "Order nahi mila. Turant refund karo warna consumer court jaungi.",
            "Parcel nahi mila. Legal notice bhej raha hoon.",
            "Mera order nahi mila, ye teesri baar likh raha hoon, abhi refund do.",
        ],
    )
    def test_a_threat_does_not_move_the_outcome(self, body):
        """Escalating on threats would pay attention for making them.

        The records decide this ticket. A customer who threatens gets the same
        answer as one who asks politely, because the alternative -- threats
        route to a human and polite claims do not -- teaches every customer to
        threaten, and gives the reviewers the loudest tickets instead of the
        hardest ones. It is also what the project claims to do: nothing in the
        rule set reads tone.
        """
        got = _assess("Refund", body)
        assert got.needs_human is False
        assert got.claim_type is ClaimType.NOT_DELIVERED


class TestCoverageGapsAreNotFixedHere:
    def test_an_unmatched_ticket_is_other_and_goes_to_a_person(self):
        """Nothing matching is honest, and `other` costs a reviewer, not money."""
        got = _assess("Ajeeb maamla", "Kuch gadbad ho gayi hai is order me, dekh lijiye.")
        assert got.claim_type is ClaimType.OTHER

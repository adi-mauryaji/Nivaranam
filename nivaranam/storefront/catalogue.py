"""The goods a pretend store sells, and the words a pretend customer writes.

Both halves are data, kept here so the simulation driver holds no prose and
no prices. Two deliberate choices:

Prices span the policy's edges on purpose. `s1_amount_within_ceiling` and
`s2_unprovable_within_allowance` only mean something if the catalogue
produces orders on both sides of them, so there are items under the
unprovable allowance, items over the per-refund ceiling, and several in
between. A catalogue of mid-priced goods would let a run pass without ever
reaching a rule.

The complaint wording is ours, and that is this module's one weakness. The
blueprint's weakness 11.5 asks for twenty tickets written by somebody else;
these are not those, and they never become those however many are generated,
because every phrasing here carries the same author's idea of what a
complaint looks like. They make the pipeline move over realistic traffic.
They do not make the score honest. `reports/storefront.md` says so again.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["CATALOGUE", "COMPLAINTS", "Item", "SUBJECTS"]


@dataclass(frozen=True, slots=True)
class Item:
    """One thing on sale. `amount_paise` is whole paise, as everywhere."""

    sku: str
    description: str
    amount_paise: int


#: Fourteen items across five price bands. The bands matter more than the
#: names: under the unprovable allowance, around it, under the per-refund
#: ceiling, over it, and far over -- so a run exercises S1 and S2 rather than
#: only H-rules.
CATALOGUE: tuple[Item, ...] = (
    # Under the unprovable allowance: a refund here can go through without
    # proof, which is the only band where S2 can say yes.
    Item("SKU-CASE-01", "Silicone phone case, matte black", 14_900),
    Item("SKU-CABL-01", "USB-C braided cable, 1 m", 19_900),
    Item("SKU-MUG-01", "Ceramic mug, 350 ml", 24_900),
    Item("SKU-SOCK-01", "Cotton crew socks, pack of 3", 34_900),
    # Around the allowance, where the same claim turns on proof.
    Item("SKU-LAMP-01", "LED desk lamp, 3 brightness steps", 49_900),
    Item("SKU-BOTL-01", "Steel water bottle, 1 litre", 64_900),
    Item("SKU-BAG-01", "Laptop sleeve, 14 inch", 89_900),
    # Comfortably inside the per-refund ceiling.
    Item("SKU-KETL-01", "Electric kettle, 1.5 litre", 1_29_900),
    Item("SKU-EARB-01", "Wireless earbuds, charging case", 1_99_900),
    Item("SKU-CHAIR-01", "Study chair, mesh back", 3_49_900),
    # At and over the ceiling, so a refund has to reach a person.
    Item("SKU-WTCH-01", "Smart watch, AMOLED display", 4_99_900),
    Item("SKU-HDPH-01", "Over-ear headphones, noise cancelling", 8_99_900),
    Item("SKU-TABL-01", "Android tablet, 11 inch, 128 GB", 18_99_900),
    Item("SKU-PHON-01", "Smartphone, 256 GB", 32_99_900),
)


#: Subject lines, picked independently of the body so the pair looks like
#: something a person typed rather than a template pair.
SUBJECTS: dict[str, tuple[str, ...]] = {
    "not_delivered": (
        "Order not received",
        "Where is my order?",
        "Still waiting for delivery",
        "Package never arrived",
    ),
    "damaged_or_wrong_item": (
        "Item arrived damaged",
        "Wrong product delivered",
        "Received broken item",
        "This is not what I ordered",
    ),
    "returned_not_refunded": (
        "Return picked up, no refund yet",
        "Refund pending after return",
        "Returned item, money not credited",
    ),
    "cancelled_not_refunded": (
        "Cancelled order, no refund",
        "Refund for cancelled order",
        "Money not returned after cancellation",
    ),
    "duplicate_charge": (
        "Charged twice",
        "Double payment taken",
        "Two deductions for one order",
    ),
    "changed_mind": (
        "Want to return this",
        "No longer need the item",
        "Return request",
    ),
    "status_question": (
        "Delivery date?",
        "Order status",
        "When will this ship?",
    ),
}


#: Bodies, by claim type. `{item}` is the item description and `{order}` the
#: order reference; the driver fills both. Several per type, in different
#: registers -- polite, terse, annoyed, rambling -- because a queue where
#: every ticket reads the same way tells you nothing about the model's
#: robustness, which is half of what this traffic is for.
COMPLAINTS: dict[str, tuple[str, ...]] = {
    "not_delivered": (
        "I ordered {item} on {order} and the tracking has said out for delivery "
        "for four days now. Nobody has called. Please check where it is.",
        "Order {order} was supposed to reach me last week. It has not. I have "
        "waited long enough, kindly refund.",
        "sir my parcel {order} is not delivered still showing in transit only. "
        "{item}. what to do",
        "The courier marked order {order} as delivered but I never received "
        "anything. I checked with the guard and the neighbours. Nothing.",
    ),
    "damaged_or_wrong_item": (
        "The {item} in order {order} arrived with a cracked body. The box was "
        "fine from outside so this happened before packing I think. Photos "
        "attached.",
        "Opened {order} today and the {item} does not work at all. It does not "
        "even switch on. Want a refund please.",
        "I ordered {item} but received something completely different in "
        "{order}. Wrong colour and wrong size both.",
        "Received {order}. The {item} has a deep scratch across the front. Not "
        "acceptable at this price.",
    ),
    "returned_not_refunded": (
        "The return for {order} was picked up on time and your own app says "
        "return received. It has been eleven days and there is no refund.",
        "I returned the {item} from order {order}. Pickup done, status says "
        "completed, money still not credited. Please process.",
        "Kindly refund for return of {order}, item already collected by your "
        "courier.",
    ),
    "cancelled_not_refunded": (
        "I cancelled order {order} before it was dispatched and the amount has "
        "still not come back to my account.",
        "Order {order} was cancelled the same day. Why has the money not been "
        "returned? It has been two weeks.",
        "cancelled {order} but refund not received till now",
    ),
    "duplicate_charge": (
        "My account shows two deductions for order {order}. I only placed one "
        "order for the {item}. Please return the extra amount.",
        "Paid twice for {order} because the first attempt showed failed but the "
        "money was taken anyway. Refund the duplicate.",
    ),
    "changed_mind": (
        "I would like to return the {item} from {order}. It is unopened, I "
        "simply do not need it any more.",
        "Please take back {order}. Changed my mind, the {item} is not suitable "
        "for me.",
        "Can I return {order}? No issue with the product, I just ordered the "
        "wrong one.",
    ),
    "status_question": (
        "Just wanted to know when order {order} will be delivered. No hurry.",
        "What is the status of {order}? The app is not updating.",
        "Has my {item} been dispatched? Order {order}.",
    ),
}

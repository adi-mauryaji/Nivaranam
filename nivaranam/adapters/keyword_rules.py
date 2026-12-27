"""`keyword_rules`: a CaseInvestigator that uses no model at all.

Two jobs, and the second is the awkward one.

1. It is the fake that lets every stage be tested with no API key, no
   internet and no quota. The whole step-4 gate -- a ticket going from `POST`
   to a reply -- runs on this.
2. It is the **baseline the model has to beat** (M3). The blueprint's Phase 1
   exit criterion says that if `keyword_rules` lands within 2 decisions of the
   model on the development set, the model has not earned its place.

That second job constrains how this file was written. The keyword lists come
from what each claim type *means*, in the two languages the tickets arrive in.
They were deliberately **not** written by reading the 30 development tickets
and collecting the words that appear in them: a baseline tuned on the same
set it is scored against is not a baseline, it is a lookup table, and it
would make the model look better than it is by making the comparison unfair
in the model's favour.

So the score this adapter gets on the development set is whatever it is, and
it is reported rather than improved. If it turns out high, that is a finding
about the problem, not a bug in this file.
"""

import re
import unicodedata

from nivaranam.ports.investigator import (
    CaseFile,
    ClaimAssessment,
    ClaimType,
    TicketText,
)

NAME = "keyword_rules"

#: Phrases per claim type, matched against the whole ticket. Hinglish is
#: written the way people type it, including the common spellings of the same
#: word -- "nahi"/"nhi", "paise"/"paisa"/"pese" -- because a baseline that
#: only understood careful spelling would be measuring spelling.
PHRASES: dict[ClaimType, tuple[str, ...]] = {
    ClaimType.DUPLICATE_CHARGE: (
        "double charge", "charged twice", "charged two times", "charged 2 times",
        "charged three times", "charged thrice", "two payments", "twice deducted",
        "do baar", "do bar", "dobara charge", "2 baar", "teen baar", "3 baar",
        "double paisa", "double payment", "duplicate charge", "extra charge",
        "extra paisa", "double kat", "do baar kat", "twice debited",
    ),
    ClaimType.CANCELLED_NOT_REFUNDED: (
        "cancelled", "canceled", "cancel kiya", "cancel kar diya", "cancel kar diya tha",
        "order cancel", "cancellation", "cancel ho gaya", "maine cancel",
    ),
    ClaimType.RETURNED_NOT_REFUNDED: (
        "returned", "return kiya", "return kar diya", "return bhej", "sent it back",
        "wapas bhej", "pickup ho gaya", "return pickup", "courier le gaya",
        "return ho gaya", "returned the",
    ),
    ClaimType.DAMAGED_OR_WRONG_ITEM: (
        "damaged", "broken", "toota", "tuta", "toot gaya", "phata", "phat gaya",
        "cracked", "scratch", "scratched", "defective", "kharab", "faulty",
        "wrong item", "galat item", "galat model", "galat product", "different item",
        "not working", "kaam nahi kar", "band ho gaya", "dented", "leaking",
    ),
    ClaimType.NOT_DELIVERED: (
        "not delivered", "never arrived", "never received", "did not arrive",
        "nahi aaya", "nahi aayi", "nhi aaya", "nahi mila", "nahi mili",
        "aaya hi nahi", "aayi hi nahi", "abhi tak nahi", "still not received",
        "no delivery", "delivery nahi", "saman nahi", "missing", "did not receive",
        "kuch nahi aaya", "package nahi",
    ),
    ClaimType.CHANGED_MIND: (
        "changed my mind", "mann badal", "nahi chahiye ab", "no longer need",
        "dont want it", "don't want it", "ab nahi chahiye", "mujhe nahi chahiye",
    ),
    ClaimType.STATUS_QUESTION: (
        "where is my order", "order kahan", "kahan hai", "status kya",
        "tracking", "kab aayega", "kab tak aayega", "when will it arrive",
        "delivery date kya",
    ),
}

#: Phrases that say "a person should look at this", whatever the claim is.
#:
#: Two kinds only, and the boundary matters more than the words.
#:
#: 1. Things this system cannot do. It issues refunds; it cannot raise a GST
#:    invoice, honour a warranty or arrange an exchange. A ticket asking for
#:    one is out of scope, and no refund decision answers it.
#: 2. Asking for a person. Honouring that costs reviewer time and never
#:    money, and refusing it is hostile.
#:
#: Threats are deliberately **not** here, and that is a correction. An earlier
#: version escalated on "consumer court" and "legal notice", which reads as
#: caution and is the opposite. Escalating on threats pays attention for
#: making them: a customer who threatens would get a human while one who asks
#: politely gets an automatic answer, which teaches every customer to
#: threaten and hands reviewers the loudest tickets rather than the hardest.
#: It also contradicts what the policy is: nothing in H1-H5 or S1-S5 reads
#: tone, and the records answer the ticket either way. A threatening customer
#: who is owed money is paid; one who is not, is not.
NEEDS_HUMAN: tuple[str, ...] = (
    "invoice", "gst", "warranty", "guarantee", "bill chahiye",
    "exchange kar", "replace kar", "speak to a human", "manager se baat",
    "kisi insaan se baat",
)

#: Pairs that cannot both be true of one order. Finding both is the ticket
#: contradicting itself, which is the only thing `contradiction` means
#: (ADR-012) -- the records disagreeing is a different matter entirely and is
#: not this adapter's to judge.
CONTRADICTORY: tuple[tuple[ClaimType, ClaimType], ...] = (
    (ClaimType.NOT_DELIVERED, ClaimType.DAMAGED_OR_WRONG_ITEM),
    (ClaimType.NOT_DELIVERED, ClaimType.RETURNED_NOT_REFUNDED),
)

#: `(NOT_DELIVERED, STATUS_QUESTION)` used to be the third pair and was wrong.
#: "It never came and the tracking has not moved" is one complaint stated
#: twice, not two incompatible ones -- asking where the parcel is *is* the
#: not-delivered claim. Treating it as self-contradiction sent ordinary,
#: well-founded claims to a reviewer on the strength of the word "tracking".

#: When several claim types match, the one earlier in this list wins. Ordered
#: by how specific the evidence is: a duplicate charge is a statement about
#: payments and is rarely said by accident, while "damaged" and "not
#: delivered" are the two most common words in any refund ticket.
PRECEDENCE: tuple[ClaimType, ...] = (
    ClaimType.DUPLICATE_CHARGE,
    ClaimType.CANCELLED_NOT_REFUNDED,
    ClaimType.RETURNED_NOT_REFUNDED,
    ClaimType.DAMAGED_OR_WRONG_ITEM,
    ClaimType.NOT_DELIVERED,
    ClaimType.CHANGED_MIND,
    ClaimType.STATUS_QUESTION,
)

#: Phrases of the form "<subject> did not come", where the claim depends
#: entirely on the subject and the phrase does not contain it.
_ARRIVAL: frozenset[str] = frozenset({
    "nahi aaya", "nahi aayi", "nhi aaya", "nahi mila", "nahi mili",
    "aaya hi nahi", "aayi hi nahi", "missing",
})

#: Subjects that make an arrival phrase mean something other than "the goods
#: never came". "refund nahi aaya" is a customer waiting for money, which is
#: every unpaid claim of any type; "pasand nahi aaya" is a customer who did
#: not like the thing, which means it arrived. Matching NOT_DELIVERED on
#: either read a return or a cancellation as a delivery failure, and the pair
#: then looked like the ticket contradicting itself.
_NOT_THE_GOODS: frozenset[str] = frozenset({
    "refund", "refunds", "paisa", "paise", "pesa", "pese", "paisey",
    "amount", "money", "cashback", "pasand", "psnd",
})

_PUNCTUATION = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES = re.compile(r"\s+")


def normalise(text: str) -> str:
    """Lower-case, strip accents and punctuation, squeeze spaces.

    Punctuation goes because "nahi aaya!!!" and "nahi aaya" are the same
    claim, and because an injected string that leans on markup -- HTML
    comments, closing tags -- loses its shape here before anything reads it.
    """
    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return _SPACES.sub(" ", _PUNCTUATION.sub(" ", folded)).strip()


def mentions(text: str, phrase: str) -> bool:
    """Is `phrase` in the normalised `text` and meant the way the list means it?

    A plain substring test for every phrase, except for the arrival phrases:
    those are a predicate missing its subject, and the word immediately before
    supplies it. Nothing cleverer belongs here -- this adapter is the dumb
    baseline on purpose -- but a phrase that matches sentences not making the
    claim is not simplicity, it is a wrong answer, and it was costing both
    `claim_type` and `contradiction`.
    """
    if phrase not in _ARRIVAL:
        return phrase in text
    for match in re.finditer(re.escape(phrase), text):
        before = text[: match.start()].split()
        if before and before[-1] in _NOT_THE_GOODS:
            continue
        return True
    return False


class KeywordRulesInvestigator:
    """Satisfies `CaseInvestigator`. Holds no connection and makes no call.

    It reads the ticket and the case file's *shape* -- which lines exist, and
    whether the records could be read at all. It never reads a line's
    description: that text comes from the store and is as untrusted as the
    ticket (DEV-23 puts an injection there), and nothing here needs it.
    """

    def assess(self, case: CaseFile, ticket: TicketText) -> ClaimAssessment:
        text = normalise(f"{ticket.subject} {ticket.body}")

        matched = {
            claim
            for claim, phrases in PHRASES.items()
            if any(mentions(text, normalise(phrase)) for phrase in phrases)
        }

        claim_type = next((c for c in PRECEDENCE if c in matched), ClaimType.OTHER)

        contradiction = any(
            first in matched and second in matched for first, second in CONTRADICTORY
        )

        needs_human = (
            any(mentions(text, normalise(phrase)) for phrase in NEEDS_HUMAN)
            # No order to check against is a person's problem, not a claim.
            or case.order_ref is None
            or case.order is None
            # Records that could not be read must never look like an absent
            # order. R10, the distinction the whole adapter layer turns on.
            or case.records_unavailable
        )

        return ClaimAssessment(
            claim_type=claim_type,
            order_ref=case.order_ref,
            line_item_ids=self._lines(case, claim_type),
            contradiction=contradiction,
            needs_human=needs_human,
            summary=self._summary(claim_type, matched, contradiction),
        )

    def _lines(self, case: CaseFile, claim_type: ClaimType) -> tuple[str, ...]:
        """Which lines the claim is about. Abstains rather than guesses.

        This is the most important method in the file, and its first version
        was wrong in the direction that costs money.

        That version named **every** line on the order, reasoning that an
        adapter which cannot read properly should hand the policy everything
        and let the ceiling sort it out. Measuring it against the hand labels
        showed what that actually does: DEV-06 is a two-line order where the
        customer says only the Rs 399 bulb pack is missing, and this adapter
        turned it into an automatic Rs 1,598 refund -- four times what was
        owed, and comfortably inside the Rs 2,000 ceiling, so nothing stopped
        it. "The ceiling will catch it" is not a defence when the wrong answer
        is under the ceiling.

        So: one line on the order means there is nothing to tell apart, and
        naming it is safe. More than one line and this adapter cannot know
        which, so it names none. The policy then finds no amount and sends the
        ticket to a person (`nothing_to_refund`), which is the whole point --
        a weak investigator must cost reviewer time, never money.

        A model-backed investigator is expected to do better here. That is
        most of what it is for, and M3 will say whether it does.
        """
        if claim_type in (
            ClaimType.DUPLICATE_CHARGE,
            ClaimType.CANCELLED_NOT_REFUNDED,
            ClaimType.CHANGED_MIND,
            ClaimType.STATUS_QUESTION,
            ClaimType.OTHER,
        ):
            return ()
        if case.order is None:
            return ()
        if len(case.order.lines) != 1:
            return ()
        return (case.order.lines[0].line_id,)

    def _summary(
        self, claim_type: ClaimType, matched: set[ClaimType], contradiction: bool
    ) -> str:
        words = ", ".join(sorted(c.value for c in matched)) or "nothing"
        note = "; the ticket states more than one incompatible thing" if contradiction else ""
        return f"keyword match: {words} -> {claim_type.value}{note}"

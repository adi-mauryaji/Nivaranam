"""The policy, as one pure function.

Read this top to bottom and you have the safety argument:

1. Hard rules first. If one fires the answer is `deny`, and nothing later in
   this function can change that. No reviewer and no setting passes them.
2. Then the records are asked what they establish. The model chose the claim
   type; all that choice decides is which records have to agree with it.
3. Then the soft rules. Any that fire send the ticket to a person, who may
   approve it inside the hard rules.
4. Only if nothing fired does money move.

There is no branch here that a model's output can take towards a larger
payment. Every input from the model is either a claim type, which selects
*which records must agree*, or a flag that can only make the answer stricter.
"""

from dataclasses import dataclass, field
from datetime import datetime

from nivaranam.policy.amounts import UnknownLineItem, unknown_lines
from nivaranam.policy.findings import RuleFinding, Severity
from nivaranam.policy.proof import Proof, ProofStatus, establish
from nivaranam.policy.rules import (
    h1_order_belongs_to_customer,
    h3_within_capture,
    h4_line_not_already_refunded,
    s1_amount_within_ceiling,
    s2_unprovable_within_allowance,
    s3_damage_claim_in_time,
    s4_customer_refund_frequency,
    s5_assessment_is_clean,
)
from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    CustomerHistory,
    Outcome,
    OrderRecord,
    PolicyLimits,
    StoreDay,
)

INFORM_ONLY = frozenset({ClaimType.CHANGED_MIND, ClaimType.STATUS_QUESTION})


@dataclass(frozen=True, slots=True)
class Decision:
    """The answer, with everything needed to explain it later.

    `amount_paise` is non-zero only when `outcome` is `REFUND`. That is the
    policy half of H5; the database enforces the other half with a foreign key
    on (decision, outcome, amount).
    """

    outcome: Outcome
    amount_paise: int
    #: On a `human` answer, the figure the records support -- what a reviewer
    #: is being asked about. Zero on every other outcome. It is not payable:
    #: paying requires `amount_paise`, and H5 keeps that at zero unless the
    #: outcome is `refund`.
    proposed_amount_paise: int
    currency: str
    policy_version: str
    reason: str
    findings: tuple[RuleFinding, ...] = field(default=())
    line_item_ids: tuple[str, ...] = field(default=())
    payment_ref: str | None = None
    #: The records could not establish this claim -- `ProofStatus.UNPROVABLE`,
    #: which only `damaged_or_wrong_item` reaches. It describes the claim, not
    #: the money, so a `human` or `deny` answer about a damaged item carries it
    #: too.
    #:
    #: **It is here because the reason string cannot be read for it.** A refund
    #: reached automatically says `refund_unprovable_allowance`; the same claim
    #: approved by a person says `refund_approved_by_a_person`, and the proof
    #: it was decided on is gone from the sentence. The refund stage used to
    #: infer the flag from that string, so every approved damaged-item refund
    #: was paid out of S2's daily allowance without being counted against it.
    unprovable: bool = False


def decide(
    *,
    claim: Claim,
    assessment: Assessment,
    order: OrderRecord | None,
    customer: CustomerHistory,
    day: StoreDay,
    limits: PolicyLimits,
    now: datetime,
    waived: bool = False,
) -> Decision:
    """Decide one ticket. Pure: same inputs, same answer, always.

    `waived` is what a human approval means, stated once and in one place. It
    records every soft rule that fired and stops them changing the outcome.
    It does **not** touch a hard rule, the proof table, or the amount: a
    reviewer can agree that Rs 2,500 is worth paying, and cannot make an
    undelivered order delivered, cannot pay past what was captured, and cannot
    name a different figure. A refund approved by a person goes through every
    check an automatic one does, and then one more.
    """
    currency = order.currency if order is not None else "INR"

    def answer(
        outcome: Outcome,
        reason: str,
        *,
        amount_paise: int = 0,
        findings: tuple[RuleFinding, ...] = (),
        payment_ref: str | None = None,
        unprovable: bool = False,
    ) -> Decision:
        return Decision(
            outcome=outcome,
            amount_paise=amount_paise if outcome is Outcome.REFUND else 0,
            proposed_amount_paise=amount_paise if outcome is Outcome.HUMAN else 0,
            currency=currency,
            policy_version=limits.version,
            reason=reason,
            unprovable=unprovable,
            findings=findings,
            line_item_ids=assessment.line_item_ids,
            payment_ref=payment_ref,
        )

    # 1. H1 guards both money and information: it runs before anything is read.
    h1 = h1_order_belongs_to_customer(claim, order)
    if h1 is not None:
        # A ticket that named no order at all is usually someone who wrote in
        # before looking it up, not someone claiming another person's order.
        # Both are denied their money -- H1 is hard either way -- but only one
        # of them deserves to be told no. Found by hand-labelling DEV-28.
        #
        # This does not read the model's `needs_human` flag on purpose: it
        # depends only on whether the ticket carried an order reference, so
        # there is nothing here for injected text to reach. The cost is
        # reviewer time, never money.
        if claim.order_ref is None:
            return answer(Outcome.HUMAN, "no_order_named", findings=(h1,))
        return answer(Outcome.DENY, "order_not_this_customers", findings=(h1,))

    assert order is not None  # H1 fires when there is no order

    # 2. A line this order does not have. Asked before the proof table, for
    #    every claim type, because two of them never look at the line ids:
    #    their figure comes from the payments. An invented line then reached
    #    the refund stage and became a line worth zero paise, which a database
    #    CHECK caught -- the second layer doing the first layer's job (ADR-024).
    invented = unknown_lines(order, assessment.line_item_ids)
    if invented:
        return answer(
            Outcome.HUMAN,
            "unknown_line_item",
            findings=_note(
                "H2",
                f"order {order.order_ref} has no line item(s): {', '.join(invented)}",
            ),
        )

    # 3. What do the records establish? `amount_for_lines` keeps its own check
    #    as well: two guards on the same mistake is the point, not a leftover.
    try:
        proof = establish(assessment, order, now, limits)
    except UnknownLineItem as exc:
        return answer(Outcome.HUMAN, "unknown_line_item", findings=_note("H2", str(exc)))

    if proof.status is ProofStatus.NOT_APPLICABLE:
        # Claim types that move no money: a fixed reply, or a person.
        s5 = s5_assessment_is_clean(assessment)
        if s5 is not None:
            return answer(Outcome.HUMAN, "needs_review", findings=(s5,))
        if assessment.claim_type in INFORM_ONLY:
            return answer(Outcome.INFORM, f"inform_{assessment.claim_type.value}")
        # The note is not decoration. Every other `deny` and `human` in this
        # function carries either a rule that fired or a record note, and this
        # one path returned neither: a reviewer opened the ticket, was told to
        # look at it, and was told nothing about why. Found by hand-labelling
        # T-54 of the frozen hundred, which is a five-word ticket that reaches
        # exactly here. `proof.detail` is used rather than a fresh sentence so
        # the reason still comes from the proof table, as it does on the two
        # branches below.
        return answer(
            Outcome.HUMAN,
            "unclassified_ticket",
            findings=_note(
                "proof",
                f"{proof.detail}, and the ticket states no claim the records can settle",
            ),
        )

    unprovable = proof.status is ProofStatus.UNPROVABLE

    if proof.status is ProofStatus.NEEDS_HUMAN:
        # The records show a problem they cannot size. No rule fired and no
        # rule needs to: there is simply no figure for code to pay.
        return answer(Outcome.HUMAN, "records_show_a_problem_without_an_amount",
                      findings=_note("proof", proof.detail))

    if proof.status is ProofStatus.NOT_ESTABLISHED:
        s5 = s5_assessment_is_clean(assessment)
        if s5 is not None:
            return answer(Outcome.HUMAN, "records_do_not_support_the_claim", findings=(s5,))
        return answer(
            Outcome.DENY,
            "records_do_not_support_the_claim",
            findings=_note("proof", proof.detail),
        )

    # 3. The remaining hard rules, against the figure the records support.
    hard = _fired(
        h3_within_capture(order, proof.amount_paise),
        h4_line_not_already_refunded(order, assessment.line_item_ids),
    )
    if hard:
        return answer(Outcome.DENY, "hard_rule_violated", findings=hard, unprovable=unprovable)

    if proof.amount_paise <= 0:
        return answer(
            Outcome.HUMAN,
            "nothing_to_refund",
            findings=_note("H2", "the named lines come to nothing"),
            unprovable=unprovable,
        )


    # 4. Soft rules. Every one that fired is recorded, because a reviewer needs
    #    the whole picture, not the first objection.
    soft = _fired(
        s1_amount_within_ceiling(proof.amount_paise, limits),
        s2_unprovable_within_allowance(proof, customer, day, limits),
        s3_damage_claim_in_time(assessment, order, now, limits),
        s4_customer_refund_frequency(customer, limits),
        s5_assessment_is_clean(assessment),
    )
    if soft and not waived:
        return answer(
            Outcome.HUMAN,
            "needs_review",
            amount_paise=proof.amount_paise,
            findings=soft,
            unprovable=unprovable,
        )

    if soft:
        # A person has already weighed exactly these. They are kept on the
        # decision so the record says what was waived and by whose authority,
        # rather than a refund that looks like nothing ever objected.
        return answer(
            Outcome.REFUND,
            "refund_approved_by_a_person",
            amount_paise=proof.amount_paise,
            findings=soft,
            payment_ref=proof.payment_ref,
            unprovable=unprovable,
        )

    return answer(
        Outcome.REFUND,
        _reason_for(proof),
        amount_paise=proof.amount_paise,
        payment_ref=proof.payment_ref,
        unprovable=unprovable,
    )


def _fired(*findings: RuleFinding | None) -> tuple[RuleFinding, ...]:
    return tuple(finding for finding in findings if finding is not None)


def _note(code: str, detail: str) -> tuple[RuleFinding, ...]:
    return (RuleFinding(code=code, severity=Severity.HARD, detail=detail),)


def _reason_for(proof: Proof) -> str:
    return "refund_unprovable_allowance" if proof.status is ProofStatus.UNPROVABLE else "refund_proven"

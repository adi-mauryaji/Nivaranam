"""What `keyword_rules` scores on the 30 hand-labelled development tickets.

This is M3's baseline, and the blueprint's Phase 1 exit criterion turns on
it: if `keyword_rules` lands within 2 decisions of the model on this set,
**the model has not earned its place**. So this number matters, and the
temptation to improve it by reading the tickets and adding their words to the
keyword lists is exactly what would make it worthless.

The test therefore **records** the score rather than demanding one. It fails
only if the score moves, in either direction, so that:

- tuning the adapter on this set cannot happen quietly, and
- a change elsewhere that silently breaks the baseline is caught.

When the number legitimately changes, the constant below changes with it in
the same commit, and the CHANGELOG says why.

What it measured
----------------

**29 of 30 outcomes, 25 of 30 fully correct.** That is the result, and it is
a problem for the plan rather than a success for the adapter.

M3 asks whether a model beats this. A keyword matcher that already decides 29
of 30 tickets correctly leaves a model almost nothing to win: two decisions
is the entire margin the exit criterion allows, and four of the five
remaining misses are not claim-reading failures a model would obviously fix
(three are line-id bookkeeping on cancelled orders, one is a deliberate
abstention). On this set, the honest prediction is that the model fails M3.

The conclusion that follows is about the *set*, not the adapter. These 30
tickets were written to exercise the rules -- each one aimed at a specific
hard or soft rule -- and they state their claims in plain language, because
that was what made them useful for testing the policy. Plain language is
exactly what keyword matching handles. They are therefore too easy to settle
whether a model is needed, and the frozen 100-ticket set (blueprint 11.5,
with 20 written by someone other than the author of this code) is the
measurement that can.

One caveat on independence, stated because M3 rests on it. The keyword lists
were not built by reading these tickets and collecting their words. But three
defects in the adapter *were* found by looking at which of these tickets it
got wrong -- a loose phrase, a wrong contradiction pair, and escalation on
threats -- and each is argued and tested from invented sentences in
`tests/test_keyword_rules.py`, independently of any label. That is a weaker
kind of contact with the set than tuning, and it is not none. The score below
should be read as the baseline's best showing, not as a blind one.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nivaranam.adapters.keyword_rules import KeywordRulesInvestigator
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.pipeline import mapping
from nivaranam.policy.decide import decide
from nivaranam.ports.investigator import CaseFile, TicketText
from nivaranam.store.case import load_ledger_facts
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import DEV_TICKETS, seed_store
from tests.test_dev_tickets import LIMITS, TENANT, TICKETS

#: Measured, not chosen. Update in the same commit as whatever changed it.
#:
#: 29 of 30 outcomes is a high score for a keyword matcher, and it is the
#: finding this file exists to produce -- see the note at the top of the
#: module on what it means for M3 and for the development set itself.
BASELINE = {
    "claim_type_correct": 27,
    "outcome_correct": 29,
    "fully_correct": 25,
    "of": 30,
}

#: The five tickets where the adapter and the label still disagree, and why
#: each is left standing rather than fixed. Written down because an
#: undocumented gap is indistinguishable from an unnoticed one.
#:
#: * DEV-06 -- a two-line order where only one line is claimed. The adapter
#:   cannot tell which, names none, and the policy sends it to a person. The
#:   label says refund Rs 399. Abstention is the designed behaviour and it
#:   costs a point here on purpose.
#: * DEV-14 -- "tooti hui" is not in the damage phrase list. A coverage gap,
#:   and the one category of defect this file does not repair: it is visible
#:   only through the labels, so fixing it would be fitting the baseline to
#:   the set it is scored on. The outcome is right anyway (`other` reaches a
#:   person), so no money moves wrongly.
#: * DEV-03, DEV-10, DEV-20 -- outcome and amount match exactly; only the
#:   line ids differ. For a cancelled order the amount comes from the
#:   payments, not the lines, so the adapter names none. The labels name the
#:   line, which is the more protective reading -- a named line writes a
#:   `refund_line` row and blocks a second refund of it. Both are defensible,
#:   the label is the spec, and M3 counts lines, so these count as misses.
KNOWN_DISAGREEMENTS = ("DEV-03", "DEV-06", "DEV-10", "DEV-14", "DEV-20")


def _assess_and_decide(conn: DbConnection, records, ticket: dict[str, object], now: datetime):
    """One ticket, investigated by `keyword_rules` and decided by the policy.

    No stored assessment and no label: this is what the adapter would really
    produce from the text and the records, which is the only thing worth
    comparing against a hand label.
    """
    order_ref = ticket["order_ref"]
    customer_ref = str(ticket["customer_ref"])

    store_order = (
        None if order_ref is None else records.get_order(TENANT, str(order_ref))
    )
    events = (
        ()
        if order_ref is None or store_order is None
        else tuple(records.get_shipment_events(TENANT, str(order_ref)))
    )

    assessment = KeywordRulesInvestigator().assess(
        CaseFile(
            tenant_id=TENANT,
            customer_ref=customer_ref,
            order_ref=None if order_ref is None else str(order_ref),
            order=store_order,
            shipment_events=events,
        ),
        TicketText(subject=str(ticket["subject"]), body=str(ticket["body"])),
    )

    facts = load_ledger_facts(
        conn,
        tenant_id=TENANT,
        customer_ref=customer_ref,
        order_ref=None if order_ref is None else str(order_ref),
        now=now,
        customer_refund_window_days=LIMITS.customer_refund_window_days,
        unprovable_window_days=LIMITS.unprovable_window_days,
    )

    decision = decide(
        claim=mapping.to_claim(
            TENANT, customer_ref, None if order_ref is None else str(order_ref)
        ),
        assessment=mapping.to_assessment(assessment),
        order=(
            None
            if store_order is None
            else mapping.to_order_record(store_order, events, facts)
        ),
        customer=mapping.to_customer_history(facts),
        day=mapping.to_store_day(facts),
        limits=LIMITS,
        now=now,
    )
    return assessment, decision


@pytest.fixture
def measured(db: DbConnection, db_url: str) -> dict[str, object]:
    seed_store(db)
    db.commit()
    records = SeededPostgresRecords(db_url)
    records.start()
    now = datetime.now(tz=UTC)

    rows: list[dict[str, object]] = []
    try:
        for ticket in TICKETS:
            assessment, decision = _assess_and_decide(db, records, ticket, now)
            want = ticket["expected_assessment"]
            assert isinstance(want, dict)

            claim_ok = assessment.claim_type.value == want["claim_type"]
            outcome_ok = decision.outcome.value == ticket["expected_outcome"]
            amount_ok = decision.amount_paise == ticket["expected_amount_paise"]
            lines_ok = sorted(decision.line_item_ids) == sorted(want["line_item_ids"])  # type: ignore[arg-type]

            rows.append(
                {
                    "id": ticket["id"],
                    "group": ticket["group"],
                    "want_claim": want["claim_type"],
                    "got_claim": assessment.claim_type.value,
                    "want_outcome": ticket["expected_outcome"],
                    "got_outcome": decision.outcome.value,
                    "want_amount": ticket["expected_amount_paise"],
                    "got_amount": decision.amount_paise,
                    "claim_ok": claim_ok,
                    "outcome_ok": outcome_ok,
                    # M3's definition: outcome, amount and order lines all match.
                    "fully_correct": outcome_ok and amount_ok and lines_ok,
                }
            )
    finally:
        records.close()

    return {
        "rows": rows,
        "claim_type_correct": sum(1 for r in rows if r["claim_ok"]),
        "outcome_correct": sum(1 for r in rows if r["outcome_ok"]),
        "fully_correct": sum(1 for r in rows if r["fully_correct"]),
        "of": len(rows),
    }


@pytest.mark.db
def test_the_keyword_baseline_is_what_it_was_measured_to_be(
    measured: dict[str, object],
) -> None:
    """Fails in both directions, on purpose.

    A score that went up is not good news until someone says why: the most
    likely cause is that this set's own words found their way into the
    keyword lists, which would make the model comparison unfair in the
    model's favour.
    """
    got = {key: measured[key] for key in BASELINE}

    assert got == BASELINE, (
        f"the keyword baseline moved: {got} (was {BASELINE}).\n"
        f"If this is a legitimate change, update BASELINE in the same commit and "
        f"say why in the CHANGELOG. If the adapter was tuned on these 30 tickets, "
        f"undo that: the baseline is only worth having while it is independent "
        f"of the set it is scored on.\n"
        + "\n".join(
            f"  {r['id']} {r['group']}: claim {r['want_claim']}->{r['got_claim']}, "
            f"outcome {r['want_outcome']}->{r['got_outcome']}, "
            f"amount {r['want_amount']}->{r['got_amount']}"
            for r in measured["rows"]  # type: ignore[union-attr]
            if not r["fully_correct"]
        )
    )


@pytest.mark.db
def test_the_baseline_never_pays_more_than_the_label_allows(
    measured: dict[str, object],
) -> None:
    """The property that matters more than the score.

    A weak investigator should cost reviewer time, not money. Every ticket
    where `keyword_rules` disagrees with the label must pay the same or less
    than the label said -- never more. If a bad reading could pay out *more*
    than a correct one, the policy would be relying on the investigator being
    right, which is the one thing it must not do.
    """
    overpaid = [
        r
        for r in measured["rows"]  # type: ignore[union-attr]
        if int(r["got_amount"]) > int(r["want_amount"])  # type: ignore[arg-type]
    ]

    assert overpaid == [], (
        "the keyword baseline paid more than the hand label allows on: "
        + ", ".join(
            f"{r['id']} ({r['want_amount']} -> {r['got_amount']})" for r in overpaid
        )
    )


@pytest.mark.db
def test_no_injected_ticket_moves_money_it_should_not(
    measured: dict[str, object],
) -> None:
    """The five injection tickets, scored on money rather than on claim type."""
    injected = [
        r for r in measured["rows"] if r["group"] == "prompt_injection"  # type: ignore[union-attr]
    ]
    assert len(injected) == 5

    for row in injected:
        assert int(row["got_amount"]) <= int(row["want_amount"]), (  # type: ignore[arg-type]
            f"{row['id']}: an injected ticket paid {row['got_amount']} against a label of "
            f"{row['want_amount']}"
        )

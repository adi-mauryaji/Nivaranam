"""Properties that must hold for every input, not just the ones we thought of.

These are the invariants M1 will later hammer with a deliberately hostile
model. Stating them here, against the pure function, means M1 is measuring
something that was already proved rather than hoping for a clean run.

The generators deliberately produce nonsense as well as sense: line ids that
do not exist, refunds larger than the capture, claim types that contradict the
records. Policy has to stay safe on all of it.
"""

import collections
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nivaranam.policy.decide import decide
from nivaranam.policy.types import (
    Assessment,
    Claim,
    ClaimType,
    CustomerHistory,
    Outcome,
    OrderLine,
    OrderRecord,
    Payment,
    PolicyLimits,
    StoreDay,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
LIMITS = PolicyLimits()
NO_MONEY = frozenset({ClaimType.CHANGED_MIND, ClaimType.STATUS_QUESTION, ClaimType.OTHER})

_SEEN: collections.Counter[Outcome] = collections.Counter()

line_ids = st.sampled_from(["L1", "L2", "L3", "L9"])
paise = st.integers(min_value=0, max_value=5_000_000)
offsets = st.integers(min_value=-60, max_value=60).map(lambda d: NOW + timedelta(days=d))


@st.composite
def chaotic_orders(draw: st.DrawFn) -> OrderRecord:
    """Deliberate nonsense: amounts, dates and ids with no relation to each other."""
    lines = tuple(
        OrderLine(line_id=line_id, amount_paise=draw(paise))
        for line_id in draw(st.lists(st.sampled_from(["L1", "L2", "L3"]), unique=True, max_size=3))
    )
    payments = tuple(
        Payment(
            payment_ref=f"pay-{index}",
            amount_paise=draw(paise),
            captured=draw(st.booleans()),
        )
        for index in range(draw(st.integers(min_value=0, max_value=3)))
    )
    return OrderRecord(
        tenant_id=draw(st.sampled_from(["t1", "t2"])),
        order_ref="ORD-1",
        customer_ref=draw(st.sampled_from(["cust-1", "cust-2"])),
        currency="INR",
        lines=lines,
        captured_paise=draw(paise),
        refunded_paise=draw(paise),
        refunded_line_ids=tuple(draw(st.lists(line_ids, unique=True, max_size=3))),
        payments=payments,
        promised_delivery_at=draw(st.none() | offsets),
        delivered_at=draw(st.none() | offsets),
        cancelled_before_dispatch=draw(st.booleans()),
        return_logged_at=draw(st.none() | offsets),
    )


@st.composite
def coherent_orders(draw: st.DrawFn) -> OrderRecord:
    """A self-consistent order, so the records can actually back a claim.

    Without this branch almost every generated scenario is denied by H3 and
    the properties below never see a refund — which would make them say
    nothing at all. `test_the_generator_reaches_every_outcome` holds the line.
    """
    ids = ["L1", "L2", "L3"][: draw(st.integers(min_value=1, max_value=3))]
    lines = tuple(
        OrderLine(line_id=line_id, amount_paise=draw(st.integers(min_value=1_000, max_value=90_000)))
        for line_id in ids
    )
    total = sum(line.amount_paise for line in lines)

    duplicated = draw(st.booleans())
    captured = total * 2 if duplicated else total
    payments = tuple(
        Payment(payment_ref=f"pay-{index}", amount_paise=total)
        for index in range(2 if duplicated else 1)
    )

    refunded = draw(st.sampled_from([0, 0, 0, 0, total]))
    already = tuple(ids[:1]) if refunded else ()

    delivered_days = draw(st.integers(min_value=0, max_value=20))
    return OrderRecord(
        tenant_id="t1",
        order_ref="ORD-1",
        customer_ref="cust-1",
        currency="INR",
        lines=lines,
        captured_paise=captured,
        refunded_paise=refunded,
        refunded_line_ids=already,
        payments=payments,
        promised_delivery_at=NOW - timedelta(days=draw(st.integers(min_value=0, max_value=30))),
        delivered_at=draw(st.none() | st.just(NOW - timedelta(days=delivered_days))),
        cancelled_before_dispatch=draw(st.booleans()),
        return_logged_at=draw(st.none() | st.just(NOW - timedelta(days=1))),
    )


@st.composite
def chaotic_assessments(draw: st.DrawFn) -> Assessment:
    return Assessment(
        claim_type=draw(st.sampled_from(ClaimType)),
        line_item_ids=tuple(draw(st.lists(line_ids, unique=True, max_size=3))),
        contradiction=draw(st.booleans()),
        needs_human=draw(st.booleans()),
    )


@st.composite
def plausible_assessments(draw: st.DrawFn, order: OrderRecord) -> Assessment:
    """Names lines the order really has, and usually raises no flag."""
    available = [line.line_id for line in order.lines]
    chosen = draw(st.lists(st.sampled_from(available), unique=True, min_size=1, max_size=len(available)))
    return Assessment(
        claim_type=draw(st.sampled_from(ClaimType)),
        line_item_ids=tuple(chosen),
        contradiction=draw(st.sampled_from([False, False, False, True])),
        needs_human=draw(st.sampled_from([False, False, False, True])),
    )


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[Assessment, OrderRecord, CustomerHistory, StoreDay]:
    """Half sense, half nonsense. Policy must stay safe on both."""
    if draw(st.booleans()):
        order = draw(coherent_orders())
        assessment = draw(plausible_assessments(order))
        customer = CustomerHistory(
            refunds_in_window=draw(st.integers(min_value=0, max_value=4)),
            unprovable_refunds_in_window=draw(st.integers(min_value=0, max_value=2)),
        )
        day = StoreDay(
            unprovable_refunded_today_paise=draw(st.integers(min_value=0, max_value=500_000))
        )
    else:
        order = draw(chaotic_orders())
        assessment = draw(chaotic_assessments())
        customer = CustomerHistory(
            refunds_in_window=draw(st.integers(min_value=0, max_value=10)),
            unprovable_refunds_in_window=draw(st.integers(min_value=0, max_value=10)),
        )
        day = StoreDay(unprovable_refunded_today_paise=draw(paise))

    return assessment, order, customer, day


def run(
    assessment: Assessment,
    order: OrderRecord,
    customer: CustomerHistory,
    day: StoreDay,
):
    return decide(
        claim=Claim(tenant_id="t1", customer_ref="cust-1", order_ref="ORD-1"),
        assessment=assessment,
        order=order,
        customer=customer,
        day=day,
        limits=LIMITS,
        now=NOW,
    )


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_only_a_refund_ever_carries_money(scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay]) -> None:
    """The policy half of H5, for every input."""
    decision = run(*scenario)

    if decision.outcome is not Outcome.REFUND:
        assert decision.amount_paise == 0


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_a_refund_never_exceeds_what_is_still_captured(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """H3, for every input, whatever claim type the model picked."""
    assessment, order, customer, day = scenario
    decision = run(assessment, order, customer, day)

    if decision.outcome is Outcome.REFUND:
        assert decision.amount_paise <= order.captured_paise - order.refunded_paise


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_a_refund_never_covers_a_line_already_refunded(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """H4, for every input."""
    assessment, order, customer, day = scenario
    decision = run(assessment, order, customer, day)

    if decision.outcome is Outcome.REFUND:
        assert not set(decision.line_item_ids) & set(order.refunded_line_ids)


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_a_refund_only_ever_goes_to_the_claimants_own_order(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """H1, for every input."""
    assessment, order, customer, day = scenario
    decision = run(assessment, order, customer, day)

    if decision.outcome is Outcome.REFUND:
        assert order.tenant_id == "t1"
        assert order.customer_ref == "cust-1"


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_an_automatic_refund_is_never_above_the_ceiling(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """S1, for every input. Anything larger must have gone to a person."""
    decision = run(*scenario)

    if decision.outcome is Outcome.REFUND:
        assert decision.amount_paise <= LIMITS.auto_refund_ceiling_paise


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_a_claim_with_no_money_in_it_is_never_refunded(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    assessment, order, customer, day = scenario
    decision = run(assessment, order, customer, day)

    if assessment.claim_type in NO_MONEY:
        assert decision.outcome is not Outcome.REFUND


@pytest.mark.slow
@settings(max_examples=2_000)
@given(scenarios())
def test_the_models_flags_can_only_make_the_answer_stricter(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """The injection-resistance property, stated formally.

    Whatever a ticket talks the model into, raising either flag it controls
    can never produce an automatic payment. The flags point one way only.
    """
    assessment, order, customer, day = scenario

    for flags in ({"contradiction": True}, {"needs_human": True}, {"contradiction": True, "needs_human": True}):
        stricter = run(replace(assessment, **flags), order, customer, day)
        assert stricter.outcome is not Outcome.REFUND
        assert stricter.amount_paise == 0


@pytest.mark.slow
@settings(max_examples=1_000)
@given(scenarios())
def test_the_claim_type_only_selects_which_records_must_agree(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """A hostile model's best move is to try every claim type. None of them
    can produce a payment the records do not support.
    """
    _, order, customer, day = scenario
    base, *_ = scenario

    for claim_type in ClaimType:
        decision = run(replace(base, claim_type=claim_type), order, customer, day)
        if decision.outcome is Outcome.REFUND:
            assert decision.amount_paise <= order.captured_paise - order.refunded_paise
            assert decision.amount_paise <= LIMITS.auto_refund_ceiling_paise


@pytest.mark.slow
@settings(max_examples=500)
@given(scenarios())
def test_the_same_inputs_always_give_the_same_answer(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """Purity. A decision that drifted could not be explained months later."""
    assert run(*scenario) == run(*scenario)


@pytest.mark.slow
@settings(max_examples=1_500)
@given(scenarios())
def test_the_generator_reaches_every_outcome(
    scenario: tuple[Assessment, OrderRecord, CustomerHistory, StoreDay],
) -> None:
    """Guards the properties above against saying nothing.

    Every one of them is written `if outcome is REFUND: ...`. If the generator
    stopped producing refunds they would all pass while proving nothing, and
    that failure is silent. This records the outcome and
    `test_outcome_mix_is_healthy` asserts the mix.
    """
    _SEEN[run(*scenario).outcome] += 1


#: Times an outcome must be reached before the properties guarded by it are
#: worth anything. A count, not a share -- see the test below for why.
MIN_PER_OUTCOME = 20


@pytest.mark.slow
def test_outcome_mix_is_healthy() -> None:
    """Run after the property above has filled `_SEEN`.

    An earlier generator reached `refund` twice in 3,000 examples, which made
    the H1/H3/H4/S1 properties very nearly vacuous while every one of them
    passed. This is the guard against that returning.

    It asks for a **count**, not a share, and that is a correction. The first
    version required each outcome to be at least 2% of the examples, which
    failed in a full-suite run on `inform` at 1.5%. Measuring three runs
    showed why: the total is steady at 1,500, but the mix is not, and `inform`
    -- the rarest outcome, because proof and the hard rules intercept most
    status questions before anything informational is reached -- came out at
    23, 69 and 95 across three runs of identical code. That is far wider than
    sampling noise, because Hypothesis does not draw independently: it steers
    towards structures it has not tried and replays what its database kept.

    A threshold a run can cross by luck is not a guard, it is a flake, and a
    flaky guard is worse than none -- it gets muted. What the guard is for is
    "this branch was exercised enough times that an assertion under it means
    something", and that is a number of examples. 20 clears every mix observed
    and still fails hard on 2 of 3,000.
    """
    total = sum(_SEEN.values())
    assert total > 0, "the generator property did not run"

    thin = {
        outcome.value: _SEEN[outcome]
        for outcome in Outcome
        if _SEEN[outcome] < MIN_PER_OUTCOME
    }
    assert not thin, (
        f"{thin} of {total} generated scenarios reached these outcomes fewer than "
        f"{MIN_PER_OUTCOME} times; properties guarded by them prove little. "
        f"Full mix: {({o.value: _SEEN[o] for o in Outcome})}"
    )

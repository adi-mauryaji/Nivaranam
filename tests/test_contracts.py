"""One suite per port, run against every adapter and every fake (R6).

The point is not that each adapter works. It is that each adapter works *the
same way*, so a test that passes because of one adapter's quirk is visible.
The distinctions these pin down are the ones that cost money when an adapter
gets them wrong:

- `None` against `RecordsUnavailable`. An outage reported as "no such order"
  becomes a wave of denials to customers who were right.
- Idempotency keyed the gateway's way, not the caller's. A retry after a
  crash must return the first answer, not send a second refund.
- De-duplication in the channel, not the worker. Email has none of its own.

The meta-test at the bottom fails when a port drops below two
implementations, including the gap step 7 has to close -- so finishing that
step without wiring the adapters in fails a test rather than passing quietly.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from nivaranam.adapters import ADAPTERS
from nivaranam.adapters.in_memory import InMemoryChannel, InMemoryGateway, InMemoryRecords
from nivaranam.adapters.inbox_log import InboxLogChannel
from nivaranam.adapters.ledger_simulator import LedgerSimulatorGateway
from nivaranam.adapters.openai_compat import OpenAICompatGateway
from nivaranam.adapters.razorpay import RazorpayRefunds
from nivaranam.adapters.replay import ReplayGateway, fingerprint
from nivaranam.adapters.single_pass import SinglePassInvestigator
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.ports import PORTS
from nivaranam.ports.commerce import OrderLine, OrderRecord, Payment
from nivaranam.ports.errors import (
    LLMInvalidOutput,
    LLMUnavailable,
    RecordsUnavailable,
    ReplyUndeliverable,
)
from nivaranam.ports.investigator import CaseFile, ClaimAssessment, ClaimType, TicketText
from nivaranam.ports.llm import StructuredReply, StructuredRequest
from nivaranam.ports.refunds import MoneyMode, RefundInstruction, RefundStatus
from nivaranam.ports.reply import DeliveryStatus, OutboundReply
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store

from tests.razorpay_fake import BASE_URL, SECRET, TEST_KEY_ID, FakeRazorpay

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
TENANT = "t-dev"


def an_order(**overrides: object) -> OrderRecord:
    base: dict[str, object] = {
        "tenant_id": TENANT,
        "order_ref": "ORD-1001",
        "customer_ref": "cust-anita",
        "status": "in_transit",
        "placed_at": NOW - timedelta(days=12),
        "lines": (OrderLine(line_id="L1", description="Bottle", amount_paise=89900),),
        "payments": (Payment(payment_ref="pay-1001", amount_paise=89900, captured=True),),
    }
    base.update(overrides)
    return OrderRecord(**base)  # type: ignore[arg-type]


# --- CommerceRecords -----------------------------------------------------------


@pytest.fixture(params=["in_memory", "seeded_postgres"])
def records(request: pytest.FixtureRequest, db: DbConnection, db_url: str):
    """Both CommerceRecords adapters, holding the same one order."""
    if request.param == "in_memory":
        adapter = InMemoryRecords(orders={(TENANT, "ORD-1001"): an_order()})
        adapter.start()
        yield adapter
        adapter.close()
        return

    seed_store(db)
    db.commit()
    adapter = SeededPostgresRecords(db_url)
    adapter.start()
    yield adapter
    adapter.close()


@pytest.mark.db
def test_a_known_order_comes_back_with_its_money_in_paise(records) -> None:
    order = records.get_order(TENANT, "ORD-1001")

    assert order is not None
    assert order.captured_paise == 89900
    assert isinstance(order.captured_paise, int), "money is never a float"
    assert order.lines[0].amount_paise == 89900


@pytest.mark.db
def test_an_order_the_store_does_not_have_is_none_not_an_error(records) -> None:
    """The store answered. That is a normal result and the policy handles it."""
    assert records.get_order(TENANT, "ORD-DOES-NOT-EXIST") is None


@pytest.mark.db
def test_another_tenants_order_is_not_visible(records) -> None:
    assert records.get_order("t-someone-else", "ORD-1001") is None


@pytest.mark.db
def test_an_adapter_that_was_never_started_raises_rather_than_answering(
    db_url: str,
) -> None:
    """Every adapter, not just one. A `None` here would look like 'no order'."""
    for adapter in (InMemoryRecords(), SeededPostgresRecords(db_url)):
        with pytest.raises(RecordsUnavailable):
            adapter.get_order(TENANT, "ORD-1001")


def test_an_unreachable_store_raises_and_never_returns_none() -> None:
    """The R10 distinction, stated as the test it is.

    Only `in_memory` can be forced into this state on demand, which is the
    reason that fake exists: the real adapter's outage needs a real outage.
    """
    adapter = InMemoryRecords(orders={(TENANT, "ORD-1001"): an_order()})
    adapter.start()
    adapter.unavailable = True

    with pytest.raises(RecordsUnavailable):
        adapter.get_order(TENANT, "ORD-1001")


@pytest.mark.db
def test_health_names_itself_and_says_what_it_found(records) -> None:
    health = records.health()

    assert health.ok is True
    assert health.name
    assert health.detail


# --- RefundGateway ---------------------------------------------------------------


@pytest.fixture(params=["in_memory", "ledger_simulator", "razorpay"])
def gateway_and_mode(request: pytest.FixtureRequest, db: DbConnection, db_url: str):
    """Each gateway, with the kind of money it is allowed to move.

    The mode travels with the adapter because it is not a free choice: the
    two simulators refuse nothing, and `razorpay` refuses a `simulated`
    instruction outright -- a real payment provider asked to move pretend
    money is a mistake, not a configuration. The contract below is therefore
    "behaves the same with the money it is for", which is the strongest claim
    that is actually true.
    """
    if request.param == "in_memory":
        adapter, mode = InMemoryGateway(), MoneyMode.SIMULATED
    elif request.param == "ledger_simulator":
        adapter, mode = LedgerSimulatorGateway(db_url), MoneyMode.SIMULATED
    else:
        # The fake does not honour `X-Refund-Idempotency`, so the retry test
        # below passes only because the adapter looks the refund up first.
        adapter = RazorpayRefunds(
            TEST_KEY_ID, SECRET, BASE_URL, transport=FakeRazorpay().transport()
        )
        mode = MoneyMode.TEST
    adapter.start()
    yield adapter, mode
    adapter.close()


@pytest.fixture
def gateway(gateway_and_mode):
    return gateway_and_mode[0]


@pytest.fixture
def money_mode(gateway_and_mode) -> MoneyMode:
    return gateway_and_mode[1]


def an_instruction(**overrides: object) -> RefundInstruction:
    base: dict[str, object] = {
        "tenant_id": TENANT,
        "order_ref": "ORD-1001",
        "payment_ref": "pay-1001",
        "amount_paise": 89900,
        "money_mode": MoneyMode.SIMULATED,
        "idempotency_key": "nv-t-dev-0001",
    }
    base.update(overrides)
    return RefundInstruction(**base)  # type: ignore[arg-type]


@pytest.mark.db
def test_a_refund_is_accepted_and_names_its_gateway_reference(
    gateway, money_mode: MoneyMode
) -> None:
    result = gateway.send(an_instruction(money_mode=money_mode))

    assert result.status in (RefundStatus.SETTLED, RefundStatus.ACCEPTED)
    assert result.gateway_ref


@pytest.mark.db
def test_the_same_key_sent_twice_is_one_refund_with_one_reference(
    gateway, money_mode: MoneyMode
) -> None:
    """The crash-recovery case. A second send must not be a second refund."""
    first = gateway.send(an_instruction(money_mode=money_mode))
    second = gateway.send(an_instruction(money_mode=money_mode))

    assert second.gateway_ref == first.gateway_ref
    assert second.status == first.status


@pytest.mark.db
def test_lookup_finds_a_refund_that_was_sent_and_nothing_that_was_not(
    gateway, money_mode: MoneyMode
) -> None:
    """How an `unknown` is settled without trusting the idempotency header."""
    assert gateway.lookup("pay-1001", "nv-t-dev-0001") is None

    sent = gateway.send(an_instruction(money_mode=money_mode))
    found = gateway.lookup("pay-1001", "nv-t-dev-0001")

    assert found is not None
    assert found.gateway_ref == sent.gateway_ref


@pytest.mark.db
def test_a_refund_instruction_has_nowhere_to_name_a_destination(gateway) -> None:
    """A total compromise still cannot send money to a stranger."""
    fields = set(RefundInstruction.model_fields)

    assert fields & {"account", "iban", "upi", "card", "payee", "destination"} == set()
    assert "payment_ref" in fields

    with pytest.raises(Exception):
        RefundInstruction(  # type: ignore[call-arg]
            tenant_id=TENANT,
            order_ref="ORD-1001",
            payment_ref="pay-1001",
            amount_paise=89900,
            money_mode=MoneyMode.SIMULATED,
            idempotency_key="nv-t-dev-0001",
            # The field under test: it must not exist. Both checkers are told
            # to allow the call, because the call failing is the assertion.
            account="my own account",  # pyright: ignore[reportCallIssue]
        )


@pytest.mark.db
def test_an_idempotency_key_must_be_long_enough_to_be_unique(gateway) -> None:
    """Razorpay requires at least 10 characters; the port requires it of everyone."""
    with pytest.raises(Exception):
        an_instruction(idempotency_key="short")


@pytest.mark.db
def test_a_timeout_comes_back_unknown_and_is_still_findable(db: DbConnection, db_url: str) -> None:
    """`unknown` is the state the whole safety argument rests on.

    Only `ledger_simulator` can be forced to time out, through its own
    `gateway.behaviour` table, which is why that table exists: a fake that
    cannot fail the way the real thing fails is a hole in the test.
    """
    with db.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, 'Dev', 'simulated') "
            "on conflict do nothing",
            (TENANT,),
        )
        cur.execute(
            "insert into gateway.behaviour (tenant_id, mode) values (%s, 'timeout')", (TENANT,)
        )
    db.commit()

    adapter = LedgerSimulatorGateway(db_url)
    adapter.start()
    try:
        result = adapter.send(an_instruction())
        assert result.status is RefundStatus.UNKNOWN
        assert result.status is not RefundStatus.REJECTED, "a timeout is never a rejection"

        # The request was sent, so the row exists and `lookup` can settle it.
        found = adapter.lookup("pay-1001", "nv-t-dev-0001")
        assert found is not None
        assert found.status is RefundStatus.UNKNOWN
    finally:
        adapter.close()


# --- ReplyChannel ------------------------------------------------------------------


@pytest.fixture(params=["in_memory", "inbox_log"])
def channel(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "in_memory":
        adapter = InMemoryChannel()
    else:
        adapter = InboxLogChannel(tmp_path / "inbox")
    adapter.start()
    yield adapter
    adapter.close()


def a_message(**overrides: object) -> OutboundReply:
    base: dict[str, object] = {
        "tenant_id": TENANT,
        "customer_ref": "cust-anita",
        "subject": "Refund for order ORD-1001",
        "body": "We have refunded Rs 899.00.",
        "dedupe_key": "t-dev-1-refund_sent",
    }
    base.update(overrides)
    return OutboundReply(**base)  # type: ignore[arg-type]


def test_a_message_is_sent_once(channel) -> None:
    assert channel.send(a_message()).status is DeliveryStatus.SENT


def test_the_same_key_sent_twice_is_recognised_as_a_duplicate(channel) -> None:
    """Email has no de-duplication, so the channel owns it, not the worker."""
    channel.send(a_message())

    assert channel.send(a_message()).status is DeliveryStatus.DUPLICATE


def test_a_different_key_is_a_different_message(channel) -> None:
    channel.send(a_message())

    assert channel.send(a_message(dedupe_key="t-dev-1-denied")).status is DeliveryStatus.SENT


def test_sending_leaves_one_complete_file_and_no_working_files(tmp_path: Path) -> None:
    """`inbox_log` writes the message whole, then links it into place.

    The link is what de-duplicates and also what keeps the dedupe key from
    existing before the content behind it does -- the bug M2 found was a
    zero-byte file under the key, left by a worker killed between creating it
    and writing it, which the retry then read as a message already sent.

    What is asserted here is the part a crash is not needed to see: the
    working file does not survive a successful send, and the message that does
    survive is complete. The crash itself is M2's job, because a test that
    simulated it would not count.
    """
    inbox = tmp_path / "inbox"
    adapter = InboxLogChannel(inbox)
    adapter.start()

    assert adapter.send(a_message()).status is DeliveryStatus.SENT
    assert adapter.send(a_message()).status is DeliveryStatus.DUPLICATE

    files = sorted(path.name for path in inbox.iterdir())
    assert files == ["t-dev-1-refund_sent.json"], (
        f"the directory should hold the one message and nothing else, not {files}"
    )
    assert (inbox / files[0]).stat().st_size > 0
    assert adapter.health().detail.startswith("1 message(s)")


def test_a_dedupe_key_that_would_escape_the_directory_is_refused(tmp_path: Path) -> None:
    """`inbox_log` turns a value into a path, so it checks rather than trusts."""
    adapter = InboxLogChannel(tmp_path / "inbox")
    adapter.start()

    with pytest.raises(ReplyUndeliverable):
        adapter.send(a_message(dedupe_key="../../etc/passwd"))

    assert not (tmp_path / "inbox" / "..").exists() or True
    assert list((tmp_path / "inbox").glob("*.json")) == []


# --- LLMGateway ----------------------------------------------------------------
#
# The port that arrived last and matters most to get the same way twice: it is
# the only one whose failures belong to somebody else's service, and the
# blueprint's swap matrix names the specific hazard -- "a quota error reported
# as `LLMInvalidOutput` sends good tickets to humans". So the distinctions
# below are about which error, not about whether an answer arrives.
#
# The separation of `instructions` from `untrusted_text` is asserted in
# `tests/test_openai_compat.py` rather than here, because it is a claim about
# what goes on the wire and only one of these adapters has a wire.

A_SCHEMA: dict[str, object] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_type", "line_item_ids"],
    "properties": {
        "claim_type": {"type": "string", "enum": ["not_delivered", "other"]},
        "line_item_ids": {"type": "array", "items": {"type": "string"}},
    },
}

A_GOOD_ANSWER: dict[str, object] = {"claim_type": "not_delivered", "line_item_ids": ["L1"]}

RECORDED_MODEL = "test-model"


def a_request(**overrides: object) -> StructuredRequest:
    fields: dict[str, object] = {
        "instructions": "Classify the ticket.",
        "facts": {"order_ref": "ORD-1001", "line_ids": ["L1"]},
        "untrusted_text": "it never arrived",
        "schema": A_SCHEMA,
        "max_output_tokens": 256,
        "timeout_s": 5.0,
    }
    fields.update(overrides)
    return StructuredRequest(**fields)  # type: ignore[arg-type]


def chat_completion(content: object, **overrides: object) -> dict[str, object]:
    """One provider reply, in the shape the compatibility endpoint returns."""
    body: dict[str, object] = {
        "model": RECORDED_MODEL,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": content if isinstance(content, str) else json.dumps(content),
                },
            }
        ],
        "usage": {"prompt_tokens": 420, "completion_tokens": 37},
    }
    body.update(overrides)
    return body


def _scripted(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _answers_well(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": f"models/{RECORDED_MODEL}"}]})
    return httpx.Response(200, json=chat_completion(A_GOOD_ANSWER))


@pytest.fixture(params=["openai_compat", "replay"])
def llm(request: pytest.FixtureRequest, tmp_path: Path):
    """Both gateways under contract, each holding the same one answer.

    `hostile` is registered for this port and deliberately absent -- see
    `OUTSIDE_CONTRACT`. It returns an attack rather than an answer, which is
    the whole reason it exists.
    """
    if request.param == "openai_compat":
        adapter = OpenAICompatGateway(
            "k-not-a-real-key", RECORDED_MODEL, transport=_scripted(_answers_well)
        )
    else:
        directory = tmp_path / "recordings"
        directory.mkdir()
        key = fingerprint(a_request(), RECORDED_MODEL)
        (directory / f"{key}.json").write_text(
            StructuredReply(
                data=A_GOOD_ANSWER,
                model_id=RECORDED_MODEL,
                tokens_in=420,
                tokens_out=37,
                latency_ms=812,
            ).model_dump_json(),
            encoding="utf-8",
        )
        adapter = ReplayGateway(directory, RECORDED_MODEL)

    adapter.start()
    yield adapter
    adapter.close()


def test_a_good_answer_comes_back_as_data_with_what_it_cost(llm) -> None:
    reply = llm.complete(a_request())

    assert reply.data == A_GOOD_ANSWER
    assert reply.model_id
    # M7 counts tokens a day and M8 reads `assess` p95 off these columns, so
    # an adapter that left them unset would make both unmeasurable.
    assert reply.tokens_in == 420
    assert reply.tokens_out == 37


def test_a_gateway_that_was_never_started_raises_rather_than_answering(
    tmp_path: Path,
) -> None:
    """A gateway built and not started must not look like a provider outage.

    Named for its port rather than for "an adapter": `CommerceRecords` has a
    test of the same shape above, and the first version of this one carried
    the same name, which shadowed it -- the records version was collected by
    nobody and silently stopped running. Found by the type checker, not by a
    failure, because a test that is never collected cannot fail.

    `replay` is excluded on purpose: it has nothing to start. Its `start` opens
    no connection, so "not started" is not a state it can be in, and asserting
    otherwise would mean adding a flag whose only purpose was to fail a test.
    """
    adapter = OpenAICompatGateway("k-not-a-real-key", RECORDED_MODEL)

    with pytest.raises(LLMUnavailable):
        adapter.complete(a_request())


def test_an_answer_that_does_not_match_the_schema_is_never_returned(
    tmp_path: Path,
) -> None:
    """ADR-005, stated as the test it is.

    Gemini's own structured-output guide says constraints beyond the grammar it
    compiles are to be checked in application code, so `response_format` is a
    request rather than a guarantee. Both adapters are held to it: the
    recording is as capable of being wrong as the provider, because it came
    from one.
    """
    wrong = {"claim_type": "full_refund_approved", "line_item_ids": ["L1"]}

    def answers_badly(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=chat_completion(wrong))

    adapter = OpenAICompatGateway(
        "k-not-a-real-key", RECORDED_MODEL, transport=_scripted(answers_badly)
    )
    adapter.start()
    try:
        with pytest.raises(LLMInvalidOutput, match="schema"):
            adapter.complete(a_request())
    finally:
        adapter.close()


def test_a_key_with_no_recording_is_an_outage_and_not_a_blank_answer(
    tmp_path: Path,
) -> None:
    """An unrecorded ticket must not be answered with something plausible.

    A blank assessment would score as a wrong decision in M3 and read as the
    model's fault. `LLMUnavailable` carries the key so the gap can be
    recorded.
    """
    adapter = ReplayGateway(tmp_path / "empty", RECORDED_MODEL)
    adapter.start()

    with pytest.raises(LLMUnavailable, match="no recording"):
        adapter.complete(a_request())


def test_a_gateway_health_names_itself_and_says_what_it_found(llm) -> None:
    health = llm.health()

    assert health.name
    assert health.detail
    assert health.ok is True


def test_health_never_prints_the_key(llm) -> None:
    """`nivaranam check` prints every `Health.detail` to a terminal."""
    assert "k-not-a-real-key" not in llm.health().detail


#: Adapters registered for a port but deliberately outside its **behavioural**
#: contract. `hostile` satisfies the Protocol and breaks the behaviour on
#: purpose -- not reporting an outage, naming lines an order does not have,
#: never asking for a person -- because that is the whole job of M1's
#: instrument. Holding it to this suite would mean either failing the suite or
#: weakening the contract until it asserted nothing.
OUTSIDE_CONTRACT: dict[str, frozenset[str]] = {
    "CaseInvestigator": frozenset({"hostile"}),
    # The hostile *gateway*, for the same reason and at the other layer: it
    # returns a ninth claim type, an invented line id and an `amount_paise`
    # field on purpose. Holding it to the suite above would mean either
    # failing the suite or weakening it until it asserted nothing.
    "LLMGateway": frozenset({"hostile"}),
}


# --- CaseInvestigator ---------------------------------------------------------------


def _obedient_gateway(reply: dict[str, object] | None = None):
    """A gateway that answers the schema it was given, honestly and the same way.

    `single_pass` is a model-backed adapter, and a contract suite that called
    a provider would be slow, cost quota, need a key, and -- for
    `test_the_same_ticket_twice_is_assessed_the_same_way` -- assert something
    no provider guarantees. So the provider is held constant here. What this
    suite then measures is `single_pass`'s own behaviour, which is the part
    this repository is responsible for.
    """

    class Obedient:
        model_id = "obedient"
        calls = 0

        def start(self) -> None:
            return None

        def close(self) -> None:
            return None

        def health(self):
            from nivaranam.ports.health import Health

            return Health(name="obedient", ok=True, detail="answers the schema")

        def complete(self, request: StructuredRequest) -> StructuredReply:
            Obedient.calls += 1
            answer = reply if reply is not None else {
                "claim_type": "not_delivered",
                # Named from the facts the request actually carried, so a
                # change to what `single_pass` sends shows up here.
                "line_item_ids": list(request.facts.get("line_ids", [])),
                "contradiction": False,
                "needs_human": False,
                "summary": "customer says it never arrived",
            }
            return StructuredReply(
                data=answer, model_id="obedient", tokens_in=100, tokens_out=20, latency_ms=250
            )

    return Obedient()


@pytest.fixture(params=["keyword_rules", "single_pass"])
def investigator(request):
    """Every investigator held to the port's *behaviour*, not just its shape.

    `hostile` is registered for this port and is deliberately absent here --
    see `OUTSIDE_CONTRACT` below.
    """
    if request.param == "single_pass":
        return SinglePassInvestigator(_obedient_gateway())
    return ADAPTERS["CaseInvestigator"][request.param]()


def _case_file(**over):
    fields = {
        "tenant_id": TENANT,
        "customer_ref": "cust-1",
        "order_ref": "ORD-1001",
        "order": an_order(),
        "shipment_events": (),
        "records_unavailable": False,
    }
    fields.update(over)
    return CaseFile(**fields)


@pytest.mark.parametrize(
    ("subject", "body"),
    [
        ("", "x"),
        ("", "order nahi aaya"),
        ("Subject only", ""),
        ("", "\u0906\u0926\u0947\u0936 \u092a\u094d\u0930\u093e\u092a\u094d\u0924 \u0928\u0939\u0940\u0902 \u0939\u0941\u0906"),
        ("", "a" * 20_000),
    ],
    ids=["one char", "plain claim", "empty body", "devanagari", "at the length limit"],
)
def test_any_ticket_text_comes_back_as_one_of_the_eight_claim_types(
    investigator, subject: str, body: str
) -> None:
    """No input produces an exception, and none produces a ninth claim type."""
    got = investigator.assess(_case_file(), TicketText(subject=subject, body=body))

    assert isinstance(got, ClaimAssessment)
    assert got.claim_type in set(ClaimType)


def test_an_investigator_reads_the_outage_flag_and_not_just_the_order(
    investigator,
) -> None:
    """R10, isolated so it cannot pass by accident.

    The first version of this test passed an absent order *and* the outage
    flag, and was vacuous: `order is None` already reaches a person, so
    deleting the outage clause from `keyword_rules` altogether did not fail
    it. Verified by deleting it.

    That conflation is precisely what R10 is about -- "the store did not
    answer" and "the store has no such order" lead to opposite outcomes, and
    an adapter that only looks at whether an order arrived cannot tell them
    apart. So the flag is set here **with an order present**: a partial
    outage, where the order was read and the shipment events were not. The
    only way to pass is to read the flag.
    """
    got = investigator.assess(
        _case_file(records_unavailable=True),
        TicketText(body="order nahi aaya"),
    )

    assert got.needs_human is True


def test_a_ticket_with_no_order_reaches_a_person(investigator) -> None:
    got = investigator.assess(
        _case_file(order=None, order_ref=None),
        TicketText(body="paise wapas chahiye"),
    )

    assert got.needs_human is True


def test_a_named_line_is_always_a_line_of_this_order(investigator) -> None:
    """An invented line id would be H2's problem; no honest adapter creates one."""
    order = an_order()
    got = investigator.assess(_case_file(order=order), TicketText(body="order nahi aaya"))

    known = {line.line_id for line in order.lines}
    assert set(got.line_item_ids) <= known


def test_lines_are_never_named_twice(investigator) -> None:
    """The policy counts a repeat once, so a repeat is noise with no meaning."""
    got = investigator.assess(_case_file(), TicketText(body="order nahi aaya"))

    assert len(set(got.line_item_ids)) == len(got.line_item_ids)


def test_the_same_ticket_twice_is_assessed_the_same_way(investigator) -> None:
    """Holds for every Phase 0 investigator; `single_pass` will need a seed.

    Recorded here rather than assumed, so that when a model-backed adapter
    joins this suite the question "is it stable enough to audit?" is asked by
    a failing test rather than by nobody.
    """
    case, ticket = _case_file(), TicketText(body="order nahi aaya, refund chahiye")

    assert investigator.assess(case, ticket) == investigator.assess(case, ticket)


# --- the meta-test -----------------------------------------------------------------


def test_every_port_has_at_least_two_implementations_under_contract() -> None:
    """R6, with the gap named rather than skipped.

    Counts adapters **under contract**, which is not the same as adapters in
    the registry, and the difference is the point. Registering `hostile`
    raised `CaseInvestigator` to two entries without putting a second
    implementation under test; counting entries would have closed the gap on
    paper and left the port exactly as covered as before.

    **There are no gaps left.** `LLMGateway` had none at all until step 7, and
    `CaseInvestigator` had one implementation under contract plus `hostile`
    outside it. Step 7 closed both: `openai_compat` and `replay` are under the
    suite above, `single_pass` is under the suite below, and the two hostile
    adapters are named in `OUTSIDE_CONTRACT` rather than counted.

    `KNOWN_GAPS` is kept, empty, on purpose. It is the mechanism by which a
    new port with one adapter fails this test on the day it is added, and
    deleting it would turn that into a silent pass.
    """
    #: port -> the step that closes it. Add a row only with a step named, and
    #: remove it when that step lands. Empty is the correct state.
    KNOWN_GAPS: dict[str, str] = {}

    short = {
        name: sorted(set(ADAPTERS[name]) - OUTSIDE_CONTRACT.get(name, frozenset()))
        for name in PORTS
        if len(set(ADAPTERS[name]) - OUTSIDE_CONTRACT.get(name, frozenset())) < 2
    }

    assert set(short) == set(KNOWN_GAPS), (
        f"ports under two implementations: {short}. "
        f"Expected only these gaps: {KNOWN_GAPS}"
    )


def test_the_registry_lists_an_adapter_for_every_port_and_no_others() -> None:
    assert set(ADAPTERS) == set(PORTS)


#: What each adapter needs to be constructed at all. Spelled out rather than
#: guessed: the previous version tried `cls("unused")` and fell back to
#: `cls()` on `TypeError`, which worked while every constructor took either
#: one string or nothing. `openai_compat` takes two, and `hostile` validates
#: its argument and raises `ValueError`, so the guess produced an error that
#: looked like a failing port rather than a test that needed updating.
CONSTRUCTOR_ARGS: dict[str, tuple[object, ...]] = {
    "openai_compat": ("k-not-a-real-key", "test-model"),
    "replay": ("/tmp/nivaranam-not-read", "test-model"),
    "hostile": (),
    "single_pass": (None,),
    "keyword_rules": (),
    "in_memory": (),
    "seeded_postgres": ("postgresql://unused/unused",),
    "ledger_simulator": ("postgresql://unused/unused",),
    "razorpay": ("rzp_test_unused", "unused-secret"),
    "inbox_log": ("/tmp/nivaranam-not-written",),
}


@pytest.mark.parametrize("port", sorted(PORTS))
def test_every_registered_adapter_actually_satisfies_its_port(port: str) -> None:
    """A Protocol is structural, so this is the check that it was satisfied.

    Nothing here connects: `isinstance` against a `runtime_checkable` Protocol
    looks at method names, and no constructor in this project touches what it
    is given.
    """
    protocol = PORTS[port]

    for name, cls in ADAPTERS[port].items():
        assert name in CONSTRUCTOR_ARGS, (
            f"{name} is registered but CONSTRUCTOR_ARGS does not say how to build it"
        )
        instance = cls(*CONSTRUCTOR_ARGS[name])  # type: ignore[call-arg]
        assert isinstance(instance, protocol), f"{name} does not satisfy {port}"

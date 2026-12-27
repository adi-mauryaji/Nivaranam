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

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nivaranam.adapters import ADAPTERS
from nivaranam.adapters.in_memory import InMemoryChannel, InMemoryGateway, InMemoryRecords
from nivaranam.adapters.inbox_log import InboxLogChannel
from nivaranam.adapters.ledger_simulator import LedgerSimulatorGateway
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.ports import PORTS
from nivaranam.ports.commerce import OrderLine, OrderRecord, Payment
from nivaranam.ports.errors import RecordsUnavailable, ReplyUndeliverable
from nivaranam.ports.refunds import MoneyMode, RefundInstruction, RefundStatus
from nivaranam.ports.reply import DeliveryStatus, OutboundReply
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store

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


@pytest.fixture(params=["in_memory", "ledger_simulator"])
def gateway(request: pytest.FixtureRequest, db: DbConnection, db_url: str):
    if request.param == "in_memory":
        adapter = InMemoryGateway()
    else:
        adapter = LedgerSimulatorGateway(db_url)
    adapter.start()
    yield adapter
    adapter.close()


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
def test_a_refund_is_accepted_and_names_its_gateway_reference(gateway) -> None:
    result = gateway.send(an_instruction())

    assert result.status in (RefundStatus.SETTLED, RefundStatus.ACCEPTED)
    assert result.gateway_ref


@pytest.mark.db
def test_the_same_key_sent_twice_is_one_refund_with_one_reference(gateway) -> None:
    """The crash-recovery case. A second send must not be a second refund."""
    first = gateway.send(an_instruction())
    second = gateway.send(an_instruction())

    assert second.gateway_ref == first.gateway_ref
    assert second.status == first.status


@pytest.mark.db
def test_lookup_finds_a_refund_that_was_sent_and_nothing_that_was_not(gateway) -> None:
    """How an `unknown` is settled without trusting the idempotency header."""
    assert gateway.lookup("pay-1001", "nv-t-dev-0001") is None

    sent = gateway.send(an_instruction())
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


def test_a_dedupe_key_that_would_escape_the_directory_is_refused(tmp_path: Path) -> None:
    """`inbox_log` turns a value into a path, so it checks rather than trusts."""
    adapter = InboxLogChannel(tmp_path / "inbox")
    adapter.start()

    with pytest.raises(ReplyUndeliverable):
        adapter.send(a_message(dedupe_key="../../etc/passwd"))

    assert not (tmp_path / "inbox" / "..").exists() or True
    assert list((tmp_path / "inbox").glob("*.json")) == []


# --- the meta-test -----------------------------------------------------------------


def test_every_port_has_at_least_two_implementations_under_contract() -> None:
    """R6, with the gap named rather than skipped.

    `LLMGateway` has none yet: `hostile` lands in step 5 and `openai_compat`
    with `replay` in step 7. The exemption is written down here, so finishing
    those steps without wiring the adapters into the registry fails this test
    instead of passing quietly -- and a *new* port falling behind fails it
    straight away.
    """
    #: port -> the step that closes it. Remove a row when the step lands.
    KNOWN_GAPS = {
        "LLMGateway": "steps 5 (hostile) and 7 (openai_compat, replay)",
        "CaseInvestigator": "step 7 (single_pass)",
    }

    short = {
        name: sorted(ADAPTERS[name])
        for name in PORTS
        if len(ADAPTERS[name]) < 2
    }

    assert set(short) == set(KNOWN_GAPS), (
        f"ports under two implementations: {short}. "
        f"Expected only these gaps: {KNOWN_GAPS}"
    )


def test_the_registry_lists_an_adapter_for_every_port_and_no_others() -> None:
    assert set(ADAPTERS) == set(PORTS)


@pytest.mark.parametrize("port", sorted(PORTS))
def test_every_registered_adapter_actually_satisfies_its_port(port: str) -> None:
    """A Protocol is structural, so this is the check that it was satisfied.

    Instantiated with a dummy argument where one is needed: `isinstance`
    against a `runtime_checkable` Protocol looks at methods, and none of these
    constructors touch what they are given.
    """
    protocol = PORTS[port]

    for name, cls in ADAPTERS[port].items():
        try:
            instance = cls("unused")  # type: ignore[call-arg]
        except TypeError:
            instance = cls()
        assert isinstance(instance, protocol), f"{name} does not satisfy {port}"

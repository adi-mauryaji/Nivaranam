"""The `razorpay` adapter, against a provider that behaves badly on purpose.

The contract suite already proves this adapter behaves like the other two
`RefundGateway`s. What is here is the vendor-shaped half: the request it
builds, the statuses it maps, and -- most of it -- the failures it must not
round off. Two mistakes in this file would each cost real money:

- A timeout called a rejection. The reservation is released while the first
  request may still be in flight, and the next attempt pays a second time.
- A `lookup` that answers `None` because it could not find out. The stage
  reads that as "this refund never happened" and sends it again.

Nothing dials a socket. `httpx.MockTransport` answers in place of the
network, so the adapter's own request building, status mapping and paging all
run for real.
"""

import base64
import json

import httpx
import pytest

from nivaranam.adapters.razorpay import PAGE_SIZE, RazorpayRefunds
from nivaranam.ports.errors import RefundGatewayUnavailable
from nivaranam.ports.refunds import MoneyMode, RefundInstruction, RefundStatus

from tests.razorpay_fake import BASE_URL, LIVE_KEY_ID, SECRET, TEST_KEY_ID, FakeRazorpay

KEY = "nv-t-dev-00000001"


def an_instruction(**overrides: object) -> RefundInstruction:
    base: dict[str, object] = {
        "tenant_id": "t-dev",
        "order_ref": "ORD-1001",
        "payment_ref": "pay_FIKOnlyii5QGNx",
        "amount_paise": 89900,
        "money_mode": MoneyMode.TEST,
        "idempotency_key": KEY,
    }
    base.update(overrides)
    return RefundInstruction(**base)  # type: ignore[arg-type]


def a_gateway(
    fake: FakeRazorpay | None = None, key_id: str = TEST_KEY_ID
) -> tuple[RazorpayRefunds, FakeRazorpay]:
    provider = fake or FakeRazorpay()
    adapter = RazorpayRefunds(key_id, SECRET, BASE_URL, transport=provider.transport())
    adapter.start()
    return adapter, provider


def creates(provider: FakeRazorpay) -> list[httpx.Request]:
    return [r for r in provider.requests if r.method == "POST"]


class TestTheRequest:
    def test_the_amount_goes_in_paise_exactly_as_the_policy_computed_it(self) -> None:
        """No rupees, no floats, no rounding. The policy's integer or nothing."""
        adapter, provider = a_gateway()

        adapter.send(an_instruction(amount_paise=89900))

        body = json.loads(creates(provider)[0].content)
        assert body["amount"] == 89900

    def test_the_payment_is_named_in_the_path_and_the_body_names_no_destination(
        self,
    ) -> None:
        """The safety argument, checked at the wire rather than at the type."""
        adapter, provider = a_gateway()

        adapter.send(an_instruction(payment_ref="pay_FIKOnlyii5QGNx"))

        sent = creates(provider)[0]
        # **Singular.** Razorpay files a refund at
        # `POST /payments/{id}/refund` and lists them at
        # `GET /payments/{id}/refunds`; this assertion used to name the plural
        # path, and so did the adapter, and so did the fake -- three copies of
        # one mistake agreeing with each other until the sandbox answered
        # `404 no Route matched with those values`.
        assert sent.url.path.endswith("/payments/pay_FIKOnlyii5QGNx/refund")
        assert not sent.url.path.endswith("/refunds")

        flat = json.dumps(json.loads(sent.content)).lower()
        for forbidden in ("account", "ifsc", "upi", "vpa", "card", "payee", "beneficiary"):
            assert forbidden not in flat, f"{forbidden} reached the wire"

    def test_the_lookup_reads_the_plural_path_the_create_does_not_write(self) -> None:
        """The other half of the asymmetry, so the pair cannot drift again.

        One of these two paths is wrong at any moment the adapter is wrong,
        and the fake now 404s like Razorpay does -- but only a test that names
        both keeps someone from "fixing" the listing to match the create.
        """
        adapter, provider = a_gateway()

        adapter.lookup("pay_FIKOnlyii5QGNx", "nv-t-dev-00001")

        reads = [r for r in provider.requests if r.method == "GET"]
        assert reads, "the lookup sent nothing"
        assert reads[-1].url.path.endswith("/payments/pay_FIKOnlyii5QGNx/refunds")

    def test_the_key_travels_as_the_header_and_as_the_receipt(self) -> None:
        """Both, because the header alone is what the blueprint warns about."""
        adapter, provider = a_gateway()

        adapter.send(an_instruction())

        sent = creates(provider)[0]
        assert sent.headers["X-Refund-Idempotency"] == KEY
        assert json.loads(sent.content)["receipt"] == KEY

    def test_the_speed_is_the_cheap_one(self) -> None:
        """`optimum` costs the merchant a fee. Nothing here needs to be instant."""
        adapter, provider = a_gateway()

        adapter.send(an_instruction())

        assert json.loads(creates(provider)[0].content)["speed"] == "normal"

    def test_the_credentials_travel_in_the_header_and_nowhere_else(self) -> None:
        adapter, provider = a_gateway()

        adapter.send(an_instruction())

        sent = creates(provider)[0]
        expected = base64.b64encode(f"{TEST_KEY_ID}:{SECRET}".encode()).decode()
        assert sent.headers["Authorization"] == f"Basic {expected}"
        assert SECRET not in str(sent.url)
        assert SECRET not in sent.content.decode()


class TestWhatItDoesBeforeItSends:
    def test_a_repeated_key_is_not_a_second_refund_even_when_the_header_is_ignored(
        self,
    ) -> None:
        """The crash M2 causes, against the provider the blueprint describes.

        The fake ignores `X-Refund-Idempotency`, exactly as Razorpay's own
        testing guide declines to promise it will not. One refund must exist.
        """
        adapter, provider = a_gateway(FakeRazorpay(honours_the_header=False))

        first = adapter.send(an_instruction())
        second = adapter.send(an_instruction())

        assert len(provider.refunds["pay_FIKOnlyii5QGNx"]) == 1
        assert second.gateway_ref == first.gateway_ref
        assert len(creates(provider)) == 1, "the second send reached the provider"

    def test_it_says_how_it_knew_rather_than_implying_the_header_worked(self) -> None:
        adapter, _ = a_gateway()
        adapter.send(an_instruction())

        again = adapter.send(an_instruction())

        assert "receipt" in again.detail

    def test_a_different_key_on_the_same_payment_is_a_different_refund(self) -> None:
        """The lookup must match the key, not merely find any refund."""
        adapter, provider = a_gateway()

        first = adapter.send(an_instruction(idempotency_key=KEY))
        second = adapter.send(an_instruction(idempotency_key="nv-t-dev-00000002"))

        assert second.gateway_ref != first.gateway_ref
        assert len(provider.refunds["pay_FIKOnlyii5QGNx"]) == 2


class TestTheStatuses:
    @pytest.mark.parametrize(
        ("provider_says", "expected"),
        [
            ("processed", RefundStatus.SETTLED),
            ("pending", RefundStatus.ACCEPTED),
            ("failed", RefundStatus.REJECTED),
        ],
    )
    def test_the_three_statuses_razorpay_documents(
        self, provider_says: str, expected: RefundStatus
    ) -> None:
        adapter, _ = a_gateway(FakeRazorpay(status=provider_says))

        result = adapter.send(an_instruction())

        assert result.status is expected
        assert result.gateway_ref

    def test_a_status_it_does_not_recognise_is_unknown_and_keeps_the_reference(
        self,
    ) -> None:
        """Not guessed. An unrecognised word is not evidence either way, and
        the reference is kept so `lookup` has something to report."""
        adapter, _ = a_gateway(FakeRazorpay(status="partially_refunded_somehow"))

        result = adapter.send(an_instruction())

        assert result.status is RefundStatus.UNKNOWN
        assert result.gateway_ref
        assert "partially_refunded_somehow" in result.detail


class TestTheFailuresThatCostMoney:
    def test_a_read_timeout_is_unknown_and_never_a_rejection(self) -> None:
        """The request was sent. The money stays counted as spent."""
        provider = FakeRazorpay()
        provider.next_create_raises = httpx.ReadTimeout("took too long")
        adapter, _ = a_gateway(provider)

        result = adapter.send(an_instruction())

        assert result.status is RefundStatus.UNKNOWN
        assert result.status is not RefundStatus.REJECTED

    def test_a_connection_that_was_never_made_is_an_outage_not_an_answer(self) -> None:
        """Nothing was sent, so the stage keeps the reservation and retries."""
        provider = FakeRazorpay()
        provider.next_create_raises = httpx.ConnectError("no route")
        adapter, _ = a_gateway(provider)

        with pytest.raises(RefundGatewayUnavailable):
            adapter.send(an_instruction())

    @pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
    def test_a_server_error_or_a_rate_limit_is_unknown(self, code: int) -> None:
        """429 included. It is almost certainly a refusal at the edge, and
        "almost certainly" does not release a reservation."""
        provider = FakeRazorpay()
        provider.next_create_fails_with = code
        adapter, _ = a_gateway(provider)

        result = adapter.send(an_instruction())

        assert result.status is RefundStatus.UNKNOWN
        assert str(code) in result.detail

    def test_a_refusal_is_a_rejection_and_carries_razorpays_own_words(self) -> None:
        provider = FakeRazorpay()
        provider.next_create_fails_with = 400
        adapter, _ = a_gateway(provider)

        result = adapter.send(an_instruction())

        assert result.status is RefundStatus.REJECTED
        assert "told to refuse" in result.detail

    def test_a_payment_the_provider_never_heard_of_is_refused_not_retried(self) -> None:
        provider = FakeRazorpay()
        provider.unknown_payments.add("pay-nope")
        adapter, _ = a_gateway(provider)

        result = adapter.send(an_instruction(payment_ref="pay-nope"))

        assert result.status is RefundStatus.REJECTED

    def test_a_credential_that_is_not_accepted_is_an_outage_naming_a_masked_key(
        self,
    ) -> None:
        """Not a rejection: no refund was created, so the reservation must
        stand and the retry must carry the same key. And the message that
        reaches `ticket_stage.error_text` must not carry the secret."""
        provider = FakeRazorpay()
        provider.next_create_fails_with = 401
        adapter, _ = a_gateway(provider)

        with pytest.raises(RefundGatewayUnavailable) as raised:
            adapter.send(an_instruction())

        message = str(raised.value)
        assert "rzp_test_" in message
        assert SECRET not in message
        assert TEST_KEY_ID not in message, "the whole key id was printed"

    def test_an_answer_that_is_not_json_is_unknown(self) -> None:
        def nonsense(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, text="<html>maintenance</html>")
            return httpx.Response(200, json={"items": []})

        adapter = RazorpayRefunds(
            TEST_KEY_ID, SECRET, BASE_URL, transport=httpx.MockTransport(nonsense)
        )
        adapter.start()

        result = adapter.send(an_instruction())

        assert result.status is RefundStatus.UNKNOWN

    def test_an_answer_with_no_refund_id_is_unknown(self) -> None:
        def empty(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, json={"entity": "refund"})
            return httpx.Response(200, json={"items": []})

        adapter = RazorpayRefunds(
            TEST_KEY_ID, SECRET, BASE_URL, transport=httpx.MockTransport(empty)
        )
        adapter.start()

        result = adapter.send(an_instruction())

        assert result.status is RefundStatus.UNKNOWN


class TestLookingItUp:
    def test_nothing_sent_means_nothing_found(self) -> None:
        adapter, _ = a_gateway()

        assert adapter.lookup("pay_FIKOnlyii5QGNx", KEY) is None

    def test_a_payment_the_provider_denies_is_an_answer_of_no(self) -> None:
        provider = FakeRazorpay()
        provider.unknown_payments.add("pay-nope")
        adapter, _ = a_gateway(provider)

        assert adapter.lookup("pay-nope", KEY) is None

    def test_a_failure_to_find_out_is_raised_and_never_returned_as_none(self) -> None:
        """The most expensive `None` in the project. A `lookup` that cannot
        read the listing must not tell the stage the refund never happened."""
        provider = FakeRazorpay()
        provider.next_raises = httpx.ReadTimeout("slow")
        adapter, _ = a_gateway(provider)

        with pytest.raises(RefundGatewayUnavailable):
            adapter.lookup("pay_FIKOnlyii5QGNx", KEY)

    def test_a_server_error_while_listing_is_raised_too(self) -> None:
        def broken(_: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"code": "SERVER_ERROR"}})

        adapter = RazorpayRefunds(
            TEST_KEY_ID, SECRET, BASE_URL, transport=httpx.MockTransport(broken)
        )
        adapter.start()

        with pytest.raises(RefundGatewayUnavailable):
            adapter.lookup("pay_FIKOnlyii5QGNx", KEY)

    def test_it_pages_rather_than_reading_the_first_hundred_and_saying_no(self) -> None:
        """A busy payment is unlikely -- H4 stops a line being refunded twice
        -- but a wrong `None` here pays the refund again, so it pages."""
        provider = FakeRazorpay()
        adapter, _ = a_gateway(provider)
        payment = "pay_FIKOnlyii5QGNx"
        provider.refunds[payment] = [
            {"id": f"rfnd_{n:010d}", "receipt": f"filler-{n}", "status": "processed"}
            for n in range(PAGE_SIZE + 25)
        ]
        provider.refunds[payment][PAGE_SIZE + 10]["receipt"] = KEY

        found = adapter.lookup(payment, KEY)

        assert found is not None
        assert found.gateway_ref == f"rfnd_{PAGE_SIZE + 10:010d}"

    def test_it_settles_an_unknown_by_finding_what_was_filed(self) -> None:
        """Step 7 of the refund stage, end to end against the provider."""
        provider = FakeRazorpay()
        adapter, _ = a_gateway(provider)
        adapter.send(an_instruction())
        provider.requests.clear()

        found = adapter.lookup("pay_FIKOnlyii5QGNx", KEY)

        assert found is not None
        assert found.status is RefundStatus.SETTLED


class TestWhatItRefuses:
    def test_pretend_money_may_not_reach_a_real_provider(self) -> None:
        adapter, provider = a_gateway()

        with pytest.raises(RefundGatewayUnavailable) as raised:
            adapter.send(an_instruction(money_mode=MoneyMode.SIMULATED))

        assert "ledger_simulator" in str(raised.value)
        assert provider.requests == [], "a request went out before the refusal"

    def test_a_live_key_under_test_money_is_refused_before_anything_is_sent(self) -> None:
        """The expensive mistake: real money spent while the configuration
        says "test"."""
        adapter, provider = a_gateway(key_id=LIVE_KEY_ID)

        with pytest.raises(RefundGatewayUnavailable) as raised:
            adapter.send(an_instruction(money_mode=MoneyMode.TEST))

        assert "live key" in str(raised.value)
        assert provider.requests == []

    def test_a_test_key_under_live_money_is_refused_as_well(self) -> None:
        """The other direction: real customers told their money is coming
        back from a sandbox."""
        adapter, provider = a_gateway(key_id=TEST_KEY_ID)

        with pytest.raises(RefundGatewayUnavailable) as raised:
            adapter.send(an_instruction(money_mode=MoneyMode.LIVE))

        assert "test key" in str(raised.value)
        assert provider.requests == []

    def test_it_will_not_be_used_before_it_is_started(self) -> None:
        adapter = RazorpayRefunds(TEST_KEY_ID, SECRET, BASE_URL)

        with pytest.raises(RefundGatewayUnavailable):
            adapter.send(an_instruction())

    def test_it_will_not_be_built_without_credentials(self) -> None:
        with pytest.raises(ValueError):
            RazorpayRefunds("", SECRET)
        with pytest.raises(ValueError):
            RazorpayRefunds(TEST_KEY_ID, "")

    def test_the_arguments_in_the_wrong_order_are_caught_before_the_secret_leaks(
        self,
    ) -> None:
        """`(key_secret, key_id)` would put the secret in every message that
        quotes the id -- health output, refusals, the error column."""
        with pytest.raises(ValueError) as raised:
            RazorpayRefunds(SECRET, TEST_KEY_ID)

        assert "key id where the secret belongs" in str(raised.value)


class TestHealth:
    def test_it_reads_and_never_refunds(self) -> None:
        """A probe that created anything would move money every `check`."""
        adapter, provider = a_gateway()

        health = adapter.health()

        assert health.ok
        assert creates(provider) == []

    def test_it_says_which_money_this_key_spends(self) -> None:
        adapter, _ = a_gateway()

        assert "test" in adapter.health().detail

    def test_a_rejected_credential_fails_without_printing_itself(self) -> None:
        def unauthorised(_: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"code": "BAD_REQUEST_ERROR"}})

        adapter = RazorpayRefunds(
            TEST_KEY_ID, SECRET, BASE_URL, transport=httpx.MockTransport(unauthorised)
        )
        adapter.start()

        health = adapter.health()

        assert not health.ok
        assert SECRET not in health.detail
        assert TEST_KEY_ID not in health.detail

    def test_an_unreachable_provider_fails_rather_than_raising(self) -> None:
        """`nivaranam check` prints one FAIL line; it does not crash."""
        provider = FakeRazorpay()
        provider.next_raises = httpx.ConnectError("no route")
        adapter, _ = a_gateway(provider)

        health = adapter.health()

        assert not health.ok

    def test_health_before_start_fails_rather_than_raising(self) -> None:
        adapter = RazorpayRefunds(TEST_KEY_ID, SECRET, BASE_URL)

        assert not adapter.health().ok

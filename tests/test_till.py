"""The shop's till: the one place in this project where money comes *in*.

Everything else here sends money back, and the care is all pointed that way.
A till needs its own care, pointed the other way, and these are the four
mistakes it must not make:

- **Believing the browser.** The page that says "paid" is the visitor's. The
  amount a booked order is worth has to come from the provider, not from a
  field a visitor can edit in their own console.
- **Taking live money.** This is a showcase shop with invented goods. A
  `rzp_live_` key here would charge somebody for a lamp that does not exist,
  so the key is refused at construction rather than at the first payment.
- **Accepting a signature it did not really check.** A verifier that returns
  true on a missing signature is worse than no verifier, because it looks
  like one.
- **Printing the secret.** Every refusal is read by somebody, and some of
  them end up in a log.

Nothing dials a socket: `httpx.MockTransport` answers through the shared
`FakeRazorpay`, so the till's own request building and checking all run.
"""

import hashlib
import hmac
import json

import httpx
import pytest

from nivaranam.storefront.till import (
    MAX_PAISE,
    RefusedToTake,
    Taken,
    Till,
    TillUnavailable,
)

from tests.razorpay_fake import BASE_URL, LIVE_KEY_ID, SECRET, TEST_KEY_ID, FakeRazorpay


def a_till(fake: FakeRazorpay | None = None, key_id: str = TEST_KEY_ID) -> tuple[Till, FakeRazorpay]:
    provider = fake or FakeRazorpay()
    till = Till(key_id, SECRET, BASE_URL, transport=provider.transport())
    return till, provider


# --- opening an order ---------------------------------------------------------


def test_opening_an_order_sends_the_amount_the_currency_and_a_receipt() -> None:
    till, fake = a_till()

    intent = till.open_an_order(amount_paise=129900, receipt="LL-2291")

    assert intent.order_id.startswith("order_")
    assert intent.amount_paise == 129900
    assert intent.currency == "INR"

    sent = json.loads(fake.requests[-1].content)
    assert sent["amount"] == 129900
    assert sent["currency"] == "INR"
    assert sent["receipt"] == "LL-2291"


def test_the_browser_is_given_the_key_id_and_never_the_secret() -> None:
    till, _ = a_till()

    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")

    assert intent.key_id == TEST_KEY_ID
    assert SECRET not in repr(intent)


def test_a_live_key_is_refused_before_anything_is_opened() -> None:
    with pytest.raises(RefusedToTake) as refusal:
        Till(LIVE_KEY_ID, SECRET, BASE_URL)

    assert "live" in str(refusal.value)
    assert SECRET not in str(refusal.value)


def test_the_key_and_the_secret_the_wrong_way_round_are_refused() -> None:
    with pytest.raises(RefusedToTake):
        Till(SECRET, TEST_KEY_ID, BASE_URL)


def test_an_amount_of_nothing_is_refused() -> None:
    till, fake = a_till()

    with pytest.raises(RefusedToTake):
        till.open_an_order(amount_paise=0, receipt="LL-1")

    assert fake.requests == []


def test_an_amount_above_the_demo_ceiling_is_refused() -> None:
    till, fake = a_till()

    with pytest.raises(RefusedToTake) as refusal:
        till.open_an_order(amount_paise=MAX_PAISE + 1, receipt="LL-1")

    assert str(MAX_PAISE) in str(refusal.value)
    assert fake.requests == []


def test_a_gateway_that_refuses_the_order_is_reported_without_the_secret() -> None:
    till, fake = a_till()
    fake.next_order_fails_with = 400

    with pytest.raises(RefusedToTake) as refusal:
        till.open_an_order(amount_paise=50000, receipt="LL-1")

    assert SECRET not in str(refusal.value)


def test_a_gateway_that_cannot_be_reached_is_unavailable_not_a_refusal() -> None:
    till, fake = a_till()
    fake.next_raises = httpx.ConnectError("nothing listening")

    with pytest.raises(TillUnavailable):
        till.open_an_order(amount_paise=50000, receipt="LL-1")


# --- checking what was paid ---------------------------------------------------


def test_a_real_signature_is_accepted_and_the_amount_comes_from_the_provider() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=129900, receipt="LL-2291")
    payment_id, signature = fake.pay(intent.order_id)

    taken = till.check(
        order_id=intent.order_id, payment_id=payment_id, signature=signature
    )

    assert taken == Taken(
        payment_id=payment_id, order_id=intent.order_id, amount_paise=129900
    )


def test_the_amount_is_read_from_the_provider_not_from_what_the_page_claims() -> None:
    """The browser could say anything. The provider is asked instead."""
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=129900, receipt="LL-2291")
    # The visitor paid the order, but the provider's record is the only one
    # that decides what the order is worth.
    payment_id, signature = fake.pay(intent.order_id, amount_paise=1)

    taken = till.check(
        order_id=intent.order_id, payment_id=payment_id, signature=signature
    )

    assert taken.amount_paise == 1


def test_a_wrong_signature_is_refused() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    payment_id, _ = fake.pay(intent.order_id)
    forged = hmac.new(
        b"some other secret", f"{intent.order_id}|{payment_id}".encode(), hashlib.sha256
    ).hexdigest()

    with pytest.raises(RefusedToTake) as refusal:
        till.check(order_id=intent.order_id, payment_id=payment_id, signature=forged)

    assert SECRET not in str(refusal.value)


def test_an_empty_signature_is_refused_rather_than_waved_through() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    payment_id, _ = fake.pay(intent.order_id)

    with pytest.raises(RefusedToTake):
        till.check(order_id=intent.order_id, payment_id=payment_id, signature="")


def test_a_signature_for_a_different_payment_is_refused() -> None:
    """The pair is signed together, so one half of another pair must not do."""
    till, fake = a_till()
    one = till.open_an_order(amount_paise=50000, receipt="LL-1")
    two = till.open_an_order(amount_paise=50000, receipt="LL-2")
    first_payment, first_signature = fake.pay(one.order_id)
    second_payment, _ = fake.pay(two.order_id)

    with pytest.raises(RefusedToTake):
        till.check(
            order_id=one.order_id,
            payment_id=second_payment,
            signature=first_signature,
        )
    assert first_payment != second_payment


def test_a_payment_the_provider_files_under_another_order_is_refused() -> None:
    """The signature can be right and the payment still be the wrong one."""
    till, fake = a_till()
    one = till.open_an_order(amount_paise=50000, receipt="LL-1")
    two = till.open_an_order(amount_paise=50000, receipt="LL-2")
    payment_id, _ = fake.pay(two.order_id)
    # Signed against the order we are about to claim it paid.
    signature = fake.sign(one.order_id, payment_id)

    with pytest.raises(RefusedToTake) as refusal:
        till.check(
            order_id=one.order_id, payment_id=payment_id, signature=signature
        )

    assert two.order_id in str(refusal.value) or "order" in str(refusal.value)


def test_a_payment_that_was_never_captured_is_refused() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    payment_id, signature = fake.pay(intent.order_id, status="failed")

    with pytest.raises(RefusedToTake) as refusal:
        till.check(
            order_id=intent.order_id, payment_id=payment_id, signature=signature
        )

    assert "failed" in str(refusal.value)


def test_a_payment_in_another_currency_is_refused() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    payment_id, signature = fake.pay(intent.order_id, currency="USD")

    with pytest.raises(RefusedToTake) as refusal:
        till.check(
            order_id=intent.order_id, payment_id=payment_id, signature=signature
        )

    assert "USD" in str(refusal.value)


def test_a_payment_the_provider_has_never_heard_of_is_refused() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    signature = fake.sign(intent.order_id, "pay_nosuchthing")

    with pytest.raises(RefusedToTake):
        till.check(
            order_id=intent.order_id,
            payment_id="pay_nosuchthing",
            signature=signature,
        )


def test_a_gateway_that_goes_quiet_while_confirming_is_unavailable() -> None:
    """Unavailable keeps the visitor's money a question, not a `no`.

    A `RefusedToTake` here would tell somebody who really paid that they did
    not, and leave the payment sitting at the provider with nothing pointing
    at it.
    """
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    payment_id, signature = fake.pay(intent.order_id)
    fake.next_raises = httpx.ReadTimeout("the provider went quiet")

    with pytest.raises(TillUnavailable):
        till.check(
            order_id=intent.order_id, payment_id=payment_id, signature=signature
        )


# --- what must never be printed ----------------------------------------------


def test_no_refusal_this_module_can_raise_contains_the_secret() -> None:
    till, fake = a_till()
    intent = till.open_an_order(amount_paise=50000, receipt="LL-1")
    payment_id, _ = fake.pay(intent.order_id)

    refusals: list[str] = []
    for call in (
        lambda: Till(LIVE_KEY_ID, SECRET, BASE_URL),
        lambda: Till("", SECRET, BASE_URL),
        lambda: till.open_an_order(amount_paise=0, receipt="LL-1"),
        lambda: till.open_an_order(amount_paise=MAX_PAISE + 1, receipt="LL-1"),
        lambda: till.open_an_order(amount_paise=1000, receipt=""),
        lambda: till.check(
            order_id=intent.order_id, payment_id=payment_id, signature="no"
        ),
    ):
        with pytest.raises(RefusedToTake) as refusal:
            call()
        refusals.append(str(refusal.value))

    assert len(refusals) == 6
    for message in refusals:
        assert SECRET not in message


def test_the_key_id_is_masked_when_the_till_names_itself() -> None:
    till, _ = a_till()

    assert till.masked_key_id.startswith("rzp_test_")
    assert till.masked_key_id != TEST_KEY_ID


# --- what the order carried ---------------------------------------------------


def test_the_notes_on_an_order_come_back_from_the_provider() -> None:
    """The basket rides with the order, so a restart cannot lose it.

    Holding it in this process would mean a shop that forgets what somebody
    bought the moment it is restarted, while the payment still sits at the
    provider with nothing pointing at it.
    """
    till, _ = a_till()
    intent = till.open_an_order(
        amount_paise=49900, receipt="LL-7", notes={"basket": "SKU-LAMP-01"}
    )

    assert till.what_was_ordered(intent.order_id)["basket"] == "SKU-LAMP-01"


def test_a_note_too_long_for_the_provider_is_refused_here_first() -> None:
    till, fake = a_till()

    with pytest.raises(RefusedToTake) as refusal:
        till.open_an_order(amount_paise=1000, receipt="LL-8", notes={"basket": "x" * 257})

    assert "256" in str(refusal.value)
    assert fake.requests == []


def test_an_order_the_provider_has_never_heard_of_has_no_notes() -> None:
    till, _ = a_till()

    with pytest.raises(RefusedToTake):
        till.what_was_ordered("order_nosuchthing")

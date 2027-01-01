"""The shop's till: the one place in this project where money comes in.

Everything else here sends money back. `adapters/razorpay.py` is built around
that direction and is careful in the ways that direction needs -- a timeout is
never rounded off to a rejection, a refund is looked up before it is sent.
Taking money needs its own care, pointed the other way, and this module is
small because most of that care is refusals.

It is not an adapter and it is not behind a port. The showcase shop is a
source of traffic (ADR-078), so it lives in `storefront/` and nothing in the
system may import it. A port would say the system can swap its way of taking
money, and the system does not take money at all.

What it refuses, and why each one is here
-----------------------------------------

**A live key.** `rzp_test_` and `rzp_live_` are visible in the key id. The
goods in this shop are invented; a live key would charge somebody real rupees
for a lamp that does not exist. The key is refused at construction, not at the
first payment, so the mistake cannot reach a visitor.

**An amount the page chose.** `check` asks the provider what the payment was
worth and returns that. The browser that says "paid" belongs to the visitor,
and a field a visitor can edit in their own console must not decide what an
order is worth or what a refund may later return.

**A signature it has not really checked.** The pair is signed together --
HMAC-SHA256 over `order_id|payment_id` with the key secret -- and compared
with `hmac.compare_digest`. A blank signature is refused before the compare,
because a verifier that waves one through is worse than no verifier: it looks
like one.

**A payment filed under another order.** The signature can be right and the
payment still be the wrong one, so the provider's own `order_id` is checked
against the order we opened.

**A payment that was not captured.** A refund can only go back along a payment
the provider actually took.

And one thing it is careful *not* to refuse: a provider that goes quiet while
confirming raises `TillUnavailable`, not `RefusedToTake`. Telling somebody who
really paid that they did not is the one answer here that cannot be taken back.
"""

import base64
import hashlib
import hmac
from dataclasses import dataclass
from typing import Any

import httpx

NAME = "till"

DEFAULT_BASE_URL = "https://api.razorpay.com/v1/"

#: Seconds. Opening an order and confirming a payment are both short calls;
#: a visitor is waiting on the page for each of them.
CONNECT_TIMEOUT_S = 3.0
CALL_TIMEOUT_S = 10.0

#: Rs 5,000. The shop sells invented goods to show a pipeline, and nobody
#: needs to put more than this through a sandbox to see it work. The ceiling
#: is here rather than in the page so a visitor cannot move it.
MAX_PAISE = 500_000

CURRENCY = "INR"

#: Razorpay's own limit on a note value. Checked here so the refusal names the
#: field rather than arriving as an opaque 400 after the visitor clicked pay.
MAX_NOTE_CHARS = 256


class RefusedToTake(Exception):
    """The till will not take this, and the answer will not change on a retry."""


class TillUnavailable(Exception):
    """The provider could not be reached or went quiet. The answer is not known."""


@dataclass(frozen=True, slots=True)
class Intent:
    """An order opened at the provider, before the visitor has paid anything.

    `key_id` is in here because the browser needs it to open Checkout. It is
    the public half of the pair and appears in every Razorpay integration's
    page source; the secret never leaves this process.
    """

    order_id: str
    amount_paise: int
    currency: str
    key_id: str


@dataclass(frozen=True, slots=True)
class Taken:
    """A payment the provider confirms it holds, checked against our order.

    `amount_paise` is the provider's figure, not the page's.
    """

    payment_id: str
    order_id: str
    amount_paise: int


class Till:
    def __init__(
        self,
        key_id: str,
        key_secret: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not key_id or not key_secret:
            raise RefusedToTake(
                f"{NAME}: a key id and a key secret are both needed. One is missing."
            )
        if key_secret.startswith(("rzp_test_", "rzp_live_")):
            raise RefusedToTake(
                f"{NAME}: the secret starts with rzp_, which only a key id does. "
                f"The arguments are (key_id, key_secret) and look swapped."
            )
        if key_id.startswith("rzp_live_"):
            raise RefusedToTake(
                f"{NAME}: this is a showcase shop selling invented goods, and "
                f"{_mask(key_id)} is a live key. A live key here charges somebody "
                f"real rupees for a lamp that does not exist. Use a test key."
            )
        if not key_id.startswith("rzp_test_"):
            raise RefusedToTake(
                f"{NAME}: {_mask(key_id)} is not a Razorpay test key id. It must "
                f"start with rzp_test_."
            )

        self.key_id = key_id
        self._secret = key_secret
        self._base_url = base_url
        self._transport = transport
        self._client: httpx.Client | None = None

    @property
    def masked_key_id(self) -> str:
        return _mask(self.key_id)

    # --- opening an order ----------------------------------------------------

    def open_an_order(
        self,
        *,
        amount_paise: int,
        receipt: str,
        notes: dict[str, str] | None = None,
    ) -> Intent:
        """Open an order at the provider, so Checkout has something to pay.

        `notes` ride with the order at the provider and come back from
        `what_was_ordered`. The shop puts the basket there rather than in
        this process, so restarting it cannot orphan a payment.
        """
        if amount_paise <= 0:
            raise RefusedToTake(
                f"{NAME}: an order for {amount_paise} paise is not an order."
            )
        if amount_paise > MAX_PAISE:
            raise RefusedToTake(
                f"{NAME}: {amount_paise} paise is above this shop's ceiling of "
                f"{MAX_PAISE} paise. It sells invented goods to show a pipeline."
            )
        if not receipt.strip():
            raise RefusedToTake(f"{NAME}: an order needs a receipt to be traced by.")

        carried = {"source": "nivaranam showcase shop", "money": "test"}
        for key, value in (notes or {}).items():
            if len(value) > MAX_NOTE_CHARS:
                raise RefusedToTake(
                    f"{NAME}: the note {key!r} is {len(value)} characters and the "
                    f"provider takes {MAX_NOTE_CHARS}. Nothing was opened."
                )
            carried[key] = value

        body = self._call(
            "POST",
            "orders",
            json={
                "amount": amount_paise,
                "currency": CURRENCY,
                "receipt": receipt,
                "payment_capture": True,
                "notes": carried,
            },
        )
        order_id = str(body.get("id", ""))
        if not order_id.startswith("order_"):
            raise RefusedToTake(
                f"{NAME}: the provider answered without an order id "
                f"({_describe(body)}). Nothing was opened."
            )
        return Intent(
            order_id=order_id,
            amount_paise=amount_paise,
            currency=CURRENCY,
            key_id=self.key_id,
        )

    # --- checking what was paid ----------------------------------------------

    def check(self, *, order_id: str, payment_id: str, signature: str) -> Taken:
        """Verify Checkout's signature, then ask the provider what it holds."""
        if not order_id or not payment_id or not signature:
            raise RefusedToTake(
                f"{NAME}: an order id, a payment id and a signature are all "
                f"needed to check a payment. One is missing."
            )

        expected = hmac.new(
            self._secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise RefusedToTake(
                f"{NAME}: the signature does not match {order_id} and {payment_id}. "
                f"Nothing is booked against a payment this till cannot verify."
            )

        payment = self._call("GET", f"payments/{payment_id}")

        their_order = str(payment.get("order_id", ""))
        if their_order != order_id:
            raise RefusedToTake(
                f"{NAME}: the provider files {payment_id} under order "
                f"{their_order or 'nothing'}, not under {order_id}."
            )

        status = str(payment.get("status", ""))
        if status != "captured":
            raise RefusedToTake(
                f"{NAME}: {payment_id} is {status!r}, not captured. Money that was "
                f"not taken cannot later be sent back."
            )

        currency = str(payment.get("currency", ""))
        if currency != CURRENCY:
            raise RefusedToTake(
                f"{NAME}: {payment_id} is in {currency}, and this shop prices in "
                f"{CURRENCY}."
            )

        amount = payment.get("amount")
        if not isinstance(amount, int) or amount <= 0:
            raise RefusedToTake(
                f"{NAME}: the provider reports no usable amount on {payment_id} "
                f"({_describe(payment)})."
            )

        return Taken(payment_id=payment_id, order_id=order_id, amount_paise=amount)

    def what_was_ordered(self, order_id: str) -> dict[str, str]:
        """The notes the order carries at the provider."""
        if not order_id:
            raise RefusedToTake(f"{NAME}: an order id is needed to read an order.")

        order = self._call("GET", f"orders/{order_id}")
        notes = order.get("notes")
        if not isinstance(notes, dict):
            return {}
        return {str(key): str(value) for key, value in notes.items()}

    # --- the socket ----------------------------------------------------------

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _http(self) -> httpx.Client:
        if self._client is None:
            token = base64.b64encode(
                f"{self.key_id}:{self._secret}".encode()
            ).decode("ascii")
            self._client = httpx.Client(
                base_url=self._base_url,
                headers={
                    "Authorization": f"Basic {token}",
                    "Content-Type": "application/json",
                },
                timeout=httpx.Timeout(CALL_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
                transport=self._transport,
            )
        return self._client

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._http().request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise TillUnavailable(
                f"{NAME}: {method} {path} did not complete ({type(exc).__name__}). "
                f"Whether anything happened at the provider is not known from here."
            ) from exc

        if response.status_code >= 500:
            raise TillUnavailable(
                f"{NAME}: the provider answered {response.status_code} to "
                f"{method} {path}. That is theirs to fix, not an answer about money."
            )
        if response.status_code >= 400:
            raise RefusedToTake(
                f"{NAME}: the provider refused {method} {path} with HTTP "
                f"{response.status_code} ({_their_words(response)}). Key in use: "
                f"{self.masked_key_id}."
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise RefusedToTake(
                f"{NAME}: the provider answered {method} {path} with something "
                f"that is not JSON."
            ) from exc
        if not isinstance(body, dict):
            raise RefusedToTake(
                f"{NAME}: the provider answered {method} {path} with a "
                f"{type(body).__name__}, not an object."
            )
        return body


def _mask(key_id: str) -> str:
    """Enough of the key to tell two apart, never enough to use."""
    if len(key_id) <= 12:
        return "rzp_...."
    return f"{key_id[:9]}...{key_id[-4:]}"


def _their_words(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "no description"
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("description", "no description"))
    return "no description"


def _describe(body: dict[str, Any]) -> str:
    return ", ".join(sorted(body)) or "an empty object"

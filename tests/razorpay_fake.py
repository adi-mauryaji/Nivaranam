"""A stateful stand-in for Razorpay's refund endpoints, and its orders.

Shared by `test_razorpay.py` and by the contract suite, which runs the real
adapter against it as a third `RefundGateway` implementation. Only the socket
is replaced: the adapter's own request building, status mapping and paging all
run for real, which is the same arrangement `test_openai_compat.py` uses.

**It ignores `X-Refund-Idempotency` on purpose.** That is the whole reason
this file is stateful rather than a canned reply. Razorpay's testing guide
does not confirm the header works in Test Mode, so the fake behaves as though
it does not: a second `POST` with the same key creates a second refund. The
contract test "the same key sent twice is one refund with one reference" then
passes only if the adapter looked the refund up before sending it, which is
what the blueprint asked for. A fake that honoured the header would make that
test pass for a reason the real provider may not supply.

Set `honours_the_header = True` to get the kinder provider, which is useful
for showing that the adapter does not *depend* on the lookup being the only
thing holding it up.

The orders half is here for the showcase shop's till (`storefront/till.py`),
which moves money the other way. It signs the way Razorpay signs -- HMAC-SHA256
over `order_id|payment_id` with the key secret -- so a test can hand the till a
signature that is right for the right reason, and a wrong one that is wrong for
the right reason.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
from typing import Any

import httpx

#: Where the tests point the adapter. Not a real host, and nothing dials it:
#: `httpx.MockTransport` answers before any socket is opened.
BASE_URL = "https://api.razorpay.test/v1/"

TEST_KEY_ID = "rzp_test_0000000000"
LIVE_KEY_ID = "rzp_live_0000000000"
SECRET = "not-a-real-secret"


class FakeRazorpay:
    """Enough of the provider to hold the adapter to its promises."""

    def __init__(
        self,
        *,
        status: str = "processed",
        honours_the_header: bool = False,
    ) -> None:
        #: payment_ref -> the refunds filed against it, oldest first.
        self.refunds: dict[str, list[dict[str, Any]]] = {}
        #: Every request the adapter made, for assertions about what it sent.
        self.requests: list[httpx.Request] = []
        #: What a created refund's status is. `processed`, `pending` or
        #: `failed` are the provider's three; anything else exercises the
        #: adapter's refusal to guess.
        self.status = status
        self.honours_the_header = honours_the_header
        #: Payments the provider has never heard of.
        self.unknown_payments: set[str] = set()
        #: Force one HTTP status on the next create, then clear it.
        self.next_create_fails_with: int | None = None
        #: Force an exception on the next request of either kind.
        self.next_raises: Exception | None = None
        #: Force an exception on the next `POST` only, leaving the pre-flight
        #: lookup to succeed. The distinction matters: a timeout while
        #: *looking up* means nothing was sent, and a timeout while *creating*
        #: means something was.
        self.next_create_raises: Exception | None = None
        #: order_id -> the order as the provider holds it.
        self.orders: dict[str, dict[str, Any]] = {}
        #: payment_id -> the payment as the provider holds it.
        self.payments: dict[str, dict[str, Any]] = {}
        #: Force one HTTP status on the next order create, then clear it.
        self.next_order_fails_with: int | None = None
        self._ids = itertools.count(1)

    # --- taking money in, for the shop's till --------------------------------

    def pay(
        self,
        order_id: str,
        *,
        amount_paise: int | None = None,
        status: str = "captured",
        currency: str = "INR",
    ) -> tuple[str, str]:
        """Pretend a visitor paid `order_id`. Returns (payment_id, signature).

        The signature is built the way Razorpay builds it, so a till that
        verifies correctly accepts this one and nothing else.
        """
        order = self.orders[order_id]
        payment_id = f"pay_{next(self._ids):016d}"
        self.payments[payment_id] = {
            "id": payment_id,
            "entity": "payment",
            "order_id": order_id,
            "amount": order["amount"] if amount_paise is None else amount_paise,
            "currency": currency,
            "status": status,
            "method": "upi",
        }
        return payment_id, self.sign(order_id, payment_id)

    @staticmethod
    def sign(order_id: str, payment_id: str, secret: str = SECRET) -> str:
        return hmac.new(
            secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256
        ).hexdigest()

    # --- the transport -------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)

        if self.next_raises is not None:
            raising, self.next_raises = self.next_raises, None
            raising.request = request  # type: ignore[attr-defined]
            raise raising

        parts = [p for p in request.url.path.split("/") if p]

        # POST /v1/orders -- the shop opening an order before the visitor pays.
        if parts[-1] == "orders" and request.method == "POST":
            return self._open_order(request)
        # GET /v1/orders/{id} -- the shop reading back the basket it sent.
        if len(parts) >= 2 and parts[-2] == "orders" and request.method == "GET":
            order = self.orders.get(parts[-1])
            if order is None:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "BAD_REQUEST_ERROR",
                            "description": f"The id provided does not exist: {parts[-1]}",
                        }
                    },
                )
            return httpx.Response(200, json=order)
        # GET /v1/payments/{id} -- the till asking what was actually paid,
        # rather than believing the browser that told it.
        if len(parts) >= 2 and parts[-2] == "payments" and request.method == "GET":
            payment = self.payments.get(parts[-1])
            if payment is None:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "BAD_REQUEST_ERROR",
                            "description": f"The id provided does not exist: {parts[-1]}",
                        }
                    },
                )
            return httpx.Response(200, json=payment)

        # /v1/refunds -- the health probe.
        if parts[-1] == "refunds" and "payments" not in parts:
            return httpx.Response(200, json={"entity": "collection", "count": 0, "items": []})

        # **Route the way Razorpay routes, which is not symmetrical.** Filing
        # a refund is `POST /payments/{id}/refund`; listing them is
        # `GET /payments/{id}/refunds`. This fake used to accept either verb on
        # the plural path, so the adapter posted to the plural one and every
        # test here passed -- until the first real sandbox refund came back
        # `404 no Route matched with those values`. A fake that is more
        # forgiving than the thing it stands in for proves nothing about the
        # thing it stands in for.
        if len(parts) >= 3 and parts[-3] == "payments":
            payment_ref = parts[-2]
            if request.method == "POST" and parts[-1] == "refund":
                return self._create(request, payment_ref)
            if request.method == "GET" and parts[-1] == "refunds":
                return self._list(request, payment_ref)

        return httpx.Response(404, json={"message": "no Route matched with those values"})

    # --- the two endpoints ---------------------------------------------------

    def _create(self, request: httpx.Request, payment_ref: str) -> httpx.Response:
        if self.next_create_raises is not None:
            raising, self.next_create_raises = self.next_create_raises, None
            raising.request = request  # type: ignore[attr-defined]
            raise raising

        if self.next_create_fails_with is not None:
            code, self.next_create_fails_with = self.next_create_fails_with, None
            return httpx.Response(
                code,
                json={
                    "error": {
                        "code": "BAD_REQUEST_ERROR",
                        "description": "the fake was told to refuse this one",
                    }
                },
            )

        if payment_ref in self.unknown_payments:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "BAD_REQUEST_ERROR",
                        "description": f"The id provided does not exist: {payment_ref}",
                    }
                },
            )

        body = json.loads(request.content or b"{}")
        filed = self.refunds.setdefault(payment_ref, [])

        if self.honours_the_header:
            key = request.headers.get("X-Refund-Idempotency")
            for existing in filed:
                if key is not None and existing["receipt"] == key:
                    return httpx.Response(200, json=existing)

        refund = {
            "id": f"rfnd_{next(self._ids):010d}",
            "entity": "refund",
            "amount": body.get("amount"),
            "currency": "INR",
            "payment_id": payment_ref,
            "notes": body.get("notes", {}),
            "receipt": body.get("receipt"),
            "acquirer_data": {"arn": None},
            "created_at": 1767000000 + len(filed),
            "batch_id": None,
            "status": self.status,
            "speed_processed": "normal",
            "speed_requested": body.get("speed", "normal"),
        }
        filed.append(refund)
        return httpx.Response(200, json=refund)

    def _list(self, request: httpx.Request, payment_ref: str) -> httpx.Response:
        if payment_ref in self.unknown_payments:
            return httpx.Response(
                404, json={"error": {"code": "BAD_REQUEST_ERROR", "description": "no such id"}}
            )

        filed = self.refunds.get(payment_ref, [])
        count = int(request.url.params.get("count", 10))
        skip = int(request.url.params.get("skip", 0))
        page = filed[skip : skip + count]

        return httpx.Response(
            200, json={"entity": "collection", "count": len(page), "items": page}
        )

    def _open_order(self, request: httpx.Request) -> httpx.Response:
        if self.next_order_fails_with is not None:
            code, self.next_order_fails_with = self.next_order_fails_with, None
            return httpx.Response(
                code,
                json={
                    "error": {
                        "code": "BAD_REQUEST_ERROR",
                        "description": "the fake was told to refuse this order",
                    }
                },
            )

        body = json.loads(request.content or b"{}")
        order_id = f"order_{next(self._ids):016d}"
        order = {
            "id": order_id,
            "entity": "order",
            "amount": body.get("amount"),
            "amount_paid": 0,
            "amount_due": body.get("amount"),
            "currency": body.get("currency"),
            "receipt": body.get("receipt"),
            "status": "created",
            "attempts": 0,
            "notes": body.get("notes", {}),
        }
        self.orders[order_id] = order
        return httpx.Response(200, json=order)

"""`razorpay`: the `RefundGateway` that moves test money through a real provider.

Phase 3's one change. The gate it waited for is recorded: M1 is 0 across all
130 tickets, M2 is 20 of 20, and M3 is published. Nothing here decides
anything about money -- the amount arrives already computed by the policy and
this file's only job is to hand it over, honestly report what came back, and
be impossible to aim at a stranger.

**There is still no destination field.** `RefundInstruction` has nowhere to
put a bank account and this adapter adds nothing: the payment id goes in the
URL path, and Razorpay sends the money back along the rail it arrived on. The
request body carries an amount, a speed, a receipt and two notes. That is the
whole of it.

The four things this adapter does that a naive one would not
------------------------------------------------------------

**1. It looks the refund up before it sends one.** The blueprint's warning
(§6) is specific: Razorpay's refund API accepts an `X-Refund-Idempotency`
header of at least ten characters, but Razorpay's own testing guide does not
confirm that the header works in Test Mode
(https://razorpay.com/docs/payments/payment-gateway/s2s-integration/test-s2s/best-practices/retries-and-idempotency.md).
Trusting it would be fine right up to the crash M2 exists to cause: a worker
killed between sending and recording retries with the same key, and if the
header is ignored the customer is paid twice. So the header is sent *and* the
key is written into the refund's `receipt`, and every `send` begins by asking
the provider whether a refund with that receipt already exists. One extra
`GET` a refund is the price, and it buys the only answer that does not rest
on a header the vendor will not vouch for.

**2. A timeout is `unknown`, and a connect failure is not.** These are
different facts and the stage does different things with them. Nothing was
sent -- DNS, a refused connection, a connect timeout -- raises
`RefundGatewayUnavailable`, which keeps the reservation and retries with the
same key. A request that *was* sent and then went quiet -- a read timeout, a
dropped connection, a 5xx, a 429 -- returns `unknown`, which keeps the money
counted as spent until `lookup` settles it. The one mapping this adapter will
never make is the one the swap matrix warns about: a timeout reported as a
rejection, which releases the reservation while the first request may still
be in flight.

**3. It refuses a key whose mode disagrees with the money.** `rzp_test_` and
`rzp_live_` are visible in the key id itself, and `MoneyMode` is in every
instruction. A live key under `money_mode = test` is the mistake that spends
real money while its operator reads the word "test" in their own
configuration, so the instruction is refused rather than sent. The converse
is refused too: a test key under `money_mode = live` would tell real
customers their money was on its way back from a sandbox.

**4. It pages when it looks up.** `GET /payments/{id}/refunds` returns ten by
default and a hundred at most. A `lookup` that read only the first page and
answered `None` would be telling the stage this refund never happened, and
the stage would send it again. So it pages to the end before it says no.
"""

import base64
from typing import Any

import httpx

from nivaranam.ports.errors import RefundGatewayUnavailable
from nivaranam.ports.health import Health
from nivaranam.ports.refunds import (
    MoneyMode,
    RefundInstruction,
    RefundResult,
    RefundStatus,
)

NAME = "razorpay"

#: Razorpay's API root. The same host serves test and live; which one you get
#: is decided entirely by the key, which is why the key's prefix is checked
#: against `money_mode` rather than a base URL being the thing that differs.
DEFAULT_BASE_URL = "https://api.razorpay.com/v1/"

#: See `CONNECT_TIMEOUT_S` in `openai_compat` for why this is separate and
#: small: Python tries every address a name resolves to, each with the full
#: connect timeout, so a host with eight dead addresses costs eight of these
#: before the one that answers.
CONNECT_TIMEOUT_S = 2.0

#: How long to wait for Razorpay to answer a refund request. Past this the
#: answer is `unknown`, never a rejection.
SEND_TIMEOUT_S = 20.0

#: Looking up is a read, so it may wait longer without risking anything: the
#: cost of giving up early here is a wrong `None`, and a wrong `None` pays
#: the refund twice.
LOOKUP_TIMEOUT_S = 30.0

#: Razorpay's maximum page size for a refund listing.
PAGE_SIZE = 100

#: Refusing to page forever. A single payment reaching this many refunds
#: means something is wrong that paging further will not fix, and H4 stops a
#: line being refunded twice, so the real number is one.
MAX_PAGES = 20

#: What Razorpay's `status` means in this system's words. Anything not in
#: here is `unknown` by default rather than guessed: a status this adapter
#: does not recognise is not evidence that the money did or did not move.
STATUS = {
    "processed": RefundStatus.SETTLED,
    "pending": RefundStatus.ACCEPTED,
    "failed": RefundStatus.REJECTED,
}

#: Statuses that mean the request was received and refused outright. A 4xx
#: from the refund endpoint means no refund entity was created.
_REFUSED = frozenset({400, 402, 404, 409, 422})

#: Statuses that mean the request arrived and its fate is unknown. 429 is
#: here rather than under "refused" on purpose: it is almost certainly a
#: refusal at the edge, and "almost certainly" is not a basis for releasing a
#: reservation.
_IN_DOUBT = frozenset({408, 425, 429, 500, 502, 503, 504})


class RazorpayRefunds:
    """Satisfies `RefundGateway`. Holds its own client (R11)."""

    def __init__(
        self,
        key_id: str,
        key_secret: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not key_id or not key_secret:
            # Not a startup refusal -- that belongs to `bootstrap.py`, which
            # names the environment variables. This is the guard for anyone
            # constructing the adapter directly.
            raise ValueError("razorpay needs a key id and a key secret")
        if key_secret.startswith(("rzp_test_", "rzp_live_")):
            # **A swap sends the secret where the id belongs.** The id is
            # quoted in health output and in refusal messages; the secret
            # never is. Arguments in the wrong order would put the secret in
            # both, so the shape of the id is checked where the secret should
            # be rather than discovered from a terminal afterwards.
            raise ValueError(
                "razorpay was given a key id where the secret belongs; the arguments are "
                "(key_id, key_secret) and only the id starts with rzp_"
            )

        self.key_id = key_id
        self.base_url = base_url
        self._secret = key_secret
        self._transport = transport
        self._client: httpx.Client | None = None

    # --- what the key itself says -------------------------------------------

    @property
    def mode(self) -> MoneyMode | None:
        """The money mode this key can act in, read from the key id.

        `None` means the id matches neither prefix, which is not an error
        here: a mock server in a test is reached with a key that looks like
        nothing, and refusing that would make the adapter untestable without
        pretending to hold a credential shaped like a real one.
        """
        if self.key_id.startswith("rzp_live_"):
            return MoneyMode.LIVE
        if self.key_id.startswith("rzp_test_"):
            return MoneyMode.TEST
        return None

    def masked_key_id(self) -> str:
        """For anything a person reads. The prefix is the useful part."""
        if len(self.key_id) <= 12:
            return "***"
        return f"{self.key_id[:9]}...{self.key_id[-4:]}"

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        token = base64.b64encode(f"{self.key_id}:{self._secret}".encode()).decode("ascii")
        self._client = httpx.Client(
            base_url=self.base_url,
            transport=self._transport,
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=httpx.Timeout(SEND_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def health(self) -> Health:
        """Prove the credentials work by reading, never by refunding.

        A health probe that created anything would move money every time
        somebody ran `nivaranam check`.
        """
        mode = self.mode
        where = mode.value if mode is not None else "unrecognised key prefix"
        try:
            response = self._open().get(
                "refunds", params={"count": 1}, timeout=LOOKUP_TIMEOUT_S
            )
        except RefundGatewayUnavailable as exc:
            return Health(name=NAME, ok=False, detail=str(exc))
        except httpx.HTTPError as exc:
            return Health(
                name=NAME, ok=False, detail=f"{where}; {exc.__class__.__name__}"
            )

        if response.status_code in (401, 403):
            return Health(
                name=NAME,
                ok=False,
                detail=f"{where}; {self.masked_key_id()} was not accepted",
            )
        if response.status_code >= 400:
            return Health(
                name=NAME,
                ok=False,
                detail=f"{where}; HTTP {response.status_code} from the refunds listing",
            )

        return Health(
            name=NAME,
            ok=True,
            detail=f"{where} money, {self.masked_key_id()} accepted",
        )

    def _open(self) -> httpx.Client:
        if self._client is None:
            raise RefundGatewayUnavailable(f"{NAME}: the refund gateway is not started")
        return self._client

    # --- the gateway ---------------------------------------------------------

    def send(self, instruction: RefundInstruction) -> RefundResult:
        self._refuse_a_mismatched_mode(instruction.money_mode)
        client = self._open()

        # Step one, and the reason this adapter exists in the shape it does.
        # If the key has been here before, the answer is whatever happened
        # then -- not a second refund.
        already = self.lookup(instruction.payment_ref, instruction.idempotency_key)
        if already is not None:
            # Say how it was known, every time. The provider's own status is
            # kept alongside it: a reviewer reading this line needs to see
            # both that nothing was sent twice and what the first attempt did.
            found = "already filed under this key, found by receipt rather than by header"
            return already.model_copy(
                update={"detail": f"{found}; {already.detail}" if already.detail else found}
            )

        body = {
            "amount": instruction.amount_paise,
            "speed": "normal",
            # The idempotency key, in the one field a later `lookup` can read
            # back. The header below is the vendor's mechanism; this is ours.
            "receipt": instruction.idempotency_key,
            "notes": {
                "nivaranam_order": instruction.order_ref,
                "nivaranam_tenant": instruction.tenant_id,
            },
        }

        try:
            # **Singular to create, plural to read, and the two are not a
            # typo.** `POST /payments/{id}/refund` files one;
            # `GET /payments/{id}/refunds` lists them. Razorpay's own
            # documentation gives the plural for both in some pages, and its
            # API answers the plural POST with Kong's `404 no Route matched
            # with those values` -- which is what the first real sandbox
            # refund got, after every test here passed against a fake that
            # accepted whichever path it was given.
            response = client.post(
                f"payments/{instruction.payment_ref}/refund",
                json=body,
                headers={"X-Refund-Idempotency": instruction.idempotency_key},
                timeout=httpx.Timeout(SEND_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol) as exc:
            # Nothing left this process. The reservation stands and the next
            # attempt carries the same key.
            raise RefundGatewayUnavailable(f"{NAME}: {exc.__class__.__name__}") from exc
        except httpx.HTTPError as exc:
            # It was sent. Whether it landed is exactly what `unknown` means.
            return RefundResult(
                status=RefundStatus.UNKNOWN,
                detail=f"no answer from razorpay: {exc.__class__.__name__}",
            )

        return self._read_a_refund_reply(response)

    def lookup(self, payment_ref: str, idempotency_key: str) -> RefundResult | None:
        """Did this refund ever land? `None` means Razorpay has no record.

        Matched on `receipt`, which is where `send` put the key, because the
        provider offers no way to query by its own idempotency header. A
        wrong `None` here is a double refund, so an outage is raised rather
        than returned: the caller must be able to tell "no such refund" from
        "I could not find out".
        """
        client = self._open()

        for page in range(MAX_PAGES):
            try:
                response = client.get(
                    f"payments/{payment_ref}/refunds",
                    params={"count": PAGE_SIZE, "skip": page * PAGE_SIZE},
                    timeout=LOOKUP_TIMEOUT_S,
                )
            except httpx.HTTPError as exc:
                raise RefundGatewayUnavailable(
                    f"{NAME}: could not list the refunds of {payment_ref}: "
                    f"{exc.__class__.__name__}"
                ) from exc

            if response.status_code == 404:
                # Razorpay has no such payment. That is an answer, and it is
                # "no refund of it exists".
                return None
            if response.status_code >= 400:
                raise RefundGatewayUnavailable(
                    f"{NAME}: HTTP {response.status_code} listing the refunds of "
                    f"{payment_ref}"
                )

            items = _items(response)
            for item in items:
                if item.get("receipt") == idempotency_key:
                    return _result_from(item)

            if len(items) < PAGE_SIZE:
                return None

        raise RefundGatewayUnavailable(
            f"{NAME}: {payment_ref} has more than {MAX_PAGES * PAGE_SIZE} refunds, which "
            f"this adapter will not page through to answer a question about one key"
        )

    # --- the refusals --------------------------------------------------------

    def _refuse_a_mismatched_mode(self, asked: MoneyMode) -> None:
        """A real gateway under `simulated`, or a live key under `test`."""
        if asked is MoneyMode.SIMULATED:
            raise RefundGatewayUnavailable(
                f"{NAME}: money_mode = simulated reached a real gateway. Simulated money "
                f"belongs to ledger_simulator; this adapter would file the refund with a "
                f"payment provider under the operator's own credentials."
            )

        mode = self.mode
        if mode is not None and mode is not asked:
            raise RefundGatewayUnavailable(
                f"{NAME}: money_mode = {asked.value} with a {mode.value} key "
                f"({self.masked_key_id()}). Refusing rather than sending: the two words "
                f"disagree about whether this refund spends real money."
            )

    # --- reading what came back ----------------------------------------------

    def _read_a_refund_reply(self, response: httpx.Response) -> RefundResult:
        code = response.status_code

        if code in (401, 403):
            # No refund was created, so the reservation must stand and the
            # retry must carry the same key -- which is what
            # `RefundGatewayUnavailable` gets the stage to do. Calling it a
            # rejection would release the money and read, in the ticket's
            # error column, as a gateway that refused this refund rather than
            # a credential that is wrong for every refund.
            raise RefundGatewayUnavailable(
                f"{NAME}: {self.masked_key_id()} was not accepted (HTTP {code}). No refund "
                f"was created."
            )

        if code in _IN_DOUBT:
            return RefundResult(
                status=RefundStatus.UNKNOWN,
                detail=f"HTTP {code} from razorpay: {_error_text(response)}",
            )

        if code in _REFUSED:
            return RefundResult(
                status=RefundStatus.REJECTED,
                detail=f"razorpay refused it: {_error_text(response)}",
            )

        if code >= 400:
            # An unmapped failure is not evidence either way.
            return RefundResult(
                status=RefundStatus.UNKNOWN,
                detail=f"HTTP {code} from razorpay, which this adapter does not map: "
                f"{_error_text(response)}",
            )

        try:
            payload = response.json()
        except ValueError:
            return RefundResult(
                status=RefundStatus.UNKNOWN,
                detail="razorpay answered 200 with something that is not JSON",
            )

        if not isinstance(payload, dict) or not payload.get("id"):
            return RefundResult(
                status=RefundStatus.UNKNOWN,
                detail="razorpay answered 200 with no refund id",
            )

        return _result_from(payload)


def _items(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise RefundGatewayUnavailable(
            f"{NAME}: the refund listing was not JSON"
        ) from exc

    if not isinstance(payload, dict):
        raise RefundGatewayUnavailable(f"{NAME}: the refund listing was not an object")

    items = payload.get("items", [])
    if not isinstance(items, list):
        raise RefundGatewayUnavailable(f"{NAME}: the refund listing had no items array")

    return [item for item in items if isinstance(item, dict)]


def _result_from(refund: dict[str, Any]) -> RefundResult:
    """One Razorpay refund entity, in this system's words."""
    raw = refund.get("status")
    status = STATUS.get(raw) if isinstance(raw, str) else None
    gateway_ref = refund.get("id")

    if status is None:
        return RefundResult(
            status=RefundStatus.UNKNOWN,
            gateway_ref=gateway_ref if isinstance(gateway_ref, str) else None,
            detail=f"razorpay reported status {raw!r}, which this adapter does not know",
        )

    return RefundResult(
        status=status,
        gateway_ref=gateway_ref if isinstance(gateway_ref, str) else None,
        detail=f"razorpay status {raw}",
    )


def _error_text(response: httpx.Response, limit: int = 300) -> str:
    """Razorpay's own words, bounded: this lands in `ticket_stage.error_text`."""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    detail = ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            parts = [str(error.get(k, "")) for k in ("code", "description", "reason")]
            detail = " ".join(part for part in parts if part)

    if not detail:
        detail = response.text

    flat = " ".join(detail.split())
    return flat if len(flat) <= limit else flat[:limit] + "..."

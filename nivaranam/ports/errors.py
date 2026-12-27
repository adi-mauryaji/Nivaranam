"""The errors the ports own.

An adapter raises these and nothing else. A vendor exception crossing a port
boundary is a bug: the caller would then have to know which vendor it is
talking to, which is the whole thing the ports exist to prevent.

The distinction that matters most here is `LLMQuotaExhausted` against
`LLMInvalidOutput`. A quota error reported as invalid output sends good
tickets to humans and burns the reviewer time the project has least of
(blueprint §7, the vendor-adapter row says so explicitly).
"""

from datetime import datetime


class PortError(Exception):
    """Base for everything a port may raise."""


# --- LLMGateway --------------------------------------------------------------


class LLMUnavailable(PortError):
    """The provider could not be reached, or answered with a server error."""


class LLMQuotaExhausted(PortError):
    """The key's allowance is used up.

    `resets_at` is when it is worth trying again, when the provider says. The
    worker leaves the stage `pending` until then rather than failing it: the
    ticket is fine, the budget is not.
    """

    def __init__(self, message: str, resets_at: datetime | None = None) -> None:
        super().__init__(message)
        self.resets_at = resets_at


class LLMInvalidOutput(PortError):
    """The provider answered, and the answer does not match the schema.

    Raised by the adapter after its own local validation, never by trusting
    the provider to have enforced the schema -- ADR-005: Gemini's
    OpenAI-compatible endpoint drops schema constraints silently.
    """


# --- CommerceRecords ---------------------------------------------------------


class RecordsUnavailable(PortError):
    """The store did not answer.

    Distinct from `get_order` returning `None`, which means the store answered
    and has no such order. Collapsing the two is the specific mistake the
    blueprint's swap matrix warns about for `shopify_admin`: a timeout
    reported as "not found" turns an outage into a wave of denials.
    """


# --- RefundGateway -----------------------------------------------------------


class RefundGatewayUnavailable(PortError):
    """The gateway could not be reached before the request was sent.

    Only for failures where nothing was sent. Once a request is in flight a
    timeout is `unknown`, never an exception and never `rejected`.
    """


# --- ReplyChannel ------------------------------------------------------------


class ReplyUndeliverable(PortError):
    """The message could not be handed over."""

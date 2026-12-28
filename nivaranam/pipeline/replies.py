"""The customer's reply, rendered from a fixed template.

No model output reaches a customer. The template chooses which sentences to
send; the only values substituted are an amount, an order reference and a
currency, each of which came from the records. There is deliberately no
template whose body is a field.

`string.Template` from the standard library, not Jinja. Two reasons. The
import table gives `pipeline/` no third-party dependency, which is itself the
point -- the core renders replies with nothing installed. And
`string.Template` cannot call a method, read an attribute or evaluate an
expression: the worst a hostile substitution can do is appear as text. Jinja
stays in `web/`, where a person is looking at the page.
"""

from dataclasses import dataclass
from string import Template

from nivaranam.policy.types import Outcome

#: Each outcome's subject and body. `$amount` is already formatted as rupees
#: by the time it arrives; the policy's paise never reach a customer, because
#: "we have refunded 89900" would be alarming and wrong.
TEMPLATES: dict[str, tuple[str, str]] = {
    "refund_sent": (
        "Refund for order $order_ref",
        "Namaste,\n\n"
        "We have refunded $amount for order $order_ref. It goes back to the payment "
        "it came from, and your bank usually shows it within 5 working days.\n\n"
        "Nothing further is needed from you.\n\n"
        "Nivaranam, on behalf of $store",
    ),
    # The same refund, before the gateway has finished with it. The only
    # sentence that changes is the one that was a claim about the money, and
    # it is the only one that mattered: a gateway that answered `accepted`
    # has not told us the money is back, so neither do we (ADR-061).
    "refund_on_its_way": (
        "Refund for order $order_ref",
        "Namaste,\n\n"
        "We have sent a refund of $amount for order $order_ref back to the payment "
        "it came from. The bank has it and has not confirmed it yet; that usually "
        "takes up to 5 working days.\n\n"
        "Nothing further is needed from you. If it has not arrived by then, reply to "
        "this message and a person will check it.\n\n"
        "Nivaranam, on behalf of $store",
    ),
    "denied": (
        "About your request for order $order_ref",
        "Namaste,\n\n"
        "We looked at order $order_ref against our delivery and payment records, and "
        "they do not support a refund for this request.\n\n"
        "If you think the records are wrong, reply to this message and a person will "
        "read it.\n\n"
        "Nivaranam, on behalf of $store",
    ),
    "informed": (
        "About order $order_ref",
        "Namaste,\n\n"
        "Thank you for writing in about order $order_ref. There is no refund to make "
        "for this request, and we have recorded what you told us.\n\n"
        "If something still needs fixing, reply and a person will read it.\n\n"
        "Nivaranam, on behalf of $store",
    ),
    "with_a_person": (
        "Your request for order $order_ref is with a colleague",
        "Namaste,\n\n"
        "Your request about order $order_ref needs a person to look at it, so we have "
        "passed it to a colleague. You do not need to do anything.\n\n"
        "Nivaranam, on behalf of $store",
    ),
    "no_order_named": (
        "Which order is this about?",
        "Namaste,\n\n"
        "We would like to help, and we could not find an order number in your message. "
        "Reply with the order number and we will look straight away.\n\n"
        "Nivaranam, on behalf of $store",
    ),
}

#: Which template each outcome gets. `human` is the interesting one: the
#: customer is told a person is looking, which is true and is better than
#: silence, and the reply goes out before the person has decided.
BY_OUTCOME: dict[Outcome, str] = {
    Outcome.REFUND: "refund_sent",
    Outcome.DENY: "denied",
    Outcome.INFORM: "informed",
    Outcome.HUMAN: "with_a_person",
}


@dataclass(frozen=True, slots=True)
class RenderedReply:
    template: str
    subject: str
    body: str


def rupees(amount_paise: int) -> str:
    """Paise to a string a person reads. Integer arithmetic only.

    `divmod` rather than dividing: `89900 / 100` is a float, and a float is
    how money becomes 898.9999999999999 in a message to a customer.
    """
    whole, paise = divmod(amount_paise, 100)
    return f"Rs {whole}.{paise:02d}"


def render(
    *,
    outcome: Outcome,
    order_ref: str | None,
    amount_paise: int,
    store_name: str,
    reason: str = "",
    refund_settled: bool = True,
) -> RenderedReply:
    """Choose a template and fill it in.

    `reason` selects a more specific template where one exists, and is never
    substituted into the body -- a reason code is for us, not for the person
    reading.

    `refund_settled` is the one piece of state from outside the decision that
    a reply is allowed to depend on. It defaults to `True` because every
    gateway in the project before `razorpay` could only settle, and a default
    of `False` would have every simulated refund hedging about a bank that
    was never involved.
    """
    if reason == "no_order_named":
        name = "no_order_named"
    elif outcome is Outcome.REFUND and not refund_settled:
        name = "refund_on_its_way"
    else:
        name = BY_OUTCOME[outcome]
    subject_template, body_template = TEMPLATES[name]

    values = {
        "order_ref": order_ref or "(not given)",
        "amount": rupees(amount_paise),
        "store": store_name,
    }

    return RenderedReply(
        template=name,
        subject=Template(subject_template).substitute(values),
        body=Template(body_template).substitute(values),
    )


def dedupe_key(tenant_id: str, ticket_id: int, template: str) -> str:
    """One key per ticket and template.

    Includes the template so a ticket that was refused by a reviewer after
    being told "a colleague is looking" can still send the second message.
    It does not include a timestamp or an attempt number: that is the whole
    point, since a retry after a crash must produce the same key.
    """
    safe_tenant = "".join(ch if ch.isalnum() else "-" for ch in tenant_id)
    return f"{safe_tenant}-{ticket_id}-{template}"

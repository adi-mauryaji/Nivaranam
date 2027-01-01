"""The showcase shop: buy something, pay for it, then complain about it.

This is a demonstration surface, not part of the system, and it lives here for
a reason the import table states by omission: nothing may import
`storefront`. A pipeline that can reach its own traffic generator could be
shown passing tickets it had arranged to pass. So the shop serves itself, from
inside the package it belongs to, and `showcase.py` -- a composition root --
is the only thing that knows both this app and the desk's.

What it may touch is therefore narrow and deliberate. It writes the
merchant's order book through `shop.book`, raises tickets through
`store.tickets.intake`, which is the same front door a webhook uses, and talks
to Razorpay's sandbox through `till`. It cannot see `policy`, `pipeline` or
`adapters`: this shop can take a payment and raise a complaint, and it cannot
decide anything about one.

The five lines it does not cross
--------------------------------

**Nothing is booked before the provider confirms.** `/api/checkout` opens an
order at Razorpay and writes nothing here. `/api/paid` verifies the signature,
asks the provider what it actually holds, and only then writes the order. An
order written on the browser's word is an order that may never have been paid
for, and the refund stage would later aim at a payment that does not exist.

**The basket rides with the order, at the provider.** Holding it in this
process would mean a restart orphaning a real sandbox payment. The skus go in
the order's notes and come back from `till.what_was_ordered`.

**The price is the shop's.** The request carries skus. What a lamp costs is
not the visitor's to say, and a posted `amount_paise` is ignored rather than
trusted, except on the one line the visitor is openly invited to invent -- and
that one is capped by the till.

**Every ticket is `data_origin = 'synthetic'`.** That is the column
`nivaranam check` counts for real tickets. A demo visitor is not a customer,
and no traffic from here may ever say otherwise.

**The store must run on `test` money.** Simulated money on our side with a
real sandbox payment on theirs would be two records disagreeing about the same
order. Live money in a shop selling invented goods would be a charge for
nothing. Both are refused with a 503 that says which it found, before any
order is opened.

Who the visitor is
------------------

Nobody signs in. Each browser gets a `shopper` cookie holding a customer
reference, so a second visit is the same customer -- which is what makes S4,
the rule about how often this customer has been refunded, reachable in a
demonstration at all. The reference is random and carries nothing about the
person.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Callable, Iterator, Literal, TypeAlias

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from nivaranam.store.db import DbConnection, connection
from nivaranam.store.tickets import intake
from nivaranam.storefront.catalogue import CATALOGUE, Item
from nivaranam.storefront.shop import Outcome, book
from nivaranam.storefront.till import MAX_PAISE, RefusedToTake, Till, TillUnavailable

#: The cookie that makes a second visit the same customer.
SHOPPER_COOKIE = "nivaranam_shopper"
SHOPPER_DAYS = 30

#: At most this many lines in one basket. A demonstration does not need more,
#: and the notes that carry the basket to the provider have a size limit.
MAX_LINES = 4

#: What the visitor can say happened to their order, and the fulfilment
#: outcome each one writes. The wording is theirs; the records are written to
#: agree with it, because an order that says `delivered` with no delivery
#: event makes H3 and S3 read differently from the same order with one.
HAPPENED: dict[str, tuple[Outcome, float]] = {
    "delivered": ("delivered", 6.0),
    "never_arrived": ("in_transit", 9.0),
    "cancelled": ("cancelled", 4.0),
    "returned": ("returned", 14.0),
}

_BY_SKU: dict[str, Item] = {item.sku: item for item in CATALOGUE}

#: The six, in the order the worker runs them.
STAGES: tuple[str, ...] = ("gather", "assess", "decide", "approve", "refund", "reply")

#: Where `npm run build:showcase` writes, and therefore where the pages are
#: read from. Inside the package that serves them, for the same reason the
#: desk's build writes inside `web/`: one process, one port, nothing to
#: configure twice.
STATIC_DIR = Path(__file__).parent / "static"

#: Each page's address and the file the build gave it. Three documents, three
#: addresses, no single-page fallback: a link to `/fl0w` should be a 404 and
#: not a page that looks fine.
PAGES = {"/": "index.html", "/shop": "shop.html", "/flow": "flow.html"}


class RefusedToShop(Exception):
    """The shop will not open. The reason is about the store, not the request."""


# --- what the page sends and is sent ------------------------------------------


class CustomLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=80)
    amount_paise: int = Field(gt=0, le=MAX_PAISE)


class Basket(BaseModel):
    """A basket is skus. Any price in here is read and ignored."""

    model_config = ConfigDict(extra="ignore")

    skus: list[str] = Field(default_factory=list, max_length=MAX_LINES)
    custom: CustomLine | None = None
    happened: Literal["delivered", "never_arrived", "cancelled", "returned"] = (
        "delivered"
    )


class Opened(BaseModel):
    order_id: str
    amount_paise: int
    currency: str
    key_id: str
    lines: list[str]


class Paid(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=64)
    payment_id: str = Field(min_length=1, max_length=64)
    signature: str = Field(min_length=1, max_length=256)


class Booked(BaseModel):
    order_ref: str
    amount_paise: int
    lines: list[str]
    happened: str


class Complaint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_ref: str = Field(min_length=1, max_length=64)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)


class Raised(BaseModel):
    ticket_id: int
    created: bool


class SoldItem(BaseModel):
    sku: str
    description: str
    amount_paise: int


class Catalogue(BaseModel):
    items: list[SoldItem]
    currency: str
    ceiling_paise: int


class Limits(BaseModel):
    """What the hall quotes, all of it from the store's own policy row."""

    auto_refund_ceiling_paise: int
    unprovable_ceiling_paise: int
    unprovable_daily_store_cap_paise: int
    damage_claim_window_days: int
    max_refunds_in_window: int
    policy_version: str
    captured_paise: int
    #: False when no order has been bought yet and the figure is an example.
    #: The page says which, rather than presenting one as the other.
    captured_is_real: bool
    rules: int
    hard_rules: int


class Waiting(BaseModel):
    #: A ticket holds one `body` and no subject column. The shop's form asks
    #: for a subject line, and `intake` joins it onto the body, so the first
    #: line is a label only because this shop wrote it that way. The name says
    #: that, rather than claiming the system stores a subject.
    ticket_id: int
    first_line: str
    order_ref: str
    done: int
    stages: int


class Queue(BaseModel):
    tickets: list[Waiting]


class Wrote(BaseModel):
    """What the visitor put in. The only thing the model ever reads.

    One field, because the ticket holds one field. The page renders it with
    the line breaks intact, so the subject line the shop's form collected sits
    where the customer put it -- and a ticket that arrived from somewhere else,
    with no subject at all, is shown exactly as it came.
    """

    ticket_id: int
    body: str
    order_ref: str
    customer_ref: str


class Step(BaseModel):
    stage: str
    status: str
    attempt: int
    error_code: str | None
    error_text: str | None
    took_ms: int | None
    #: What this stage produced, as short labelled lines. Empty until it runs.
    came_out: list[tuple[str, str]]


class Flow(BaseModel):
    ticket: Wrote
    stages: list[Step]


@dataclass(frozen=True, slots=True)
class _Shop:
    """Everything this app was built around. No composition root in sight."""

    database_url: str
    tenant_id: str
    till: Till
    policy_version: str


def _shop(request: Request) -> _Shop:
    """The shop this app was built around. Never a newly composed one."""
    state: _Shop = request.app.state.shop
    return state


def _db(request: Request) -> Iterator[DbConnection]:
    """One connection per request, closed when the request ends."""
    with connection(request.app.state.shop.database_url) as conn:
        yield conn


#: Route parameter aliases, at module level for the same reason `web/api.py`
#: keeps its there: a name bound inside a function is a variable and not a
#: type, and annotating with one is invisible to a type checker.
Db: TypeAlias = Annotated[DbConnection, Depends(_db)]
Me: TypeAlias = Annotated[_Shop, Depends(_shop)]
Shopper: TypeAlias = Annotated[str | None, Cookie(alias=SHOPPER_COOKIE)]


# --- the app ------------------------------------------------------------------


def create_shop(
    *,
    database_url: str,
    tenant_id: str,
    till: Till,
    policy_version: str,
    static_dir: Path | None = None,
) -> FastAPI:
    """Build the shop around one store and one till.

    Narrow on purpose: a database url, which store to trade in, something that
    can take money, and which policy row the hall should quote. `storefront/`
    may not import the composition root, so there is no default here and no
    `build()` to fall back on.

    `static_dir` is where the built pages are read from. It has a default
    because the build writes into the package; it is a parameter so a test can
    point at a directory that is not there and see what a fresh clone sees.
    """
    app = FastAPI(
        title="Nivaranam showcase shop",
        summary="A pretend shop. Test money, invented goods, synthetic tickets.",
        version="0.1.0",
    )
    app.state.shop = _Shop(
        database_url=database_url,
        tenant_id=tenant_id,
        till=till,
        policy_version=policy_version,
    )

    def _open_for_business(conn: DbConnection, me: _Shop) -> None:
        """Refuse before anything is opened, not after somebody has paid."""
        with conn.cursor() as cur:
            cur.execute(
                "select money_mode from tenant where tenant_id = %s", (me.tenant_id,)
            )
            row = cur.fetchone()
        if row is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"there is no store {me.tenant_id!r} to shop in. Register one "
                    f"with test money first: nivaranam store add."
                ),
            )
        mode = str(row["money_mode"])
        if mode == "live":
            raise HTTPException(
                status_code=503,
                detail=(
                    f"{me.tenant_id} runs on live money. This shop sells invented "
                    f"goods; it will not open a till against a live store."
                ),
            )
        if mode != "test":
            raise HTTPException(
                status_code=503,
                detail=(
                    f"{me.tenant_id} runs on {mode} money, and this shop takes real "
                    f"sandbox payments. Pretend money here and a confirmed payment "
                    f"at the provider would be two records disagreeing about one "
                    f"order. Register a store with test money."
                ),
            )

    def _shopper(response: Response, cookie: str | None) -> str:
        """This browser's customer reference, minted on first sight."""
        if cookie and cookie.startswith("cust-shop-") and len(cookie) <= 32:
            return cookie
        fresh = f"cust-shop-{secrets.token_hex(5)}"
        response.set_cookie(
            SHOPPER_COOKIE,
            fresh,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=SHOPPER_DAYS * 24 * 3600,
        )
        return fresh

    # --- the counter ----------------------------------------------------------

    @app.get("/api/catalogue")
    def catalogue() -> Catalogue:
        return Catalogue(
            items=[
                SoldItem(
                    sku=item.sku,
                    description=item.description,
                    amount_paise=item.amount_paise,
                )
                for item in CATALOGUE
            ],
            currency="INR",
            ceiling_paise=MAX_PAISE,
        )

    @app.post("/api/checkout")
    def checkout(
        basket: Basket,
        conn: Db,
        me: Me,
        response: Response,
        shopper: Shopper = None,
    ) -> Opened:
        _open_for_business(conn, me)
        _shopper(response, shopper)

        lines = _price(basket)
        total = sum(amount for _, amount in lines)
        if total > MAX_PAISE:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"that basket comes to {total} paise, above this shop's ceiling "
                    f"of {MAX_PAISE}. It sells invented goods to show a pipeline."
                ),
            )

        receipt = f"SHOP-{secrets.token_hex(4).upper()}"
        try:
            intent = me.till.open_an_order(
                amount_paise=total,
                receipt=receipt,
                notes={
                    "basket": _pack(basket),
                    "happened": basket.happened,
                    "receipt": receipt,
                },
            )
        except RefusedToTake as refusal:
            raise HTTPException(status_code=400, detail=str(refusal)) from refusal
        except TillUnavailable as outage:
            raise HTTPException(status_code=502, detail=str(outage)) from outage

        return Opened(
            order_id=intent.order_id,
            amount_paise=intent.amount_paise,
            currency=intent.currency,
            key_id=intent.key_id,
            lines=[name for name, _ in lines],
        )

    @app.post("/api/paid")
    def paid(
        payment: Paid,
        conn: Db,
        me: Me,
        response: Response,
        shopper: Shopper = None,
    ) -> Booked:
        """Confirm with the provider, then write the order. In that order."""
        _open_for_business(conn, me)
        customer_ref = _shopper(response, shopper)

        try:
            taken = me.till.check(
                order_id=payment.order_id,
                payment_id=payment.payment_id,
                signature=payment.signature,
            )
            notes = me.till.what_was_ordered(payment.order_id)
        except RefusedToTake as refusal:
            raise HTTPException(status_code=400, detail=str(refusal)) from refusal
        except TillUnavailable as outage:
            raise HTTPException(status_code=502, detail=str(outage)) from outage

        basket = _unpack(notes.get("basket", ""))
        if not basket:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"the provider holds {payment.order_id} with no basket on it, so "
                    f"there is nothing to book. The payment is theirs and ours "
                    f"agrees with it; nothing was written here."
                ),
            )

        outcome, age_days = HAPPENED.get(notes.get("happened", ""), HAPPENED["delivered"])
        # The order reference is the provider's payment id, so the merchant's
        # book and the gateway name the same thing. A second POST with the
        # same payment upserts onto the same row rather than booking twice.
        order_ref = f"SHOP-{taken.payment_id[4:].upper()}"
        written = book(
            conn,
            tenant_id=me.tenant_id,
            order_ref=order_ref,
            customer_ref=customer_ref,
            items=basket,
            placed_at=datetime.now(tz=UTC) - timedelta(days=age_days),
            outcome=outcome,
            payment_ref=taken.payment_id,
        )
        conn.commit()

        return Booked(
            order_ref=written.order_ref,
            amount_paise=written.total_paise,
            lines=[item.description for _, item in written.lines],
            happened=written.outcome,
        )

    @app.post("/api/complaint")
    def complain(
        complaint: Complaint,
        conn: Db,
        me: Me,
        response: Response,
        shopper: Shopper = None,
    ) -> Raised:
        _open_for_business(conn, me)
        customer_ref = _shopper(response, shopper)

        with conn.cursor() as cur:
            cur.execute(
                "select order_ref from shop.orders where tenant_id = %s "
                "and order_ref = %s and customer_ref = %s",
                (me.tenant_id, complaint.order_ref, customer_ref),
            )
            row = cur.fetchone()
        if row is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"this browser has no order {complaint.order_ref!r} in this shop. "
                    f"Buy something first, in this browser."
                ),
            )

        ticket, created = intake(
            conn,
            tenant_id=me.tenant_id,
            customer_ref=customer_ref,
            order_ref=complaint.order_ref,
            subject=complaint.subject,
            body=complaint.body,
            source="showcase-shop",
            # Not negotiable, and the reason is in this module's docstring.
            data_origin="synthetic",
        )
        conn.commit()
        return Raised(ticket_id=ticket.id, created=created)

    @app.get("/api/limits")
    def limits(conn: Db, me: Me) -> Limits:
        """The numbers the hall quotes, read from the store's own policy row.

        The page keeps the placeholder figures in its markup so it is readable
        with the server down, and replaces them with these. Hard-coding them
        would make the hall a drawing of the system rather than a window onto
        it, and the first changed limit would turn it into a quiet lie.
        """
        with conn.cursor() as cur:
            cur.execute(
                "select auto_refund_ceiling_paise, unprovable_ceiling_paise, "
                "unprovable_daily_store_cap_paise, damage_claim_window_days, "
                "max_refunds_in_window from policy_version where version = %s",
                (me.policy_version,),
            )
            policy = cur.fetchone()
            # What the hall puts behind the glass: the last order this shop
            # actually took money for, so H3's limit on the page is a real
            # order's limit.
            cur.execute(
                "select sum(p.amount_paise) as captured from shop.payments p "
                "where p.tenant_id = %s and p.captured "
                "and p.order_ref = ("
                "  select order_ref from shop.orders where tenant_id = %s "
                "  order by placed_at desc limit 1)",
                (me.tenant_id, me.tenant_id),
            )
            order = cur.fetchone()

        if policy is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"there is no policy row {me.policy_version!r} to quote. The hall "
                    f"will not invent one."
                ),
            )
        captured = order["captured"] if order and order["captured"] else None

        return Limits(
            auto_refund_ceiling_paise=int(policy["auto_refund_ceiling_paise"]),
            unprovable_ceiling_paise=int(policy["unprovable_ceiling_paise"]),
            unprovable_daily_store_cap_paise=int(
                policy["unprovable_daily_store_cap_paise"]
            ),
            damage_claim_window_days=int(policy["damage_claim_window_days"]),
            max_refunds_in_window=int(policy["max_refunds_in_window"]),
            policy_version=me.policy_version,
            captured_paise=int(captured) if captured is not None else 498_000,
            captured_is_real=captured is not None,
            rules=8,
            hard_rules=5,
        )

    @app.get("/api/queue")
    def queue(conn: Db, me: Me) -> Queue:
        """The showcase's own recent tickets, newest first."""
        with conn.cursor() as cur:
            cur.execute(
                "select t.id, split_part(t.body, chr(10), 1) as first_line, "
                "  t.order_ref, t.created_at, "
                "  count(*) filter (where s.status = 'done') as done, "
                "  count(*) as stages "
                "from ticket t join ticket_stage s "
                "  on s.tenant_id = t.tenant_id and s.ticket_id = t.id "
                "where t.tenant_id = %s "
                "group by t.id, t.body, t.order_ref, t.created_at "
                "order by t.created_at desc limit 12",
                (me.tenant_id,),
            )
            rows = cur.fetchall()
        return Queue(
            tickets=[
                Waiting(
                    ticket_id=int(row["id"]),
                    first_line=str(row["first_line"] or ""),
                    order_ref=str(row["order_ref"] or ""),
                    done=int(row["done"]),
                    stages=int(row["stages"]),
                )
                for row in rows
            ]
        )

    @app.get("/api/flow/{ticket_id}")
    def flow(ticket_id: int, conn: Db, me: Me) -> Flow:
        """Where one ticket has got to, stage by stage.

        Only this store's tickets. The desk's store holds the evidence -- the
        hundred tickets and every run against them -- and an open page must
        not be a way to read it.
        """
        with conn.cursor() as cur:
            cur.execute(
                "select id, body, order_ref, customer_ref, created_at "
                "from ticket where tenant_id = %s and id = %s",
                (me.tenant_id, ticket_id),
            )
            ticket = cur.fetchone()
            if ticket is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"this showcase has no ticket {ticket_id}.",
                )

            cur.execute(
                "select stage, status, attempt, error_code, error_text, "
                "started_at, finished_at from ticket_stage "
                "where tenant_id = %s and ticket_id = %s "
                "order by array_position(%s::text[], stage), attempt",
                (me.tenant_id, ticket_id, list(STAGES)),
            )
            stages = cur.fetchall()

            cur.execute(
                "select claim_type, line_item_ids, contradiction, needs_human, "
                "summary, model_id, tokens_in, tokens_out, latency_ms "
                "from assessment where tenant_id = %s and ticket_id = %s "
                "order by id desc limit 1",
                (me.tenant_id, ticket_id),
            )
            assessment = cur.fetchone()

            cur.execute(
                "select id, outcome, amount_paise, proposed_amount_paise, reason, "
                "findings, unprovable, policy_version from decision "
                "where tenant_id = %s and ticket_id = %s order by id desc limit 1",
                (me.tenant_id, ticket_id),
            )
            decision = cur.fetchone()

            approval = None
            refund = None
            if decision is not None:
                cur.execute(
                    "select reviewer, approved, note from approval "
                    "where tenant_id = %s and decision_id = %s",
                    (me.tenant_id, decision["id"]),
                )
                approval = cur.fetchone()
                cur.execute(
                    "select state, amount_paise, gateway_ref, unprovable "
                    "from refund where tenant_id = %s and decision_id = %s "
                    "order by id desc limit 1",
                    (me.tenant_id, decision["id"]),
                )
                refund = cur.fetchone()

            cur.execute(
                "select template, delivered from reply "
                "where tenant_id = %s and ticket_id = %s order by id desc limit 1",
                (me.tenant_id, ticket_id),
            )
            reply = cur.fetchone()

        return Flow(
            ticket=Wrote(
                ticket_id=int(ticket["id"]),
                body=str(ticket["body"] or ""),
                order_ref=str(ticket["order_ref"] or ""),
                customer_ref=str(ticket["customer_ref"] or ""),
            ),
            stages=[
                Step(
                    stage=str(row["stage"]),
                    status=str(row["status"]),
                    attempt=int(row["attempt"]),
                    error_code=row["error_code"],
                    error_text=row["error_text"],
                    took_ms=_took(row["started_at"], row["finished_at"]),
                    came_out=_came_out(
                        str(row["stage"]), assessment, decision, approval, refund, reply
                    ),
                )
                for row in stages
            ],
        )

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "shop": app.state.shop.tenant_id}

    # --- the pages ------------------------------------------------------------
    #
    # Registered last, so every route above owns its path. The assets are a
    # mount and the three documents are routes; there is no mount at `/`,
    # because one would swallow the API it is meant to sit beside.

    root = STATIC_DIR if static_dir is None else static_dir

    if (root / "index.html").is_file():
        app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")
        for path, filename in PAGES.items():
            app.add_api_route(
                path,
                _serves(root / filename),
                methods=["GET"],
                include_in_schema=False,
                response_class=FileResponse,
            )
    else:
        # A fresh clone has no `static/`. Starting anyway is right -- the API
        # works, and `nivaranam check` should not need a Node toolchain -- but
        # the page has to say so, in the one sentence that fixes it.
        app.add_api_route(
            "/",
            _not_built(root),
            methods=["GET"],
            include_in_schema=False,
            response_class=HTMLResponse,
        )

    return app


def _serves(page: Path) -> Callable[[], FileResponse]:
    """A route that returns one built document.

    `no-store` on the documents and nothing on the assets: the documents are
    small and name hashed assets, so a browser holding yesterday's
    `index.html` is the one way to be served a page whose stylesheet no longer
    exists.
    """

    def serve() -> FileResponse:
        return FileResponse(page, headers={"Cache-Control": "no-store"})

    return serve


def _not_built(root: Path) -> Callable[[], HTMLResponse]:
    """What the root says when nobody has built the pages yet."""

    def serve() -> HTMLResponse:
        return HTMLResponse(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            "<title>Nivaranam showcase &mdash; not built</title></head>"
            '<body style="font-family:ui-monospace,monospace;background:#0a1017;'
            'color:#e9eff3;padding:3rem 1.5rem;line-height:1.6">'
            '<h1 style="font-size:1.2rem">The showcase pages have not been built.</h1>'
            "<p>The API on this port is working. The three pages are not here yet:</p>"
            '<pre style="color:#67cbdb">cd frontend &amp;&amp; npm install '
            "&amp;&amp; npm run build:showcase</pre>"
            f'<p style="color:#8ba0ae">They are read from {root}</p>'
            "</body></html>",
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )

    return serve


# --- the basket ---------------------------------------------------------------


def _price(basket: Basket) -> list[tuple[str, int]]:
    """What the basket costs, at the shop's prices and nobody else's."""
    lines: list[tuple[str, int]] = []
    for sku in basket.skus:
        item = _BY_SKU.get(sku)
        if item is None:
            raise HTTPException(
                status_code=400, detail=f"this shop does not sell {sku}."
            )
        lines.append((item.description, item.amount_paise))
    if basket.custom is not None:
        lines.append((basket.custom.description, basket.custom.amount_paise))
    if not lines:
        raise HTTPException(
            status_code=422, detail="an empty basket has nothing to pay for."
        )
    if len(lines) > MAX_LINES:
        raise HTTPException(
            status_code=400,
            detail=f"at most {MAX_LINES} things in one basket, to keep the demo short.",
        )
    return lines


def _pack(basket: Basket) -> str:
    """The basket as one short string, to ride with the order at the provider."""
    parts = list(basket.skus)
    if basket.custom is not None:
        safe = basket.custom.description.replace("~", "-").replace(",", " ")
        parts.append(f"~{safe}~{basket.custom.amount_paise}")
    return ",".join(parts)


def _unpack(packed: str) -> tuple[Item, ...]:
    """Read a basket back. Unknown skus are dropped rather than guessed at."""
    items: list[Item] = []
    for part in packed.split(","):
        if not part:
            continue
        if part.startswith("~"):
            _, description, amount = part.split("~", 2)
            if amount.isdigit():
                items.append(Item("SKU-CUSTOM", description, int(amount)))
            continue
        item = _BY_SKU.get(part)
        if item is not None:
            items.append(item)
    return tuple(items)


# --- what each stage has to show for itself -----------------------------------


def _took(started: Any, finished: Any) -> int | None:
    if started is None or finished is None:
        return None
    return max(0, int((finished - started).total_seconds() * 1000))


#: The keys in `came_out` whose value is a plain paise integer rather than a
#: sentence. The page formats them, because the page already owns the one
#: rule for what an amount looks like -- rupee sign, Indian grouping, two
#: decimals -- and a second copy of that rule here is how the two drift until
#: one screen says 1,23,456 and another says 123,456 for the same money.
MONEY_KEYS = ("amount", "put to a person")


def _money(paise: Any) -> str:
    """Paise, as digits. Not formatted, and deliberately not."""
    return str(int(paise))


def _came_out(
    stage: str,
    assessment: Any,
    decision: Any,
    approval: Any,
    refund: Any,
    reply: Any,
) -> list[tuple[str, str]]:
    """The artifact each stage wrote, in a few lines a visitor can read.

    Deliberately not the whole row. The point of the page is where data goes,
    and a dump of every column answers a different question badly.
    """
    if stage == "gather" and decision is not None:
        return [("policy", str(decision["policy_version"]))]

    if stage == "assess" and assessment is not None:
        lines = list(assessment["line_item_ids"] or [])
        out = [
            ("claim type", str(assessment["claim_type"])),
            ("lines named", ", ".join(lines) if lines else "none"),
            ("model", str(assessment["model_id"])),
        ]
        if assessment["contradiction"]:
            out.append(("contradiction", "the records disagree with the words"))
        if assessment["needs_human"]:
            out.append(("asked for a person", "yes"))
        if assessment["latency_ms"]:
            out.append(("model took", f"{int(assessment['latency_ms'])} ms"))
        if assessment["tokens_in"] or assessment["tokens_out"]:
            out.append(
                (
                    "tokens",
                    f"{int(assessment['tokens_in'])} in, "
                    f"{int(assessment['tokens_out'])} out",
                )
            )
        return out

    if stage == "decide" and decision is not None:
        out = [
            ("outcome", str(decision["outcome"])),
            ("reason", str(decision["reason"])),
        ]
        if int(decision["amount_paise"]):
            out.append(("amount", _money(decision["amount_paise"])))
        if int(decision["proposed_amount_paise"]):
            out.append(
                ("put to a person", _money(decision["proposed_amount_paise"]))
            )
        findings = decision["findings"] or []
        if findings:
            out.append(
                ("rules that fired", ", ".join(str(f) for f in findings))
            )
        if decision["unprovable"]:
            out.append(("spends the unprovable allowance", "yes"))
        return out

    if stage == "approve" and approval is not None:
        return [
            ("answered by", str(approval["reviewer"])),
            ("answer", "approved" if approval["approved"] else "refused"),
            ("note", str(approval["note"] or "none")),
        ]

    if stage == "refund" and refund is not None:
        out = [
            ("state", str(refund["state"])),
            ("amount", _money(refund["amount_paise"])),
        ]
        if refund["gateway_ref"]:
            out.append(("at the provider", str(refund["gateway_ref"])))
        return out

    if stage == "reply" and reply is not None:
        return [
            ("template", str(reply["template"])),
            ("sent", "yes" if reply["delivered"] else "not yet"),
        ]

    return []

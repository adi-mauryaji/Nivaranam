"""A store that runs: orders get booked, shipped, and complained about.

What this is for. Every figure this project reports was produced from tickets
and orders loaded out of a frozen JSON file. That is the right way to score a
system and the wrong way to show one -- a queue that appears fully formed the
instant you seed it looks like a fixture, because it is one. This module makes
the same records arrive the way they would in a shop: an order is placed, paid
for, dispatched, maybe delivered, and some days later the customer writes in.

What this is not, and the lines are load-bearing:

* **It is not a real store, and M14 stays 0.** Every ticket is written with
  `data_origin = 'synthetic'`, which is the column `nivaranam check` counts for
  M14, so no amount of simulated traffic can move that metric. The store must
  also already be registered with simulated money; this module refuses to
  invent one, the same refusal ADR-070 put on the seeder.
* **It does not close weakness 11.5.** The blueprint asks for twenty tickets
  written by somebody else. These are written from `catalogue.COMPLAINTS`, by
  the same author as the rules, so they carry the same assumptions about what a
  complaint looks like. Traffic is not an outside opinion.
* **It never says what the answer is.** The ticket carries the customer's words
  and nothing else. The claim type below only chooses the wording; it is not
  written to the database and the pipeline never sees it. What the report calls
  the "intended" claim is therefore a label on the *input*, not a hint -- the
  model still has to read the text and decide, and it is free to disagree.

A deliberate share of the complaints contradict the records -- a non-delivery
claim about an order the courier delivered, a refund chased on a return nobody
sent back. Real queues are full of these, through fraud and through honest
confusion, and a demonstration in which every claim is true shows only half of
what the system does. Refusing is the other half.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TypeVar, cast

from nivaranam.store.db import DbConnection
from nivaranam.store.tickets import intake

from .catalogue import CATALOGUE, COMPLAINTS, SUBJECTS, Item
from .shop import OUTCOMES, Booked, Outcome, book

__all__ = ["RefusedToSimulate", "StorefrontReport", "run"]


class RefusedToSimulate(Exception):
    """The store is not one this module may put pretend traffic into."""


#: Which fulfilment outcomes make each claim true against the records. A claim
#: drawn against any other outcome is a false claim, which is the point of
#: having the table: both kinds are generated from it.
_SUPPORTED_BY: dict[str, tuple[Outcome, ...]] = {
    "not_delivered": ("in_transit", "dispatched"),
    "damaged_or_wrong_item": ("delivered",),
    "returned_not_refunded": ("returned",),
    "cancelled_not_refunded": ("cancelled",),
    "changed_mind": ("delivered",),
    "status_question": ("in_transit", "dispatched", "delivered"),
}

#: How often each claim turns up. Non-delivery and damage lead because they do
#: in any real queue. `duplicate_charge` is absent on purpose: this store
#: captures one payment an order, so a duplicate-charge ticket would be a claim
#: the records cannot speak to at all, which teaches nothing. It belongs here
#: once the store can book a double capture.
_CLAIM_WEIGHTS: tuple[tuple[str, int], ...] = (
    ("not_delivered", 30),
    ("damaged_or_wrong_item", 24),
    ("returned_not_refunded", 14),
    ("cancelled_not_refunded", 12),
    ("changed_mind", 12),
    ("status_question", 8),
)

#: The share of complaints the records contradict.
FALSE_CLAIM_SHARE = 0.3


@dataclass(slots=True)
class StorefrontReport:
    """What one run of the store produced."""

    tenant_id: str
    seed: int
    days: int
    orders_booked: int = 0
    orders_existing: int = 0
    tickets_raised: int = 0
    tickets_existing: int = 0
    customers: int = 0
    by_outcome: dict[str, int] = field(default_factory=dict)
    by_claim: dict[str, int] = field(default_factory=dict)
    supported: int = 0
    contradicted: int = 0
    value_booked_paise: int = 0

    def lines(self) -> list[str]:
        """The report as text, for the command line."""
        rupees = self.value_booked_paise / 100
        out = [
            f"store        {self.tenant_id} (simulated money, synthetic tickets)",
            f"seed         {self.seed}, over the last {self.days} days",
            f"orders       {self.orders_booked} booked"
            + (f", {self.orders_existing} already there" if self.orders_existing else ""),
            f"value        Rs {rupees:,.2f} captured across those orders",
            f"customers    {self.customers}",
            f"tickets      {self.tickets_raised} raised"
            + (f", {self.tickets_existing} already there" if self.tickets_existing else ""),
            f"             {self.supported} match the records, "
            f"{self.contradicted} contradict them",
        ]
        if self.by_outcome:
            parts = ", ".join(f"{k} {v}" for k, v in sorted(self.by_outcome.items()))
            out.append(f"fulfilment   {parts}")
        if self.by_claim:
            parts = ", ".join(f"{k} {v}" for k, v in sorted(self.by_claim.items()))
            out.append(f"complaints   {parts}")
        out.append("M14 is unchanged: these tickets are synthetic, and no store is live.")
        return out


#: Generic so a weighted draw keeps the type it was given. Without it the
#: fulfilment draw comes back as a plain `str` and the caller has to suppress
#: the error, which is the wrong trade: `Outcome` is a closed set, and the
#: whole reason it is one is that `shop.py` matches on it.
_Choice = TypeVar("_Choice", bound=str)


def _pick(rng: random.Random, weighted: tuple[tuple[_Choice, int], ...]) -> _Choice:
    population = [name for name, _ in weighted]
    weights = [weight for _, weight in weighted]
    return rng.choices(population, weights=weights, k=1)[0]


def _check_store(conn: DbConnection, tenant_id: str) -> None:
    """Refuse anything but an existing store whose money is pretend."""
    with conn.cursor() as cur:
        cur.execute("select money_mode from tenant where tenant_id = %s", (tenant_id,))
        row = cur.fetchone()

    if row is None:
        raise RefusedToSimulate(
            f"{tenant_id} is not a registered store. Pretend traffic does not get to "
            f"invent one -- run `nivaranam store` first, which is where the money mode "
            f"is decided and recorded (ADR-070)."
        )

    money_mode = str(row["money_mode"])
    if money_mode != "simulated":
        raise RefusedToSimulate(
            f"{tenant_id} runs with money_mode {money_mode!r}. Generated orders and "
            f"generated complaints are only safe where the money is simulated: against "
            f"test or live money this would be inventing payments that a gateway has an "
            f"opinion about."
        )


def _order_ref(seed: int, index: int) -> str:
    return f"ORD-SF{seed:02d}{index:03d}"


def run(
    conn: DbConnection,
    *,
    tenant_id: str,
    orders: int = 40,
    complaints: int = 12,
    days: int = 30,
    customers: int = 12,
    seed: int = 1,
    now: datetime | None = None,
) -> StorefrontReport:
    """Book orders over the last `days`, then have some customers write in.

    The same `seed` produces the same store twice: order references and ticket
    external ids are both derived from it, and every write is an upsert keyed
    on them, so a second run reports what already existed instead of doubling
    the queue. That matters because this is the command a demonstration runs,
    and a demonstration gets run again.
    """
    if orders < 1:
        raise RefusedToSimulate("a store with no orders has nothing to complain about")
    if complaints > orders:
        raise RefusedToSimulate(
            f"{complaints} complaints against {orders} orders: every order would need "
            f"more than one, which this store does not yet produce"
        )

    _check_store(conn, tenant_id)

    now = now or datetime.now(tz=UTC)
    rng = random.Random(seed)
    report = StorefrontReport(tenant_id=tenant_id, seed=seed, days=days)

    # A few customers who order often and many who order once. S4 counts
    # refunds a customer has had, so a store where everybody has exactly one
    # order can never reach that rule.
    pool = [f"cust-sf-{index:02d}" for index in range(1, customers + 1)]
    weights = [max(1, customers - index) for index in range(customers)]
    report.customers = customers

    booked: list[Booked] = []
    for index in range(1, orders + 1):
        placed_at = now - timedelta(
            days=rng.uniform(1.0, float(days)), hours=rng.uniform(0, 23)
        )
        # `_pick` is generic, but pyright widens a Literal when it solves a
        # TypeVar, so the draw returns `str`. A narrow cast beats suppressing
        # the error: OUTCOMES is annotated `tuple[tuple[Outcome, int], ...]`,
        # so what is claimed here is checked where the data is declared.
        outcome = cast(Outcome, _pick(rng, OUTCOMES))
        items: tuple[Item, ...] = tuple(
            rng.choice(CATALOGUE) for _ in range(rng.choices([1, 2, 3], [70, 22, 8])[0])
        )
        order = book(
            conn,
            tenant_id=tenant_id,
            order_ref=_order_ref(seed, index),
            customer_ref=rng.choices(pool, weights=weights, k=1)[0],
            items=items,
            placed_at=placed_at,
            outcome=outcome,
        )
        booked.append(order)
        report.orders_booked += 1
        report.value_booked_paise += order.total_paise
        report.by_outcome[order.outcome] = report.by_outcome.get(order.outcome, 0) + 1

    # Complaints come from orders old enough that a customer would have noticed
    # something, newest last so the desk reads like a day's post.
    candidates = sorted(booked, key=lambda order: order.placed_at)
    chosen = rng.sample(candidates, k=complaints)
    chosen.sort(key=lambda order: order.placed_at)

    for index, order in enumerate(chosen, start=1):
        wants_false = rng.random() < FALSE_CLAIM_SHARE
        claim = _choose_claim(rng, order.outcome, wants_false=wants_false)
        supported = order.outcome in _SUPPORTED_BY[claim]

        item = order.lines[0][1]
        body = rng.choice(COMPLAINTS[claim]).format(
            item=item.description.lower(), order=order.order_ref
        )
        subject = rng.choice(SUBJECTS[claim])

        _, created = intake(
            conn,
            tenant_id=tenant_id,
            customer_ref=order.customer_ref,
            order_ref=order.order_ref,
            subject=subject,
            body=body,
            source="storefront",
            # The one value in this module that is not negotiable.
            data_origin="synthetic",
            external_id=f"SF-{seed:02d}-{index:03d}",
        )
        if created:
            report.tickets_raised += 1
            report.by_claim[claim] = report.by_claim.get(claim, 0) + 1
            if supported:
                report.supported += 1
            else:
                report.contradicted += 1
        else:
            report.tickets_existing += 1

    return report


def _choose_claim(rng: random.Random, outcome: str, *, wants_false: bool) -> str:
    """Pick a claim this order could carry, true or false as asked.

    Falls back to a claim that fits when no contradicting one is available, and
    the caller recounts rather than trusting the request -- a report that said
    30% false when the draw could not produce one would be wrong about its own
    contents.
    """
    fits = [
        claim
        for claim, outcomes in _SUPPORTED_BY.items()
        if (outcome in outcomes) is not wants_false
    ]
    if not fits:
        fits = [claim for claim, outcomes in _SUPPORTED_BY.items() if outcome in outcomes]
    weights = [dict(_CLAIM_WEIGHTS).get(claim, 1) for claim in fits]
    return rng.choices(fits, weights=weights, k=1)[0]

# A store that runs: generated traffic, and what it is not allowed to mean

Every number this project has published came out of a frozen JSON file. That
is the right way to score a system and a poor way to show one: a queue that
exists the moment you seed it reads as the fixture it is, because it is one.
`nivaranam storefront` makes the same records arrive the way a shop produces
them -- an order is placed, paid for, dispatched, perhaps delivered, and some
days later that customer writes in.

This report exists mainly to write down what the traffic may **not** be used
for. A generator is the easiest way in the world to make a system look good,
and the honest limits are listed before the run.

---

## 1. The four limits, up front

**M14 stays 0, and cannot be moved from here.** M14 counts live stores and
tickets whose `data_origin` is `real`. Every ticket the storefront writes is
`synthetic`, which is not a convention but a constant in the code with a test
that reads the column back. No volume of generated traffic raises it.

**It does not close weakness 11.5.** The blueprint asks for twenty tickets
written by somebody who did not write the rules. These come from
`storefront/catalogue.py`, written by the same author as the policy, so they
carry the same assumptions about what a complaint looks like. More of them is
more of the same assumption. **11.5 stays open**, and the held-out set still
has to come from a person.

**No score may be quoted from it.** The frozen hundred is where correctness is
measured, under the rule that nothing is ever tuned against it. Traffic whose
claim types the generator chose cannot be scored without scoring the
generator's opinion of what the answer should be.

**It is not a real store.** The command refuses a store whose `money_mode` is
anything but `simulated`, so a generated payment can never be booked beside
test or live money, where a gateway would have an opinion about it.

---

## 2. What it writes, and where the line runs

The storefront writes the *merchant's* records -- `shop.orders`,
`shop.order_lines`, `shop.payments`, `shop.shipment_events` -- which is the far
side of the `CommerceRecords` port, and raises tickets through
`store.tickets.intake`, the same front door a webhook would use. It writes
nothing in `public` that the system itself owns.

The dependency runs one way, and `tests/test_imports.py` enforces it by
omission: no package names `storefront` in its allowed set, so nothing in
`policy/`, `pipeline/`, `adapters/`, `web/` or `mcp_door/` can import it. A
pipeline that could reach its own traffic generator could be shown passing
tickets it had arranged to pass.

Two details are deliberate rather than convenient:

- **The payment is captured even on a cancelled order.** Money taken for an
  order cancelled before dispatch is exactly what a `cancelled_not_refunded`
  claim is about. An order book where cancelling un-captures the payment could
  never produce that case.
- **Status and courier events are written together, from one outcome.** An
  order that says `delivered` with no delivery event makes H3's capture window
  and `s3_damage_claim_in_time` answer a question about a shipment nobody
  made. A generator that set the two independently would produce records no
  courier could have produced.

Prices span the policy's edges on purpose -- items below the unprovable
allowance, around it, and over the per-refund ceiling -- because S1 and S2 mean
nothing in a run that never reaches them.

---

## 3. Both kinds of claim

About 30% of the complaints contradict the records: a non-delivery claim about
an order the courier delivered, a refund chased on a return nobody sent back.
Real queues are full of these, through fraud and through honest confusion, and
a demonstration in which every claim is true shows half of what the system
does. Refusing is the other half.

The generator never tells the pipeline which claim it intended. The ticket
carries the customer's words and nothing else; the claim type picks the
wording and is not written to the database. What this report calls an
"intended" claim is a label on the input, not a hint, and the investigator is
free to disagree with it.

`duplicate_charge` is absent. This store captures one payment an order, so a
duplicate-charge ticket would be a claim the records cannot speak to at all.
It belongs here once the store can book a double capture.

---

## 4. The first run

`nivaranam storefront --orders 60 --complaints 18 --days 30 --seed 7`, against
a fresh `nivaranam_demo`, store `t-demo`, investigator `keyword_rules`:

| | |
|---|---|
| Orders booked | 60, ₹344,974 captured |
| Customers | 12 |
| Fulfilment | delivered 41, cancelled 8, in_transit 4, returned 4, dispatched 3 |
| Complaints raised | 18 — **11 match the records, 7 contradict them** |
| By claim | not_delivered 5, cancelled_not_refunded 3, damaged_or_wrong_item 3, returned_not_refunded 3, changed_mind 2, status_question 2 |

Then `nivaranam run --once`: **90 stages claimed, 67 done, 14 skipped, 9
parked, 0 failed, 0 crashed.** The parks are ADR-069's per-customer hourly
limit doing its job -- eighteen tickets arriving at once across twelve
customers puts several customers over six worked tickets in the hour, and the
seventh is parked rather than refused.

What the system decided:

| Outcome | Tickets | Money |
|---|---|---|
| `refund` | 4 | **₹1,746 paid**, all `refund_proven` |
| `human` | 9 | ₹899 proposed on the one `needs_review` case; 7 `unclassified_ticket`, 1 `nothing_to_refund` |
| `deny` | 3 | ₹0 — `records_do_not_support_the_claim` |
| `inform` | 2 | ₹0 — one status question, one change of mind |

`nivaranam audit` on the result: **4 refunds audited, 0 outside policy.**

### The one number worth reading twice

**Seven of eighteen tickets came back `unclassified_ticket`.** That is
`keyword_rules`, the deliberately dumb baseline that scores 60 of 100 on the
frozen hundred, meeting wording it has no keyword for. It is not evidence
about the model, which was not called. It is, usefully, evidence that the
generated wording is not simply the baseline's keyword list written out
longhand -- had it been, the baseline would have classified all eighteen.

---

## 5. Running it again

The same seed is the same shop. Order references and ticket external ids are
both derived from it and every write is an upsert on the store's own key, so a
second run reports what already existed instead of doubling the queue. This
matters because this is the command a demonstration runs, and a demonstration
gets run again.

```
docker compose up -d db
export NIVARANAM_DATABASE_URL=postgresql://...@127.0.0.1:5433/nivaranam_demo
export NIVARANAM_TENANT=t-demo
nivaranam migrate
nivaranam store --name "Pretend Store"      # simulated money; `live` is refused
nivaranam storefront --orders 60 --complaints 18 --days 30 --seed 7
nivaranam run --once
nivaranam audit
```

The demonstration store is its own database. `nivaranam_eval` is where scoring
happens and `evaluate` refuses a store a worker has run; `nivaranam_test` is
the suite's. Generated traffic belongs in none of them.

---

## 6. What would make this unnecessary

A live store. The moment one real ticket arrives, M14 is 1, the traffic has
nothing to prove, and the phases this project has deliberately not built --
paid key, managed PostgreSQL, reviewer login, Shopify and SMTP -- all have
their trigger.

Until then this is a shop that runs, and says so on every line it prints.

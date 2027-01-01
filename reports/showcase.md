# The showcase: a shop, a pipeline you can watch, and what none of it proves

Everything this project has measured came out of a frozen set of a hundred
tickets. That is how you score a system. It is not how you show one: a
stranger cannot be handed a JSON file and a p95.

The showcase is three pages somebody can touch. A visitor buys an invented
thing with a real Razorpay sandbox payment, complains about it, and then
watches their own complaint move through the six stages that decide whether
money goes back. It runs beside the reviewer desk on one port.

This report, like `storefront.md`, starts with what it may **not** be used
for, because a demonstration is the easiest thing in the world to mistake for
evidence.

---

## 1. The limits, up front

**No number from the showcase is a measurement.** A visitor's ticket is one
ticket, of their own writing, with no hand label to compare against. It says
nothing about accuracy and nothing about latency under load. The figures that
may be quoted are in `ROADMAP.md`'s *Resume here*, and they all come from
`phase1.md`, `load.md` and `m13.md`.

**M14 stays 0.** M14 counts stores whose `money_mode` is `live` and tickets
whose `data_origin` is `real`. The showcase writes `synthetic` on every
ticket, as a constant in `storefront/web.py` with a test that reads the column
back, and it refuses to open a till against a `live` store at all. Both
counters are printed by `nivaranam check` and both are 0.

**It does not close weakness 11.5.** The blueprint asks for twenty tickets
written by somebody who did not write the rules. A visitor at a laptop is
closer to that than the generator is, and still not it: nothing is labelled,
so nothing can be scored.

**The payments are real; the goods are not.** The money is Razorpay's sandbox.
A payment really is opened, really is signed and really is verified against
the provider — the project's own `till` refuses anything else — but a lamp
described as a lamp was invented for this page, and the shop's whole catalogue
sells nothing.

---

## 2. What is actually real about it

The part worth showing is the part behind the payment. From
`POST /api/complaint` onwards nothing is a demonstration:

- the complaint goes through `store.tickets.intake`, the same front door a
  webhook uses, and gets the same six `ticket_stage` rows;
- the worker claims those stages with the same leases;
- `assess` calls the same model with the same prompt, and is told only to name
  a claim type and the order lines — never an amount;
- `decide` is the same pure function over the same eight rules, reading the
  store's own `policy_version` row;
- `refund` aims at `shop.payments.payment_ref`, which the showcase fills with
  Razorpay's own `pay_…` id, so a refund in a `test` store reaches the same
  sandbox payment the visitor made.

The flow page draws none of that from a diagram. Every row on it is read back
from `ticket_stage`, `assessment`, `decision`, `approval`, `refund` and
`reply` at the moment you look.

---

## 3. The two stores, and why

The showcase trades in its own tenant with `money_mode = 'test'`, and
`nivaranam/showcase.py` refuses to start if it is given the desk's.

The desk's store is where the evidence lives: the hundred tickets, every run
against them, the measurements. Visitor traffic written into it would sit
beside the frozen set, and from then on every figure out of that store would
need a paragraph explaining which rows to ignore. Two stores, and the
separation is refused into existence rather than remembered.

`test` rather than `simulated` is the other half of it. The traffic generator
(`storefront/simulate.py`) refuses any store whose money is not `simulated`,
and that refusal is untouched: it is about *invented* orders inventing
payments a gateway has an opinion about. The showcase's orders are the
opposite — the gateway is asked first, and the order is written only after the
payment is confirmed and its signature verified. Simulated money beside a
confirmed sandbox payment would be two records disagreeing about one order.

---

## 4. The seam, and the import table

`tests/test_imports.py` is the architecture, enforced by walking the AST, and
its load-bearing rule is that **nothing in the system may import
`storefront`** — so a pipeline can never be shown passing tickets it arranged
to pass.

That rule is intact. `web/` still cannot see `storefront`; `pipeline/` still
cannot see either. What changed is that `storefront` may now import `fastapi`,
`httpx` and `pydantic`, because it serves itself; and `nivaranam/showcase.py`
knows both halves, which is what a composition root is for. `cli.py` has
imported the traffic generator since it was written, for the same reason and
with the same limit.

Serving the shop from `web/` is the one thing the table forbids outright, and
it is not done.

---

## 5. Running it

```
docker compose up -d db
set -a && . ./.env && set +a
nivaranam migrate
nivaranam store --tenant <id>-shop --money-mode test --policy <policy>
cd frontend && npm install && npm run build && npm run build:showcase && cd ..
nivaranam showcase --shop-tenant <id>-shop
```

It prints four addresses: the hall, the shop, where-it-goes and the desk. The
shop needs `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` from a test key pair;
`showcase.py` refuses a live key before a process starts, and refuses to start
at all without the pair, rather than failing at the moment somebody clicks
pay. Nothing listens anywhere but 127.0.0.1 — `bootstrap` refuses any other
bind on the free profile, for want of TLS.

The pages are a separate build (`npm run build:showcase`) writing into
`nivaranam/storefront/static/`. Without it the shop still runs and its root
serves one page naming the command.

---

## 6. What it looked like, on the laptop it was built on

One order, one complaint, one drained worker, read off the flow page:

| stage | state | took | what it wrote |
|---|---|---|---|
| gather | done | 14 ms | policy `p0-dev` |
| assess | done | 5 ms | `not_delivered`, line `SHOP-DEMO0001-L1`, `gemini-3.1-flash-lite`, 953 in / 78 out, model 2,079 ms |
| decide | done | 5 ms | `refund`, `refund_proven`, ₹499.00 |
| approve | not needed | 5 ms | — |
| refund | done | 5 ms | `succeeded`, ₹499.00 |
| reply | done | 5 ms | `refund_sent`, delivered |

One ticket on one laptop. It is an illustration of the shape, not a timing:
`load.md` has the timings, measured properly.

The shop's own checkout was driven in Chrome against Razorpay's live sandbox:
`POST /v1/orders` returned a real order and their checkout sheet opened
showing ₹499 under the Test Mode ribbon. The payment itself was not completed
from the automated browser — Razorpay's sheet asks for a mobile number and
validates it, and no real person's number belongs in a test run. Everything on
this side of that seam is covered by `tests/test_shop.py` against a sandbox
that answers without a socket, and Phase 3 (`phase3.md`) already proved the
refund direction against the real sandbox.

---

## 7. Checks the pages themselves are held to

Run from the project root with the server up:

```
node .claude/skills/kyrexi-aesthetics/scripts/verify.mjs <url> --out design/verify/<page> --motion
```

All three pages pass with no blockers at 320, 375, 768, 1280 and 1440, and 0 %
of frames over 33 ms on a 4× slowed CPU. Two findings were fixed rather than
argued away: `--quiet` on a stage's labels measured 4.39:1 against the pane's
lightest gradient stop, and the disabled Pay button measured 2.48:1. Contrast
values were measured with the skill's `contrast.py`, not estimated.

One warning is open and is a real one: **web fonts are 187–201 KB against a
150 KB budget.** The faces are self-hosted and OFL, split latin / latin-ext so
the rupee sign does not fall back mid-number; the overage is Archivo's
variable font, which these pages use at four widths out of a 62–125 % axis.
Instancing it down would remove most of it and needs a subsetting tool this
project does not have.

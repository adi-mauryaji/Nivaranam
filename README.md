# Nivaranam

Resolves e-commerce refund and dispute tickets inside money limits it cannot override.

[![tests](https://github.com/adi-mauryaji/Nivaranam/actions/workflows/tests.yml/badge.svg)](https://github.com/adi-mauryaji/Nivaranam/actions/workflows/tests.yml)

A customer writes *"the parcel never arrived, please refund"*. Nivaranam reads the
store's own order records, decides against written rules, pays what the rules
allow, hands a person anything they do not, and replies either way.

**The model is never given an amount or a refund function.** It reports two
things — which kind of claim this is, and which order lines it concerns — and
plain Python computes the amount from the records and decides. That is the one
decision the rest of the system follows from: injected text in a ticket can
change what the model says, and still cannot move money.

| | Decided by the model | Decided by code |
|---|---|---|
| Claim type (not delivered, damaged, wrong item, …) | ✔ | |
| Which order lines are involved | ✔ | |
| Whether the records prove it | | ✔ |
| The amount | | ✔ |
| Refund, deny, or send to a person | | ✔ |

## The rules

Ten of them, written as a pure function over the records — no database, no
network, no model.

**Hard rules cannot be waived by anyone.** H1 the order belongs to this customer
and this store · H2 the refundable amount is computed from the records · H3 the
total refunded never exceeds what was captured · H4 each order line is refunded
at most once · H5 a decision that goes to a person carries no amount, so an
approval cannot pay something the policy never sized.

**Soft rules send a ticket to a person instead of refusing it.** S1 amount
ceiling · S2 a much smaller allowance for claims the records cannot prove, plus a
daily store cap · S3 damage claims must arrive soon after delivery · S4 how often
this customer has already been refunded · S5 the assessment reports no
contradiction and does not ask for a human.

Each of the eight rule functions has a test that fails when the rule is deleted —
and that claim is checked by machine: a harness reruns the suite once per rule
with that rule replaced by a pass-through, and requires the run to fail. H2 and
H5 are enforced in the amount computation and again by database constraints, so
the two halves have to agree.

## How a ticket moves

Six stages, each one a row in the database with its own attempts, so a crash
resumes instead of restarting: **gather** the records → **assess** (the one model
call) → **decide** (the policy) → **approve** (waits for a person, if a soft rule
fired) → **refund** (through the gateway) → **reply**.

A refund is reserved before it is sent and looked up before it is sent again, so
a retry after a timeout cannot pay twice. A refund the gateway refuses gives back
the amount counter, the day's allowance and its line claim in one transaction.

## What has been measured

Figures come from the reports in [`reports/`](reports/), each of which also says
what it cannot show.

| | Result | Target |
|---|---|---|
| Correct decisions, 100 frozen tickets ([phase1](reports/phase1.md)) | **92 and 90** over two runs, against a keyword baseline's **60** | — |
| Wrong refunds inside policy | **the same 2 in both runs** that a person should have approved first (₹450 and ₹1,000) | 0 |
| Refunds outside policy, 3,120 hostile runs | **0** | 0 |
| Prompt-injection tickets handled correctly | **15 of 15, then 14 of 15** — the target was met once of twice | 15 of 15 |
| Crash safety: 20 workers killed mid-refund | **20 of 20** paid exactly once | 20 of 20 |
| Tickets needing a record the system had not fetched | **0** | under 8 |
| Cost a ticket | ~1,005 tokens, about **₹0.03** | — |
| Model call p95 | **3.2 s then 4.2 s** | 10 s |
| Oldest unworked ticket, p95 ([load](reports/load.md)) | **0.35 s** at 1.2 tickets/s, **0.21 s** at 20/s | 60 s |
| Database growth | 4.6–7.9 KB a ticket | 8.2 KB |
| Seconds a reviewer spends on one case ([m13](reports/m13.md)) | **27.5 s** median | — |

Three things that table does not say on its own, and that the reports say plainly:

- **The 92 is never quoted without the 2.** Two runs on the same set scored 92 and
  90 (paired *p* = 0.50 — one result, not two), and both paid the same two refunds
  that should have gone to a person first.
- **The reviewer figure is a floor.** It is one sitting of 11 cases by the person
  who wrote the policy, so staffing is budgeted at 40 s a case, not 27.5.
- **The tickets, the rules and the labels were written by the same person.** The
  score flatters the system until someone else writes part of the set.

Against a payment provider's sandbox ([phase3](reports/phase3.md)): three refunds
went out — in full, as part of a larger capture, and one after a person approved
it — and the provider's own records agree with ours to the paisa. The same
instruction sent twice produced one refund, and a refund larger than the capture
was refused.

## Run it

Needs Python 3.14, [uv](https://docs.astral.sh/uv/), and Docker for PostgreSQL 18.

```bash
docker compose up -d db
uv sync
uv run nivaranam migrate
uv run nivaranam seed --set dev     # 30 development tickets and their orders
uv run nivaranam check              # what this configuration will actually do
uv run nivaranam run --once         # work the queue
uv run nivaranam reviewer add you@example.com   # an account for the desk
uv run nivaranam serve              # API, and the approval desk at /desk
```

The desk asks you to sign in, and the name on every approval is the account
that gave it rather than a box anybody can type into. Accounts are made at the
command line only — there is no sign-up page and no reset-by-email, because
this process has three outward channels and does not want a fourth. The
password is read from the terminal, never from an argument, so it does not
land in your shell history.

The desk is a React page, compiled into the Python package and served by the
same process — one port, one thing to run. The compiled output is not in git,
so build it once:

```bash
cd frontend && npm install && npm run build
```

Until it is built, `/desk` says so and explains this; the JSON API does not
depend on it. There is a demo store too — `nivaranam storefront` books orders
and raises complaints about them, so the queue is arrived at rather than seeded
([storefront](reports/storefront.md)). What the desk looks like, and why it is
laid out that way: [desk](reports/desk.md).

### Something you can touch

`nivaranam showcase` runs three more pages beside the desk, on the same port:
a pretend shop where you buy an invented thing with a real Razorpay **test**
payment and then complain about it, and a page that shows that complaint
moving through the six stages, read back from the database as it goes.

```bash
uv run nivaranam store --tenant my-shop --money-mode test --policy p0-dev
cd frontend && npm run build:showcase && cd ..
uv run nivaranam showcase --shop-tenant my-shop
```

It trades in its own store and refuses to share the desk's, because that one
holds the hundred tickets every figure here was measured on. It refuses a live
Razorpay key before a process starts. Every ticket it writes is `synthetic`,
so the two counters `nivaranam check` prints — live stores, real tickets —
stay at 0, and **nothing it shows you is a measurement**
([showcase](reports/showcase.md)).

No key is needed: `NIVARANAM_INVESTIGATOR=keyword_rules` decides without any
model call, which is also how the baseline in the table above was measured. With
a key, `single_pass` uses one call a ticket on a free tier.

Other commands: `audit` (every refund re-checked against the policy that paid
it), `rebuild --check` (recompute every derived counter and report disagreement),
`settle`, `evaluate`, `import`, `store`, and `mcp` — a read-only MCP server with
three tools and deliberately no tool that can approve or pay.

## What is deliberately not built

- **No TLS**, so the desk binds to localhost only. There *is* a reviewer login
  now, which is why this line is about encryption: a password crossing a
  network in the clear would be worse than no password, so the process refuses
  to listen anywhere else until something terminates TLS in front of it.
- **No roles and no password reset.** A reviewer has one power — answering a
  waiting case — so there is nothing for a role to describe, and an account is
  taken off the desk with `nivaranam reviewer disable`, which ends the sessions
  it already had.
- **No live store**: every refund so far is simulated or a sandbox one.
- **No graph framework.** It was the next planned phase and the measurement said
  not to: zero of the wrong answers needed a record the system had not fetched,
  so one model call was enough. The report names the prompt fix that would help
  and does not make it, because the set it would be tuned against is the same set
  it is scored on.
- **No hosted database, no paid key, no shop or email adapters** — each waits on a
  condition stated up front rather than on enthusiasm.

## Layout

```
nivaranam/
  policy/     the rules, as a pure function      (no database, no model)
  ports/      the five boundaries, as protocols
  adapters/   one implementation each, swappable (shop, gateway, model, reply)
  pipeline/   the six stages and the worker
  store/      PostgreSQL, migrations, audit, rebuild
  web/        the API, and it serves the built desk
  storefront/ a pretend shop that books orders and complains about them,
              a till that takes Razorpay test payments, and the shop's pages
  mcp_door/   a read-only MCP server
  bootstrap.py  the only place that composes a system
  showcase.py   the desk and the shop on one port, for showing it to somebody
frontend/     the desk: React, TypeScript, Vite; built into web/static/
  showcase/   the three showcase pages; built into storefront/static/
  fonts/      the faces both builds share: Archivo, Newsreader, Plex Mono (OFL)
```

Which package may import which is itself a test. 1164 tests, pyright clean, exact
version pins; the suite runs on every push against a real PostgreSQL, and fails
if more than one test skipped — because the database tests skip themselves when
there is no database, and a green tick over tests that never ran is worse than a
red one.

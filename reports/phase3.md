# Phase 3: refunds through Razorpay's sandbox

**29 December 2026.** Three refunds went out of this system, through the
`razorpay` adapter, to Razorpay's Test Mode, and Razorpay's own records agree
with ours to the paisa. The `sandbox-payments` profile is `built = true`.

Nothing here cost money. The keys are `rzp_test_`, Test Mode payments are
Razorpay's own simulation, and the adapter refuses a `rzp_live_` key under
`money_mode = test` and the other way round — the one mistake that would have
spent real money while its operator read the word "test".

---

## 1. What this run settles, and what it does not

**It settles that the adapter works against Razorpay rather than against our
fake of Razorpay.** That distinction is not rhetorical: the first real refund
failed on a URL every test in this repository had agreed was correct
(section 4).

**It does not settle that the system is ready for a real store.** M14 is still
0 live stores and 0 real tickets, the claims are ours rather than a
customer's, and a sandbox never refuses a refund for a reason a bank would.
What it removes is the last question that could only be answered by sending
something.

---

## 2. The setup

| Piece | What ran |
|---|---|
| Database | `nivaranam_sandbox`, migrated to 0005, **no seed** — the store was registered and imported |
| Store | `t-sandbox`, `money_mode = test`, policy `p0-sandbox` (the defaults in `PolicyLimits`) |
| Records | 5 orders, 5 lines, 5 payments, imported from CSV with `nivaranam import` |
| API | `nivaranam serve --port 8098`, its own process |
| Worker | `nivaranam run --once`, the real composition, 4 threads |
| Investigator | `keyword_rules` — the sandbox is about the gateway, not the model, and every order has one line so the claim is unambiguous |
| Gateway | **`razorpay`**, `money_mode = test`, `rzp_test_` key |
| Payments | 5 Payment Links, paid by hand in a browser with Razorpay's domestic test card |

**The payments had to be made by a person, and that is not a gap in the
harness.** `POST /v1/payments/create/json` answers `The requested URL was not
found on the server` on this account, which is how Razorpay says
server-to-server payment creation is not enabled. A refund needs a payment,
and nothing in this repository can create one, so `reports/phase3.py links`
creates five Payment Links and a browser does the rest.

One trap worth writing down: **`4111 1111 1111 1111` is not a domestic test
card.** Razorpay's checkout reads it as international, and international
payments are off by default on an Indian account, so the payment is refused
before it starts. The card their current documentation gives for Indian test
payments is `4100 2800 0000 1007`.

---

## 3. The five cases

| Case | Captured | What it proves | Result |
|---|---|---|---|
| NIV-SB-01 | ₹300 | a full refund, automatic, end to end | refunded ₹300, `processed` |
| NIV-SB-02 | ₹500 | a partial refund: the goods go back, the shipping does not | refunded ₹300 of ₹500 |
| NIV-SB-03 | ₹250 | the same refund asked for twice pays once | **one** refund of ₹250 |
| NIV-SB-04 | ₹150 | more than was captured is refused | **0** refunds |
| NIV-SB-05 | ₹2,500 | past the auto ceiling: a person approves, then it pays | refunded ₹2,500 after approval |

Razorpay's own account of it, read back through its API and recorded in
`reports/phase3-verified.json`:

```
case        captured  refunded  refunds
NIV-SB-01      30000     30000  rfnd...lHpQ:30000:processed
NIV-SB-02      50000     30000  rfnd...ZiJx:30000:processed
NIV-SB-03      25000     25000  rfnd...EVzc:25000:processed
NIV-SB-04      15000         0  -
NIV-SB-05     250000    250000  rfnd...eRv7:250000:processed
```

Ids are masked in everything committed here. They are Test Mode ids and no use
to a reader — nobody can query another account — so the repository keeps only
enough to tell the five apart.

**NIV-SB-05 went through a person.** `decide` put it at `human` with S1's
wording (`250000 paise is above the automatic ceiling of 200000`), the ticket
sat `awaiting_approval` with its `approve` stage **parked** rather than
retrying, and the refund went out only after `POST /approvals/3`. That path
existed since Phase 0 step 8 and had only ever been proved against the
simulator.

**NIV-SB-03 is ADR-058's claim, now against the real API.** The adapter looks
a refund up by its `receipt` before sending one, because Razorpay would not
promise its idempotency header works in Test Mode. Sent the same instruction
twice: the second came back `settled` with the same `rfnd_...` id and the
detail *"already filed under this key, found by receipt rather than by
header"*, and Razorpay lists exactly one refund on that payment.

**NIV-SB-04 is weakness 11.8's last defence.** Asked for ₹250 against a ₹150
capture; Razorpay answered `BAD_REQUEST_ERROR The refund amount provided is
greater than amount captured`, the adapter reported `rejected` rather than
inventing a success, and no refund exists on that payment.

After the run: `nivaranam audit` → **3 refund(s) audited, 0 outside policy**.
`nivaranam rebuild --check` → **every derived counter agrees with its source
rows**.

---

## 4. The defect this was held back for

`profiles.toml` had kept this profile unbuilt with a sentence that turned out
to be exactly right: *an adapter that passes its tests against a mock server
has been proved against a mock server.*

**The adapter filed refunds at `POST /payments/{id}/refunds`.** Razorpay files
them at the singular `POST /payments/{id}/refund` and only *lists* them at the
plural `GET /payments/{id}/refunds`. The live API answers the plural POST with
Kong's `404 no Route matched with those values`, which is what the first two
sandbox refunds got.

Three copies of one mistake had been agreeing with each other:

- the adapter, which posted to the plural path;
- `tests/razorpay_fake.py`, which accepted **either verb on either path**;
- a test named *the payment is named in the path*, which asserted the plural.

Razorpay's own documentation gives the plural for both in some pages; the
settling evidence was the official Python SDK, which builds
`{base}/{payment_id}/refund` for `payment.refund()` and
`{base}/{payment_id}/refunds` for `fetch_multiple_refund()`.

All three are fixed, and the fake now routes the way Razorpay routes —
singular POST, plural GET, `404 no Route matched with those values` for
anything else. **A fake more forgiving than the thing it stands in for proves
nothing about the thing it stands in for.**

---

## 5. The second defect, which was worse

The two failed refunds left the store in a state no test had ever produced,
and the replacement tickets were **denied by H4**: *line item(s) already
refunded on NIV-SB-01: L1*.

Nothing had been refunded. `refund_line` carries the strong half of "a line is
refunded once, ever" — a unique constraint on `(tenant_id, order_ref,
line_id)` with no state in it — and `release` gave back the money counters
(ADR-063) without removing those rows. So a customer who is owed money became
unpayable for that line, permanently, because a provider answered 404 once.

`store/case.py` already said the rule out loud, two lines below the query that
broke it: *"A refund the gateway definitely refused never happened and must
not hold a later claim against the customer."*

Fixed in two places, because a fix nobody can apply to an existing store is
half a fix:

- **`refunds.release` deletes the refund's `refund_line` rows**, inside the
  same transaction as the state change, under the same lock order.
- **`rebuild` finds and frees rows left by the older version**, so
  `rebuild --check` reports them and `rebuild` repairs them. That is how this
  store was repaired — `repaired 2 counter(s)` — rather than by editing rows
  by hand, which would have made the evidence worthless.

Two tests, and removing either fix fails its own one.

---

## 6. What had to be built to register a store at all

A sandbox store cannot be seeded: `seed.py` refuses any tenant whose money is
not `simulated`, which is the right refusal for invented data. And
`nivaranam import` writes into `shop` and nothing else. So before this phase
there was **no way to create a store** — a seller's orders landed in a
database that had never heard of them, and the first ticket failed on the
tenant foreign key.

`nivaranam store` now writes the tenant and the policy version it runs under.
It refuses `money_mode = live` outright (a live store needs hosted PostgreSQL,
reviewer login and row-level security — blueprint phases 6 and 7), refuses to
change an existing store's money mode, and is safe to run twice.

---

## 7. Files

| File | What it is |
|---|---|
| `reports/phase3.py` | The harness: `links`, `status`, `collect`, `probe`, `verify` |
| `reports/phase3-probe.json` | The two cases a ticket cannot show, as they came back |
| `reports/phase3-verified.json` | Razorpay's own account of all five payments |
| `nivaranam_sandbox` | The database, left in place so the figures can be re-read |
| `var/sandbox/` | The CSVs, the link ids and the unmasked payment ids — git ignores it |

To repeat it: `set -a && . ./.env && set +a`, point `NIVARANAM_DATABASE_URL`
at a fresh database, then `nivaranam migrate`, `nivaranam store --tenant
t-sandbox --money-mode test --policy p0-sandbox`, `python reports/phase3.py
links`, pay them, `collect`, `nivaranam import var/sandbox/*.csv`, post
tickets, `nivaranam run --once`, then `probe` and `verify`.

---

## 8. What Phase 3 still does not have

- **M14 is 0 and 0.** No live store, no `real` ticket. `nivaranam check`
  prints both counts and they are the honest answer.
- **No live key has ever been used**, and the four startup refusals (ADR-059)
  are what keep that from happening by accident rather than by habit.
- **A sandbox is not a bank.** It never declines for insufficient merchant
  balance, never settles late, and never reverses a refund days later. The
  `accepted` state and `nivaranam settle` (ADR-061) exist for that and remain
  unproved against a real provider.

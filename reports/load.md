# Load: M9, M11 and M12, taken on this laptop

28 December 2026 · `feat/phase-0-policy` · Fedora 44, Ryzen 5 5500U, 14 GB RAM,
PostgreSQL 18.7 in a container on port 5433.

Phase 1 took M1 and M3 to M8 and said so: M9, M11 and M12 "need either a
running system over time or a real store, and none has one" (`phase1.md`
section 7). Two of the three needed neither. This run supplies the arrival a
queue measurement requires, samples it once a second, and reads the memory of
the three processes M12 names. **M13 and M14 remain untaken: they need a
reviewer and a store, not a harness.**

---

## 1. What this run can and cannot say

**It can say what the pipeline costs.** Arrival, queue depth, the age of the
oldest ticket the worker still owes work on, resident memory, and bytes on
disk are all properties of the machine and the code.

**It does not call the provider, and the reason is the free tier.** A load
pass that called it 1,199 times would spend more than twice a whole day's
quota. Sections 3, 5 and 6 therefore use `keyword_rules`, which makes no call,
so those figures are the pipeline's own. **Section 4 puts the model's latency
back in without its quota**, by replaying the 100 per-ticket latencies the
live Phase 1 run recorded — so the queue under a model is measured, while what
a model *costs* stays M7's number.

**It ran against its own database.** `nivaranam_eval` has to stay clean for
`evaluate`, and the development store is what a person demonstrates from, so
this used `nivaranam_load`, created for it and left in place so the numbers
can be checked.

---

## 2. The setup

| Piece | What ran |
|---|---|
| Database | `nivaranam_load`, migrated to 0005, seeded with `--set dev` (28 orders, tenant `t-dev`) |
| API | `nivaranam serve --port 8099`, its own process |
| Worker | `nivaranam run`, its own process, **4 threads** (the profile's default) |
| Investigator | `keyword_rules` — no provider, no quota, no network |
| Gateway | `ledger_simulator` (`money_mode = simulated`) |
| Arrival | `reports/load.py`, posting to `POST /tickets` over HTTP, paced against the start of the run so a slow response cannot quietly lower the rate |
| Sampling | one SQL query a second, plus `/proc/<pid>/status` for both processes |
| Rate limit | none — the per-customer cap (ADR-069) was built after these passes. A re-run needs `NIVARANAM_TICKETS_PER_CUSTOMER_PER_HOUR=0`, or the harness's 28 customers at 20 a second measure the limiter instead of the queue |

The 34 tickets the dev seed brings were drained before the measured window
opened, so the queue started empty.

---

## 3. M9: the age of the oldest ticket the worker still owes

**Definition, stated because it decides the number.** A ticket counts as owed
while `status` is `pending` or `running`. A ticket at `awaiting_approval` is
waiting for a *person*, and counting that as queue age would make M9 a
measurement of reviewer latency, which is M13's job. `failed` tickets have
stopped and wait for a person too.

| Pass | Arrival | Duration | Accepted | p50 | p95 | max | Target |
|---|---|---|---|---|---|---|---|
| 1 | 1.2 a second — the blueprint's own stated peak | 180 s | 215, none refused | **0.00 s** | **0.35 s** | **0.51 s** | 60 s |
| 2 | 20 a second — about 17× that peak | 60 s | 1,199, none refused | **0.13 s** | **0.21 s** | **0.24 s** | 60 s |

**M9 passes, and not narrowly: the worst reading in either pass is 0.51 s
against a 60 s target.** The deepest the queue ever got was 1 ticket in pass 1
and 5 in pass 2. After the feed stopped, both passes drained to zero within a
second.

That is the honest shape of it: with no model in the loop, 4 threads on this
laptop are not the constraint at any arrival rate this system will see. 20
tickets a second is 1.7 million a day, against the blueprint's later scale of
10,000.

**Nothing failed while doing it.** Over both passes the worker claimed 9,447
stages: 5,644 done, 2,552 skipped, 0 failed, 0 crashed.

---

## 4. The model is the ceiling, and now it is measured

With `single_pass` in the loop, throughput is bounded by `assess`: it is the
only stage that waits on somebody else's service. The first version of this
section derived the bound from M8 and said so. It has since been measured,
because the measurement costs nothing: `reports/load.py --run-worker
--assess-latency-from reports/phase1-single-pass.json` wraps `keyword_rules`
in an investigator that answers the same way and **sleeps a latency drawn from
the 100 the live run actually recorded** — 716 ms to 21,143 ms, median
1,303 ms, mean 2,069 ms. The tail is the point: an invented distribution would
have smoothed away the 21-second call, and a thread is held for every
millisecond of it.

| Arrival | p50 oldest owed | p95 | max | Verdict against 60 s |
|---|---|---|---|---|
| **1.2 a second** — the blueprint's stated peak | **5.69 s** | **15.94 s** | 18.95 s | **passes**, and drained to zero 30 s after the feed stopped |
| **2.2 a second** | 25.18 s | 49.93 s | 57.13 s | on the edge — the queue grew from 11 to 100 tickets in a straight line, so the breach is a question of how long the arrival lasts, not whether |
| **3.0 a second** | 35.96 s | 69.48 s | 74.18 s | **breached**: crossed 60 s at t = 136 s and kept climbing to 111 s while draining |

**The number that sets the ceiling is the mean, not p95: 4 threads ÷ 2.069 s =
1.93 tickets a second.** The derived table had put it between 0.95 and 3.1 by
dividing threads by p50 and by p95; the measurement lands inside that range
and says which end is real. p95 was the pessimistic read, because only one
call in twenty is that slow, and the mean is what a queue integrates.

**So the blueprint's 1.2 a second peak fits four threads at about 62%
utilisation, and `worker_threads` needs no change** (ADR-067). What a reader
should take from the three rows is the shape: below capacity the age is small
and bounded, at capacity it grows in a straight line, and above it M9 fails on
the clock rather than at a threshold.

**One honest limit of this measurement.** With `--run-worker` the worker runs
inside the harness process, which is the only way its investigator can be
wrapped, so the memory readings in those three runs mix the harness into the
worker and are not quoted. Section 6's figures come from the separate-process
passes.

A second limit arrives before any of this in practice and is already known:
M7 measured about 1,005 tokens a ticket, and the free tier's roughly 500
requests a day caps a model-backed system at about three 100-ticket runs a day
— long before a queue builds.

---

## 5. M11: database size, and what a ticket costs in it

| Point | Database size | Tickets |
|---|---|---|
| Migrated, nothing in it | 9,492,159 B (9.05 MiB) | 0 |
| After pass 1 | 11,458,239 B | 249 |
| After pass 2 | 16,955,071 B | 1,448 |

- **Against the baseline, pass 1: 7,896 B a ticket.** That set includes the
  dev seed's 34 tickets, most of which end in a refund, a reply and an
  approval.
- **Marginal cost of pass 2's 1,199 tickets: 4,585 B a ticket**, or **43.7 MB
  per 10,000 tickets**.
- **The blueprint's figure is 8.2 KB a ticket and 82 MB per 10,000** (MEASURED
  on synthetic rows). This run does not contradict it; it brackets it from
  below, and the difference is the mix.

**The mix, because it is what the number means.** Of 1,448 decisions: 1,267
`deny`, 165 `human`, 16 `refund`. A denied ticket writes a decision, a case
file and a reply, and no refund or refund lines — so a store whose complaints
are mostly provable would sit at the top of that range or above it. The other
half of the gap is text: `keyword_rules` writes a 45-character summary where
a model writes sentences, and the assessment row carries it.

Largest tables after both passes: `ticket_stage` 491 KB, `case_file` 336 KB,
`decision` 246 KB, `ticket` 221 KB, `reply` 188 KB, `assessment` 188 KB.
Six stage rows a ticket is the single biggest per-ticket cost, which is the
design working as written rather than a surprise.

**The blueprint's 20 GB trigger therefore has margin**, not less: at this mix
10,000 tickets a day reaches 20 GB in about 15 months rather than 8.

---

## 6. M12: memory, and one trap in measuring it

| Item | Blueprint | Idle, measured | Under load, measured |
|---|---|---|---|
| API process | 68 MB (MEASURED) / 100 MB under load (ESTIMATE) | **76.4 MB** | **76.5 MB** |
| Worker, 4 threads | 52 MB (MEASURED) / 120 MB (ESTIMATE) | **69.5 MB** | **70.4 MB** |
| PostgreSQL | 39 MB (MEASURED) / 300 MB (ESTIMATE) | **31.4 MB anonymous**, no clients connected | **58.9 MB anonymous** |
| Total | about 160 MB idle, about 520 MB under load | **about 177 MB** | **about 206 MB** |

**The trap: `docker stats` says PostgreSQL is using 637 MB.** It is not.
`MemUsage` counts the page cache the kernel holds for the container and
reclaims on demand; the cgroup's own `memory.stat` splits it into `anon`
61.7 MB — the processes — and `file` 567.6 MB — the cache. Quoting the first
number would have overstated PostgreSQL tenfold and made this system look
like it does not fit a 14 GB laptop. `reports/load.py` now records the split
rather than the headline.

**Both estimates for "under load" were pessimistic, and in an informative
way.** Neither Python process grows under arrival, because neither holds a
ticket in memory for long: the queue is in PostgreSQL, which is ADR-3's whole
point. PostgreSQL is the only part that grows, from 31.4 MB with no clients to
58.9 MB serving four worker threads and the API's pool — a backend a
connection, which is the cost ADR-3 buys the queue with. The two Python
processes read about 8–17 MB above the blueprint's idle measurements, which is
a composed system with its pool open rather than a bare import.

---

## 7. What else this run settled

**H4 and S2 now have evidence, which the frozen hundred could not give them.**
The ROADMAP has carried "H4 and S2's daily cap never fire in the hundred —
fixture gaps, not rule gaps" since Phase 1. In 1,448 tickets against 28 orders
the rules that fired were:

| Rule | Times |
|---|---|
| `proof` (records do not support the claim) | 870 |
| H3 within capture | 400 |
| **H4 line not already refunded** | **349** |
| S1 amount within ceiling | 52 |
| H2 | 52 |
| S4 customer refund frequency | 52 |
| **S2 unprovable within allowance** | **3** |
| S5 assessment is clean | 2 |
| S3 damage claim in time | 2 |
| H1 order belongs to customer | 1 |

H4 fires constantly once the same orders are claimed twice, which is exactly
what a load run does and what a real store's duplicate complaints do.

**S2's daily cap still never fires, and now there is a reason rather than a
gap.** All three S2 findings are the per-claim unprovable ceiling
("79900 paise is above the 50000 allowed for a claim the records cannot
prove"). The ceiling stops each unprovable claim before it can reach the
day's budget, and a provable refund never touches that budget — so with these
limits the daily cap is reached only by many unprovable claims that each stay
under ₹500. That is a fixture that has to be built on purpose, and it is
now built: `tests/test_daily_cap.py` pays ten unprovable refunds of 50,000
paise from ten customers in one day, reaches the cap exactly, and has the
eleventh claim meet a person with S2's own wording on the decision. **What the
rule had before was a unit test holding a hand-made `StoreDay`; what it has
now is the loop** — the refund stage raises `daily_budget
.unprovable_refunded_paise`, `decide` reads it back out of the database, and
`rebuild --check` agrees with the refund rows afterwards. Disabling the rule
fails two of those three tests. **The frozen hundred still never reaches the
cap**, and that stays true until somebody writes tickets for it.

---

## 8. Files

| File | What it is |
|---|---|
| `reports/load.py` | The harness: feeder, sampler, sizes, memory |
| `reports/load-run.json` | Pass 1 — 1.2 a second, 180 s, every sample |
| `reports/load-run-stress.json` | Pass 2 — 20 a second, 60 s, every sample |
| `reports/load-run-model-1.2.json` | Model latency replayed, 1.2 a second — the peak, passing |
| `reports/load-run-model-2.2.json` | Model latency replayed, 2.2 a second — the edge |
| `reports/load-run-model-3.0.json` | Model latency replayed, 3.0 a second — M9 breached |
| `nivaranam_load` | The database both passes ran against, left in place |

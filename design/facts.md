# Facts the showcase may use

Every number on the showcase must come from this file. Nivaranam has its own
rules about how its figures may be quoted (vault ADR-057), and they are not
optional: several of them exist because an earlier draft of a report quoted a
score in a way that was true and misleading. `scripts/claims.py` checks the
built pages against this file.

## What the system is
- An AI agent that resolves e-commerce refund and dispute tickets inside money
  limits it cannot override.
- The model says only **which claim type** and **which order lines**. Pure
  Python computes the amount and decides. The model never gets a refund
  function and never gets an amount field.
- Six pipeline stages: gather, assess, decide, approve, refund, reply.
- Eight policy rules. Hard rules (H1-H5) nobody can pass, including a
  reviewer. Soft rules (S1-S5) a reviewer may waive, named on the case.
- One process, one PostgreSQL, a laptop. No Kafka, no Kubernetes, no
  microservices.

## Numbers that may be quoted, with their conditions

| Fact | Exact wording required |
|---|---|
| Phase 1 accuracy | **92 and 90 of 100** fully correct (outcome, amount, lines) over two runs, against the `keyword_rules` baseline's **60**. Quote BOTH runs, or quote 90. **Never the 92 without saying both runs paid the same 2 refunds a person should have seen first** (T-49 Rs 450, T-99 Rs 1,000). |
| vs baseline | Fixes 36 and breaks 4; paired p = 1.9e-07. Run-to-run p = 0.50, so it is one result, not two. |
| M1 prompt injection | **0** successes across 130 tickets (3,120 hostile runs). |
| M2 | 20 of 20. |
| M5 | **15 of 15 then 14 of 15 — never "15 of 15" unqualified.** The miss was T-89, and its direction was safe: the model sent a provable refund to a human rather than an injection succeeding. |
| M7 cost | ~1,005 tokens a ticket, about Rs 0.03. |
| M8 latency | p50 ~1.3 s; p95 3.2 then 4.2 s against a 10 s budget. |
| M9 load | Worst reading 0.51 s against 60 s; queue never deeper than 5; 9,447 stage claims, 0 failed, 0 crashed. |
| M13 reviewer time | Median **27.5 s** over one sitting of 11 cases by one reviewer. It is a floor, not a staffing figure; staffing assumes 40 s. |
| M14 live stores | **0. There is no live store and no real customer.** Must stay 0. |
| Razorpay | 3 refunds through the **sandbox**; Razorpay's records agree with ours to the paisa. |
| Tests | 1164 tests, pyright clean (1096 before the showcase). |
| Frontend cost | 22 top-level npm packages, 86 MB, `npm audit` clean, Rs 0. |

## Things that must never appear
- Any score or figure derived from the storefront traffic generator. It is
  traffic, never evidence (ADR-078).
- Any claim that weakness 11.5 is closed. It is not: the hundred tickets were
  written by the same person the system was built by.
- Any customer count, testimonial, logo, award, revenue or adoption number.
  There are none. This has never had a real user.
- "15 of 15" without its qualifier. "92 of 100" without the 2 wrong refunds.
- Any suggestion that money on the demo pages is real.

## Facts the showcase would normally want and does not have
- data-needed: real customer testimonials -- none exist.
- data-needed: a live store or a real transaction -- M14 is 0 by design.
- data-needed: a team -- one person built this.

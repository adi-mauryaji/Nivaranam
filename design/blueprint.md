# Blueprint · Nivaranam showcase

2027-01-01 · kyrexi-aesthetics 0.2.1 (`0097a71`) · level **Studio** · panel **lite**

Three surfaces: a pretend storefront a visitor can actually pay through, a page
that shows a ticket moving through the six stages, and the reviewer desk
restyled to match. Local only (127.0.0.1); deployment is a later decision.

## 0. Profile summary

Full profile: [`design/profile.md`](profile.md). Facts: [`design/facts.md`](facts.md).

Primary: a sceptical hiring engineer or recruiter, on a laptop, with the
portfolio in one of fifteen tabs. Primary action: understand, in about thirty
seconds, that this runs. Secondary: someone the human demos to in person.
Locale IN, English, LTR. Budget Rs 0. Accessibility: WCAG 2.2 AA, no exceptions.

## 1. Art direction

### Feeling brief
- **Offering:** proof that a refund agent can be trusted with money, because the
  limits are in code the model never touches and every refusal names its rule.
- **Moment:** a sceptical engineer, mid-afternoon, thirty seconds of patience,
  asking "did this person build a working system or another wrapper?"
- **Feeling within three seconds:** *this is real and it is running.* Killed by:
  a hero of adjectives, a stock dashboard, any number without its condition,
  anything that looks like a funded startup's landing page.

### Directions explored
Sketched as first screens in `design/directions/`, scored from screenshots.

| | Concept | Mechanic | Weighted |
|---|---|---|---|
| A | the page is the decision note the agent writes | the note types itself, then is stamped | 8.0 |
| **B** | **the page is the glass between a claim and the money** | **six panes; five etched hard rules, one with a brass handle** | **8.9** |
| C | the page refuses you before it sells you | the amount is a 17 vw input; the screen is the verdict | 7.7 |

**Chosen: B**, by the human. Its mechanic is the system's own architecture, it
makes the pipeline page fall out naturally (panes become stages), and
glassmorphism — which the human asked for — arrives as the concept rather than
as a surface style. One change the human made: **the claim is typed, not
dragged.** Typing an amount reads as using the system; dragging reads as a toy.

That change bought a third state the slider never had. The order captured
Rs 4,980, so: under Rs 2,000 every pane is clear; over the ceiling the brass
pane turns and the desk can open it; over Rs 4,980 **H3** turns — and that pane
has no handle, because nobody can open it, reviewer included.

A's `model` / `python` attribution badges are kept and move into the case sheet.

### Concept
**The page is the glass between a claim and the money, for someone deciding
whether this system can be trusted with a payment.** It fits because the
product's whole argument is that some limits are reachable by a person and some
are not, and glass is the one material that is transparent and impassable at the
same time.

### Reference board
- *nothingonpurpose.com* (TST-002): a concept drawn from materials sets type,
  ornament and texture across the whole page, with no framework. This page takes
  the same route — the hall, the panes and the rim-light are CSS, not assets.
- *Awwwards Sites of the Year, type-and-flood group* (TST-005): complexity from
  scale, not from component count. Each screen here holds one statement, one
  object and space.
- *The same list's story-scroll group* (TST-006): scroll as a timeline, one idea
  per screen. The pipeline page is exactly this — six stages, one per screen.
- Nivaranam's own reviewer desk: austerity as an argument. The desk keeps its
  density; the showcase is the part that gets the hall.

### Visual language
- **Display:** Archivo, weight 700 at width 79 %, tight tracking. Condensed
  enough to have a voice; it is a grotesk because the subject is machinery, not
  a brand.
- **Second voice:** the same family at weight 250, width 100 %, in brass — used
  once per screen, for the half-sentence that is the human part.
- **Text / data:** IBM Plex Mono for rule codes, amounts, labels and anything a
  person would grep for. This is the desk's existing rule, carried over.
- **Palette:** dominant night-hall indigo `#0a1017` → steel `#16222e`; support
  light `#e9eff3` and quiet `#8ba0ae`; accent cyan rim-light `#67cbdb`; **brass
  `#c9a24a` reserved for exactly one thing — a control a person holds.** Paid
  `#5fc39f`, stop `#e88b78`.
- **Ornament and texture:** a lit hall grid behind every pane, masked to fade at
  the edges, so the glass has something to refract. Used at full width once per
  page and nowhere small.
- **Motion signature:** *panes rise out of the floor and light their leading
  edge, and the one that refuses turns.* Nothing else in the page moves on its
  own.

### Imagery plan
No photographs exist and none are needed: the subject is software, and rule 3.8
forbids drawing a focal object. Every slot is a type composition, a diagram or
CSS material.

| Section | Visual | Slot |
|---|---|---|
| Showcase hero | the hall: six glass panes, the claim, the money in its alcove | CSS/SVG, no asset |
| Shop · catalogue | product tiles as type compositions on material fields — never drawings of the goods | `S1`–`S6`, stand-ins, final |
| Shop · payment | the real Razorpay Checkout sheet | supplied by Razorpay |
| Shop · complaint | the case note, written as it is typed | CSS/type |
| Flow page | six stages as panes; the ticket as a lit token travelling between them | SVG diagram |
| Flow page · each stage | what went in, what came out, how long it took | live data |
| Desk | unchanged composition, restyled surfaces | — |

`data-needed`: none on the visual surface. The facts the page would want and does
not have (testimonials, a live store, a team) stay off it, per `facts.md`.

### Conventional vs distinctive
Conventional, so it is easy to use: the shop is a shop (pick, pay, complain);
the desk keeps its table, its section order and its keyboard path; every form is
a plain form. Distinctive: the hall, the brass handle, the typed claim, and the
token that travels the pipeline.

### Motion system
| Element | Behaviour | Reduced motion |
|---|---|---|
| Display headings | rise 22 px, 750 ms, `cubic-bezier(.16,.84,.3,1)` | final state, no move |
| Panes | rise in sequence, 80 ms apart | all present, no move |
| Pane state change | background and border cross-fade, 450 ms | instant, under 200 ms |
| The claim token | pulses at rest; travels between stages on the flow page | static, positioned at its stage |
| Buttons and links | 160 ms feedback, CSS transitions so they reverse | unchanged |
| Flow page scroll | one pinned sequence, six steps, scrubbed | a plain vertical list of the six stages |
| Page changes | View Transitions where supported | none |

### Scores
Round 0 (first screens, `design/directions/README.md`): B — Design 9,
Usability 9, Creativity 9, Content 8 → **8.9**. No blockers from `verify.mjs`.
Later rounds recorded here as they are scored.

## 2. Stack

**Path: existing.** The desk is already Vite 8 + React 19 + TypeScript 7, 22
packages, 86 MB, `npm audit` clean, Rs 0. The showcase pages join that build as
two more routes rather than becoming a second toolchain. No new runtime
dependency: the hall, the panes and the motion are CSS; the flow page uses
`IntersectionObserver` and CSS transitions, not GSAP.

Fonts are self-hosted from `design/fonts/` (Archivo, IBM Plex Mono — both OFL,
Rs 0) and subset to the glyphs the pages use. Anton and Newsreader were for
directions C and A and are dropped.

Nothing paid. Razorpay runs in **test mode**, which costs nothing.

### Where each surface is served

This is the part the import table decides, not taste. `tests/test_imports.py`
says `storefront` may import only `store`, and **nothing may import
`storefront`** — a pipeline that can reach its own traffic generator makes every
report meaningless (ADR-078). So:

| Surface | Served by | May import |
|---|---|---|
| Reviewer desk | `web/api.py`, unchanged | `pipeline`, `store`, `ports` |
| Shop + flow | `storefront/web.py`, new | `store` only, plus fastapi, pydantic, httpx |
| Both on one port | `nivaranam/showcase.py`, a composition root | everything |

A composition root that imports `storefront` is already how this works —
`cli.py` calls `run_storefront` today. Mounting two apps there keeps the one-way
rule exactly where it is while giving the demo a single URL.

### Real money, and why M14 does not move

The human chose real Razorpay test-mode Checkout over a simulator. `storefront`
refuses to generate orders for any store whose money is not `simulated`, because
generated orders against test money would be *"inventing payments that a gateway
has an opinion about"*. A visitor paying through Checkout is the opposite case:
the gateway has the payment, and our record agrees with it. So:

- a second tenant with `money_mode = 'test'`, separate from the simulated one;
- `simulate.run()` keeps its refusal untouched — generated traffic stays
  simulated-only;
- the order is written **after** Razorpay confirms the payment and the signature
  verifies, never before, and `shop.payments.payment_ref` holds Razorpay's own
  `pay_…` id, so a refund reaches the same payment it came from;
- **M14 counts `tenant` rows with `money_mode = 'live'` — it stays 0**;
- the shop's tickets are written `data_origin = 'synthetic'`, so `real tickets`
  stays 0 as well. A demo visitor is not a customer.

No score may be quoted from any of this (ADR-078). It is a demonstration.

## 3. Tokens

### Colour
| Role | Hex | OKLCH | Pair | Contrast | Reason |
|---|---|---|---|---|---|
| hall | `#0a1017` | `oklch(.178 .017 249)` | — | — | the unlit end of the hall |
| deep | `#0e1823` | `oklch(.222 .024 247)` | — | — | mid ground |
| steel | `#16222e` | `oklch(.276 .026 245)` | — | — | pane body over the hall |
| light | `#e9eff3` | `oklch(.943 .008 229)` | on hall | 15.6:1 | body and display text |
| quiet | `#8ba0ae` | `oklch(.687 .031 233)` | on hall | 6.8:1 | labels, captions |
| etch | `#9fb2bb` | `oklch(.750 .024 229)` | on lightest pane stop | 5.45:1 | etched pane labels |
| rim | `#67cbdb` | `oklch(.790 .091 208)` | on hall | 9.9:1 | light on a glass edge |
| brass | `#c9a24a` | `oklch(.723 .118 85)` | on hall | 7.5:1 | **only** a control a person holds |
| paid | `#5fc39f` | `oklch(.756 .113 164)` | on hall | 8.6:1 | money moved |
| stop | `#e88b78` | `oklch(.745 .109 36)` | on hall | 8.2:1 | money refused |

Checked with `scripts/contrast.py`. The desk's own light tokens stay as they are
for the paper surfaces; the hall tokens are the dark side of the same set.

### Type
Archivo (variable, wght 100–900, wdth 62–125) and IBM Plex Mono (wght 400–500),
latin + latin-ext subsets. **latin-ext is required**: `U+20B9`, the rupee sign,
lives there. OFL 1.1, listed in `design/fonts/LICENSES.md`.

Scale: display `clamp(2.6rem, 5.9vw, 5.9rem)` / line-height .93 / tracking
−.025em; lede 1.08rem / 1.55; body 1rem / 1.55; mono label .66rem / tracking
.14em; amount `clamp(2.2rem, 3.5vw, 3.3rem)`, tabular. Measure ≤ 44ch.
`font-display: swap`, both faces preloaded.

### Spacing, shape, elevation
Base .25rem. Steps 1 / 2 / 3 / 4 / 6 / 8 / 12 / 16 / 24. Radius 2 px on panes
and nothing else — glass is cut, not moulded. Borders 1 px at 14 % light, top
edge at 30 %. No drop shadows in the hall; depth comes from the rim-light and
the grid behind the glass.

## 4. Layout and hierarchy

**Showcase hero** — masthead, display line, lede, the hall, the typed claim and
its verdict, a footer of true one-liners. At 375 px the hall becomes a 2 × 3
grid and the claim moves **above** it, because on a phone you act first.

**Shop** — catalogue (what you bought), the price you paid, Checkout, then the
complaint box. Above the fold at 375 px: one product and the price field. At
1280 px: the catalogue and the running total side by side.

**Flow** — six stages, one per screen, pinned and scrubbed; each shows what went
in, what came out, and how long it took. Above the fold: stage 1 and the ticket.

**Desk** — section order unchanged (ADR-048); only surfaces, type and colour
change.

## 5. Motion and scroll

Covered by the motion system above. The rules that bind: only `transform`,
`opacity` and `filter` animate; one focal motion per screen; the intro is under
3 s; every loop pauses off screen; under `prefers-reduced-motion: reduce` the
flow page becomes a plain list showing every stage's end state, and nothing
scrubs or pins. A **Motion: on/off** control sits in the footer, remembered in
`localStorage`, because Chrome on Linux reports "reduce" whenever GNOME
animations are off — which is the default on a laptop like this one.

## 6. Content

Tone: exact, unhurried, a little severe. Sentence case. No exclamation, no
"seamless", no "powerful". Numbers only from `facts.md`, each with its condition.

Facts used on the showcase: the eight rules and the five hard ones; the
`p0-placeholder` ceilings (Rs 2,000 automatic, Rs 500 unprovable, Rs 5,000 daily
store cap, 7-day damage window, 3 refunds in 90 days) always labelled as this
store's policy; 1164 tests, pyright clean; one process, one PostgreSQL, a laptop;
"no live store, no real customer: zero, and it stays zero".

Never on any page: a customer count, a testimonial, a logo, an adoption number,
"15 of 15" without its qualifier, "92 of 100" without the two wrong refunds, any
figure derived from the traffic generator, any claim that weakness 11.5 is
closed, any suggestion that the demo money is real.

Assumptions to confirm: that the showcase stays on 127.0.0.1 for now; that the
demo tenant's policy row stays the placeholder rather than a store's real one.

## 7. Accessibility plan

AA floors, per surface: contrast checked for every pair in section 3; reflow at
320 px with no sideways scroll (the hall clips inside its own box, it does not
widen the document); visible focus at 3 px in rim cyan, offset 3 px; targets
≥ 24 × 24 px; `prefers-reduced-motion` honoured with a visitor override;
`lang="en"`, `dir="ltr"`. Forms: every field labelled, errors named in text and
not by colour alone. The shop's payment step hands off to Razorpay's own
Checkout, whose accessibility is theirs; a visitor who cannot use it can still
reach the complaint form, and the page says so.

Beyond AA for this audience: the flow page works with JavaScript off, as a plain
list of six stages with their real timings.

## 8. Performance budget

LCP ≤ 2.5 s, INP ≤ 200 ms, CLS ≤ 0.1 on a mid laptop over localhost. Page weight
≤ 400 KB. Font budget 150 KB (PERF-003): the directions loaded 187–242 KB of
whole Google subsets; the build subsets Archivo and Plex Mono to the glyphs used,
which is the one `verify.mjs` warning still open. No images to lazy-load. The
Razorpay Checkout script loads only on the shop page, and only when the visitor
reaches the pay step.

## 9. Ethics check

| Element | Attribute test | Pattern checks | Rule IDs | Jurisdiction |
|---|---|---|---|---|
| "Pay" on the shop page | the amount, the currency and that it is test money are all stated before the button | no hidden cost, no preselected extra, no fake urgency | ETH-001, ETH-004 | IN |
| The complaint form | declining is leaving the page; nothing is pre-filled in the visitor's voice | no confirmshaming, no nagging | ETH-002 | IN |
| The verdict copy | says what the system decided and which rule decided it | no trick wording; a refusal is written as a refusal | ETH-003 | IN |
| The footer facts | every number carries its condition | no unearned authority, no invented proof | ETH-006 | IN |

Jurisdiction notes for the handover: India. The shop takes no real money, stores
no payment instrument, and says so on the page before the pay button; Razorpay's
test keys cannot move rupees. No personal data is asked for beyond a display
name the visitor invents. If this is ever deployed beyond 127.0.0.1 it needs TLS
before anything else — the desk's own bootstrap already refuses a non-loopback
bind for that reason.

## 10. Decision ledger

| # | Decision | Value | Reason | Rule IDs | Grade | Role |
|---|---|---|---|---|---|---|
| 1 | Level | Studio | a portfolio piece judged on taste, not a trust-first service | — | — | craft judgement |
| 2 | Direction | B, behind the glass | 8.9 weighted, highest of three; human chose it | TST-009 | D | creative choice |
| 3 | The claim is typed | text input, not a range | human's call; typing reads as using the system | — | — | human |
| 4 | Glass on six elements | kept | the repetition is the mechanic; glass appears nowhere else | TST-002 | D | creative choice |
| 5 | Brass | one control only | colour carries the hard/soft distinction without a sentence | COL | — | craft judgement |
| 6 | Dark hall | `#0a1017` base | derived from the subject; also keeps the desk's paper as its opposite | TST-005 | D | creative choice |
| 7 | No framework for motion | CSS + IntersectionObserver | the core must work without JS (TST-008); GSAP is weight for one page | TST-008 | D | craft judgement |
| 8 | Shop served from `storefront/web.py` | new module in the package | `tests/test_imports.py` forbids anything importing `storefront` | ADR-078 | — | project rule |
| 9 | One port | `nivaranam/showcase.py`, composition root | a demo should be one URL; `cli.py` already imports `storefront` | — | — | craft judgement |
| 10 | Demo tenant money mode | `test` | real Checkout needs test money; M14 counts `live` only | ADR-078 | — | project rule |
| 11 | Shop tickets | `data_origin = 'synthetic'` | a demo visitor is not a customer; `real tickets` stays 0 | ADR-078 | — | project rule |
| 12 | Order written after the gateway confirms | never before | nothing invented that Razorpay does not also hold | ADR-078 | — | project rule |
| 13 | Motion on/off control | footer, `localStorage` | Chrome on Linux reports "reduce" whenever GNOME animations are off | MOT, A11Y-008 | A | research-backed |
| 14 | Desk section order | unchanged | it is argued in ADR-048 and tested | ADR-048 | — | project rule |
| 15 | Fonts | Archivo + IBM Plex Mono, self-hosted, subset | OFL, Rs 0, and latin-ext carries U+20B9 | PERF-003 | B | craft judgement |

### Changed during the build (step 5 onwards)

| # | Decision | Value | Reason |
|---|---|---|---|
| 16 | Fonts, corrected | **not** `&text=`-subset; split latin / latin-ext by `unicode-range` | the pages print what a visitor types, and a face cut to the designer's own words breaks on the first accented letter somebody enters. Leaves fonts 187–201 KB against the 150 KB budget, which is the one open warning |
| 17 | Third surface's shape | a rail that fills, not a token travelling a pipe | there is no token: a stage either holds a finished row or it does not, and animating one would be the page's one lie |
| 18 | Ticket prose | one field, rendered with its own line breaks | the schema has `body` and no `subject`; `intake` folds the shop form's subject line into it. The first draft invented a `subject` field and the test caught it |
| 19 | Amounts | server sends paise, page formats | `rupees()` is the one rule for the rupee sign and Indian grouping; a second copy in Python had already written `Rs 499.00` |
| 20 | Goods over the shop's ceiling | shown on the shelf, disabled, with the reason | the limit is the subject of the whole page; hiding the thing it applies to would waste it |
| 21 | Disabled Pay button | outline, not faded brass | faded brass under near-black measured 2.48:1, and brass means a hand is on the control |
| 22 | Stage labels | `--etch`, not `--quiet` | 4.39:1 against the pane's lightest gradient stop, measured, not estimated |
| 23 | Razorpay contact prefill | dropped; the page says whose form it is instead | their sheet validates the number and ignores a prefilled one, and inventing one that passes means guessing at a real line |
| 24 | Desk restyle | same faces, same three colours, same 2px cut; **not** the glass | the first rule in `hall.css` is that nothing behind dense tabular data is blurred, and the desk is nothing but that. ADR-079's austerity is argued; this keeps every argued property and changes only what carries family resemblance |

## 11. Panel record

Lite. One conflict so far, between the skill's anti-slop warning (*"glass blur on
6 elements; use it once with a reason, not as a style"*) and the chosen concept.
Resolved in favour of the concept and recorded at ledger row 4: the six panes are
one component repeated, the repetition is the mechanic, and `backdrop-filter`
appears nowhere else in the project. It would be a real finding the moment glass
turns up on an unrelated card.

Second conflict, between the human's request for real Razorpay test money and
`storefront`'s refusal to book orders against non-simulated money. Resolved at
ledger rows 10–12 by separating *generated* orders from *gateway-confirmed* ones,
which is what that refusal was actually protecting.

## 12. Verify plan

Per surface, every round:

    node .claude/skills/kyrexi-aesthetics/scripts/verify.mjs <page> \
      --out <dir>/verify --widths 375,1440 --motion

Acceptance: zero blockers; award score ≥ 8.0 weighted with no criterion under 7;
visual gate with no 0; motion gate M1–M6 with no 0; `claims.py` clean against
`design/facts.md`; page weight under 400 KB.

Beyond the skill's own checks, the project's: `uv run pytest` green,
`uv run pyright` clean, `npm run build` and `npm test` green, and the existing
source-grep guards — including the one that holds the desk's section order and
the one that forbids `dangerouslySetInnerHTML`.

# Audience profile · Nivaranam showcase

Filled 2027-01-01 at intake. The human answered "go ahead" to both intake
questions, so direction and assets are mine to choose.

## Project
- type: portfolio showcase, three surfaces, inside an existing working system
- subject: an AI agent that resolves refund tickets inside money limits it
  cannot override -- and can show you, live, that it cannot override them
- primary action: **put a ticket through it yourself.** Buy something, pay in
  Razorpay test mode, ask for your money back, and watch what the system does
  with it.
- secondary actions: read why a decision came out that way; open the reviewer
  desk; read the reports
- existing assets: the desk's own design system (paper #f3f4f1, ink #10232b,
  three accents with one meaning each), a favicon (brick left edge + three
  ledger rules), system fonts only, 7 screenshots · stated+inferred · high

## Audience

### Primary: a hiring engineer or recruiter opening a portfolio link
- age band: 25-44 · assumed · medium
- locale and language: India first, then anywhere. English. · inferred · high
- script and direction: Latin, LTR. Hindi words appear in sample ticket text
  (Devanagari and Roman) because the real system handles them. · stated · high
- devices and network: desktop first (they are reading code and screenshots),
  phone second · inferred · medium
- context of use: **sceptical, in a hurry, has seen many portfolio projects
  that are a README and a screenshot.** First visit. The thing they are
  silently asking is "does this actually run?" · inferred · high
- domain expertise: expert in software, usually novice in refund policy and
  payments · inferred · medium
- accessibility needs: assume the general spread -- low vision, colour-vision
  deficiency, motion sensitivity. Reduced motion must be honoured because the
  flow page is built out of motion. · assumed · medium

### Secondary: someone the human is demonstrating to in person, on his laptop
- context of use: he is talking over it; the screen has to carry the point
  without him reading it out · stated · high

## Brand and tone
- level: **Studio** · inferred from "aesthetic", "glassmorphism", "wow factor"
  in the human's own words · high
- references: none given ("go ahead")
- assets available: none -- art-directed stand-ins in code · stated
- personality: exact, unhurried, legible, quietly confident, a little severe
- must feel like: a machine that shows its working. An instrument.
- must not feel like: a SaaS landing page; a fintech with a gradient and a
  phone mockup; anything that implies customers it does not have

## Constraints
- budget: Rs 0. Free and open-source only, local or free tier.
- stack: existing. React 19 + TypeScript + Vite, built into the Python
  package and served by one FastAPI process. PostgreSQL 18. No second runtime.
- hosting: local only for now (127.0.0.1). Deployment is a later decision.
- deadline and scale: three surfaces -- shop, flow, and a restyle of the desk
- legal context: IN. Real Razorpay **test** mode: the page takes a card number,
  so it must be unmistakable that nothing is charged and nothing is kept. No
  subscription, no cookies beyond the session cookie, no trackers, no ads.
- persuasion: **standard.** Not conversion mode. There is nothing to sell.

## Facts available
See `design/facts.md`. Every figure on the page comes from there, and the
quoting conditions in it are hard rules, not preferences.

## Missing facts, kept off the page
- data-needed: testimonials, customer count, revenue, team -- none exist
- data-needed: a live store -- M14 is 0 and the page says so rather than
  implying otherwise

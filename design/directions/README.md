# Three directions for the showcase · first screens only

Step 2 of the art direction. Each folder holds one sketch of the **first screen**,
nothing else: no second section, no real plumbing. The point is to choose a
direction, not to review a page.

Open them directly in a browser (`file://` works, the fonts are relative) or:

    cd design && python3 -m http.server 8777
    # http://127.0.0.1:8777/directions/A/index.html   (B, C likewise)

Screenshots are not in git — they are build output of a review. Regenerate them
with the command at the bottom of this file; they land in each direction's
`verify/` folder as `1440.png` and `375.png`. B's refused states were captured
separately by driving the page (`1440-held.png`, S1 turns; `1440-hard.png`, H3
turns and that pane has no handle).

Every number on all three screens comes from `design/facts.md` or from the code
(`policy/types.py` defaults, `policy/rules.py` rule text). The ₹2,000 ceiling is
the demo store's `p0-placeholder` policy and every screen says so.

---

## A · The decision note

**Concept.** The page is the note this agent writes for every refund it refuses —
a case sheet you can read, with the rule that stopped it named on it.

**Mechanic.** The note writes itself, field by field, and the box at the bottom is
stamped. Nothing to click.

**Visual language.** Bond paper and carbon. Newsreader (a serif with an optical-size
axis) at display scale against IBM Plex Mono for the fields. One oxide red, used for
the stamp and the verdict box only. The amount is set in the serif at 3.3 rem inside a
mono field, so the money reads as the subject and not as data. The sheet runs off
the right edge of the screen.

**Motion.** Writing: each value is clipped open left-to-right, 250 ms apart, then the
stamp lands once, rotated.

**Score** — Design 8 · Usability 9 · Creativity 6 · Content 9 → **8.0 weighted**
Best at: carrying the most true content per square inch, and the `model` / `python`
badges that show exactly how little the model decides.
Weakest at: the visitor does nothing, and bond-paper-plus-serif is close to the
default look of a generated page.

## B · Behind the glass

**Concept.** The page is the glass between a claim and the money. You can see the
amount the whole way; the rules are etched into the panes.

**Mechanic.** Six panes across the hall. Five are hard rules, etched, with no way
through them — H1 to H5. The sixth is S1, and it has a brass handle, because a
reviewer can open it. **Type a claim** and watch which pane turns: under ₹2,000
every pane is clear; over the ceiling the brass one turns and the desk can open
it; over the ₹4,980 the order actually captured, **H3** turns — and that pane has
no handle, because nobody can open it, reviewer included. The money never moves
on its own.

**Visual language.** A night hall: indigo to steel, a cyan rim-light on every leading
edge, brass for the one thing a person controls. Archivo at width 79% for the display
line, light and wide for the second sentence. Real `backdrop-filter` glass, with a lit
grid behind it so the blur has something to refract — glass used once, as the concept,
not as a surface style on every card.

**Motion.** Panes rise in sequence from the floor, 80 ms apart; the claim pulses; the
refused pane turns from the point of contact.

**Chosen.** The human picked B and changed one thing: the claim is typed, not
dragged. Typing an amount reads as using the system; dragging reads as a toy.
That change is what made the third state (H3, the pane with no handle) possible.

**Score** — Design 9 · Usability 9 · Creativity 9 · Content 8 → **8.9 weighted**
Best at: the one object — a handle on exactly one of six panes — that states the
project's whole argument without a sentence of explanation.
Weakest at: the pane interiors are empty, and Archivo is a capable face rather than
an unmistakable one.

## C · The refusal

**Concept.** The page refuses you before it sells you. The first screen is the
verdict, and you are the one who asked.

**Mechanic.** The amount is an input, set at 17 vw. Type into it and the whole screen
is the answer: oxide when a person has to decide, green when it goes out. Four
elements on the screen, nothing else.

**Visual language.** One colour flooding the whole screen, bone type over it. Anton
for the numerals and the verdict, cropping at the viewport edge; Plex Mono for the
rule. The default state is the refusal — that is the point of the direction.

**Motion.** The flood: a pane of the new colour wipes across the screen in 520 ms
when the verdict changes.

**Score** — Design 8 · Usability 7 · Creativity 9 · Content 6 → **7.7 weighted**
Best at: three seconds to understand the product, and the nerve of opening with a
refusal.
Weakest at: one fact per screen, and the typed number is not obviously typeable
without the line of text under it.

---

## Scores side by side

| | Design ×.4 | Usability ×.3 | Creativity ×.2 | Content ×.1 | Weighted |
|---|---|---|---|---|---|
| A · the decision note | 8 | 9 | 6 | 9 | 8.0 |
| **B · behind the glass** | **9** | **9** | **9** | **8** | **8.9** |
| C · the refusal | 8 | 7 | 9 | 6 | 7.7 |

Studio target is 8.0 weighted with no criterion below 7. A misses the floor on
Creativity (6), C on Content (6). B clears both.

**Recommended: B.** It is the only one whose mechanic is the architecture itself, it
is the one that makes the live pipeline page easy to build (the panes are the stages),
and glass earns its place as the concept rather than arriving as a style. A's content
density and its `model` / `python` attribution should be folded into B's case sheet;
C's typed amount should replace B's slider, because typing a number is a better demo
than dragging one.

## Checks on these sketches

`node .claude/skills/kyrexi-aesthetics/scripts/verify.mjs <dir>/index.html --root design
--out <dir>/verify --widths 375,1440 --motion`

All three: no blockers. Contrast AA at every text size, no horizontal scroll at
375 px, visible focus, `prefers-reduced-motion` honoured, content readable with
motion off, every frame under 33 ms on a 4× slower CPU.

One warning stands on all three: the web fonts are 64–242 KB against a 150 KB budget,
because these load whole Google Fonts subsets. The built pages will subset to the
glyphs actually used.

One warning stands on B: `backdrop-filter` on six elements. Kept deliberately — the
six panes are one component repeated, and the repetition is the mechanic. It would be
a real finding if glass were used on unrelated cards, and it is not used anywhere else.

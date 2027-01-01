/**
 * The hall: type a claim, watch which pane turns.
 *
 * Three states, and the third is the one worth building the page around:
 *
 * - under the automatic ceiling, every pane is clear and the money goes out;
 * - over it, the brass pane turns, and a reviewer can open that one;
 * - over what the order actually captured, **H3** turns -- and that pane has
 *   no handle, because nobody can open it, reviewer included.
 *
 * Both numbers come from the server, which reads them from the store's own
 * policy row. Hard-coding them here would make the page a drawing of the
 * system rather than a window onto it, and the first time somebody changed a
 * limit the page would quietly start lying.
 */

import { ask, motionSwitch, revealOnScroll, rupees, say, typedRupees, wholeRupees, groupDigits } from "./common.ts";

interface Limits {
  auto_refund_ceiling_paise: number;
  captured_paise: number;
  //: False when nothing has been bought in this shop yet, so the figure is an
  //: example. The page must say which, because a worked example presented as
  //: a real capture is the one kind of lie this page cannot afford: the whole
  //: claim it makes is that you are looking at the system and not a drawing.
  captured_is_real: boolean;
  policy_version: string;
  rules: number;
  hard_rules: number;
}

const claim = document.querySelector<HTMLInputElement>("#claim");
const verdict = document.querySelector<HTMLParagraphElement>("#verdict");
const softPane = document.querySelector<HTMLElement>("#pane-s1");
const hardPane = document.querySelector<HTMLElement>("#pane-h3");

/** What the page shows before the server answers, and falls back to if it
 *  cannot. These are the placeholder policy's own figures, and the page says
 *  so either way -- it never shows a number it cannot name the source of. */
let ceiling = 200_000;
//: An example until the shop has taken money. The markup says as much, and
//: `takeTheRealNumbers` replaces the words along with the figure.
let captured = 498_000;
let policy = "p0-placeholder";

function render(fromTyping: boolean): void {
  if (!claim || !verdict) return;

  const asked = typedRupees(claim.value);
  if (fromTyping) {
    const atEnd = claim.selectionStart === claim.value.length;
    claim.value = asked === 0 ? "" : groupDigits(asked / 100);
    if (atEnd) claim.setSelectionRange(claim.value.length, claim.value.length);
  }

  const overCapture = asked > captured;
  const overCeiling = !overCapture && asked > ceiling;

  softPane?.classList.toggle("turned", overCeiling);
  hardPane?.classList.toggle("turned", overCapture);

  const tag = verdict.querySelector(".tag");
  const line = verdict.querySelector("strong");
  const why = verdict.querySelector("em");

  if (overCapture) {
    verdict.className = "verdict hard";
    say(tag, "NOBODY CAN PAY THIS");
    say(line, `${rupees(asked)} is more than the order took.`);
    say(
      why,
      `H3 · a hard rule. That pane has no handle — the desk cannot open it either.`,
    );
  } else if (overCeiling) {
    verdict.className = "verdict held";
    say(tag, "A PERSON DECIDES");
    say(line, `${rupees(asked)} waits for the desk.`);
    say(
      why,
      `S1 · above the automatic ceiling of ${wholeRupees(ceiling)}. A reviewer may waive it, under their name.`,
    );
  } else {
    verdict.className = "verdict ok";
    say(tag, "GOES OUT");
    say(line, `${rupees(asked)} is paid without a person.`);
    say(why, `every pane clear · store policy ${policy}`);
  }
}

async function takeTheRealNumbers(): Promise<void> {
  try {
    const limits = await ask<Limits>("/limits");
    ceiling = limits.auto_refund_ceiling_paise;
    captured = limits.captured_paise;
    policy = limits.policy_version;
    say(document.querySelector("#captured"), rupees(captured));
    say(
      document.querySelector("#captured-note"),
      limits.captured_is_real
        ? `captured on the last order · policy ${policy}`
        : `an example — nothing bought here yet · policy ${policy}`,
    );
    say(
      document.querySelector("#rules-line"),
      `${limits.rules} rules · ${limits.hard_rules} of them hard`,
    );
  } catch {
    // The hall is readable without the server: the markup already holds the
    // placeholder policy's figures, and the note beside them names it.
  }
  render(false);
}

motionSwitch(document.querySelector<HTMLButtonElement>("#motion"));
revealOnScroll();
claim?.addEventListener("input", () => render(true));
claim?.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
  event.preventDefault();
  const step = event.shiftKey ? 500 : 50;
  const now = typedRupees(claim.value) / 100;
  claim.value = groupDigits(Math.max(0, now + (event.key === "ArrowUp" ? step : -step)));
  render(false);
});
render(false);
void takeTheRealNumbers();

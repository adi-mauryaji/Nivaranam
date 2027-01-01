/**
 * Where it goes: one ticket, six stages, read back from the database.
 *
 * This page draws nothing it has not been told. Every stage row, every state
 * and every timing comes from `GET /api/flow/{id}`, which reads the same
 * `ticket_stage` rows the worker writes. There is no animation of a token
 * sliding down a pipe, because there is no token: a stage either holds a
 * finished row or it does not, and the honest picture of that is a rail that
 * fills as the rows appear.
 *
 * It polls while anything is unfinished and stops when nothing can change.
 */

import { ask, motionSwitch, rupees, say, ServerSaidNo } from "./common.ts";

// --- what the server says ----------------------------------------------------

interface Wrote {
  ticket_id: number;
  body: string;
  order_ref: string;
  customer_ref: string;
}

interface Step {
  stage: string;
  status: string;
  attempt: number;
  error_code: string | null;
  error_text: string | null;
  took_ms: number | null;
  came_out: [string, string][];
}

interface Flow {
  ticket: Wrote;
  stages: Step[];
}

interface Waiting {
  ticket_id: number;
  first_line: string;
  order_ref: string;
  done: number;
  stages: number;
}

interface Queue {
  tickets: Waiting[];
}

// --- what each stage is for --------------------------------------------------

/**
 * One sentence per stage, written from the code rather than from a diagram.
 *
 * These are the only words on this page that do not come from the database,
 * and they describe what the stage *is*, never what it found. A stage that
 * has not run shows this and nothing else, so an empty pane is honest.
 */
const DOES: Record<string, string> = {
  gather:
    "Reads the order, the payment and this customer's refund history out of " +
    "the store, and freezes them as a case file. No model has seen anything yet.",
  assess:
    "The one stage a language model takes part in. It names the claim and the " +
    "order lines it is about. It is never asked for an amount and never given one.",
  decide:
    "Plain Python against eight rules. Five of them nobody can pass, a reviewer " +
    "included. The amount is computed from the frozen records, not read from the text.",
  approve:
    "Only reached when a soft rule stood in the way. A person answers, and the " +
    "rule they waived is written down against their name.",
  refund:
    "The money moves, once, against the same payment the order was paid with. " +
    "A repeat of this stage finds the refund already there and writes nothing.",
  reply:
    "The customer is told what was decided and which rule decided it. Nothing " +
    "here can change the amount.",
};

/** How a stage's status reads to somebody who has not read the schema. */
const STATE: Record<string, { text: string; className: string }> = {
  pending: { text: "waiting", className: "waits" },
  running: { text: "running now", className: "runs" },
  done: { text: "done", className: "ok" },
  failed: { text: "failed", className: "bad" },
  skipped: { text: "not needed", className: "waits" },
};

const TERMINAL = new Set(["done", "failed", "skipped"]);

/**
 * The `came_out` keys whose value arrives as plain paise.
 *
 * The server sends digits for these and nothing else; the one rule for what
 * an amount looks like lives in `rupees`, so there is no second copy of it on
 * the Python side waiting to disagree. `storefront/web.py` keeps the same
 * list under `MONEY_KEYS`, and a key added there and not here shows up as a
 * bare number, which is visible rather than silently wrong.
 */
const MONEY_KEYS = new Set(["amount", "put to a person"]);

// --- the page ----------------------------------------------------------------

const el = {
  pick: document.querySelector<HTMLSelectElement>("#pick"),
  said: document.querySelector<HTMLElement>("#flow-said"),
  wrote: document.querySelector<HTMLElement>("#wrote"),
  wroteBody: document.querySelector<HTMLElement>("#wrote-body"),
  wroteMeta: document.querySelector<HTMLElement>("#wrote-meta"),
  track: document.querySelector<HTMLElement>("#track"),
  foot: document.querySelector<HTMLElement>("#flow-foot"),
  template: document.querySelector<HTMLTemplateElement>("#step-template"),
};

let polling: number | undefined;
/** What the last draw showed, so a poll that changed nothing is not redrawn. */
let shown = "";

motionSwitch(document.querySelector<HTMLButtonElement>("#motion"));

void fillPicker();

el.pick?.addEventListener("change", () => {
  const id = Number(el.pick?.value ?? "");
  if (Number.isFinite(id) && id > 0) void follow(id);
});

/**
 * Fill the ticket list.
 *
 * An empty list is not an error and is not hidden: the shop is where tickets
 * come from, so the page says so and leaves the link in reach.
 */
async function fillPicker(): Promise<void> {
  if (!el.pick) return;
  try {
    const queue = await ask<Queue>("/queue");
    el.pick.replaceChildren();

    if (queue.tickets.length === 0) {
      el.pick.append(new Option("No tickets yet", ""));
      el.pick.disabled = true;
      say(
        el.said,
        "No complaints have been raised in this shop yet. Buy something in the " +
          "shop and raise one; it will appear here.",
      );
      return;
    }

    el.pick.disabled = false;
    el.pick.append(new Option("Choose a ticket…", ""));
    for (const ticket of queue.tickets) {
      const label = ticket.first_line === "" ? "no subject line" : ticket.first_line;
      el.pick.append(
        new Option(
          `#${ticket.ticket_id} · ${label} · ${ticket.done} of ${ticket.stages} stages`,
          String(ticket.ticket_id),
        ),
      );
    }
    say(el.said, "");

    // Deep link first, then the newest ticket, which is almost always the one
    // somebody has just raised in the other tab.
    const newest = queue.tickets[0];
    if (newest === undefined) return;
    const asked = new URLSearchParams(window.location.search).get("ticket");
    const wanted =
      asked !== null && queue.tickets.some((t) => String(t.ticket_id) === asked)
        ? asked
        : String(newest.ticket_id);
    el.pick.value = wanted;
    void follow(Number(wanted));
  } catch (error) {
    el.pick.replaceChildren(new Option("Cannot reach the shop", ""));
    el.pick.disabled = true;
    say(el.said, reason(error));
  }
}

/** Show one ticket, and keep showing it while it can still change. */
async function follow(ticketId: number): Promise<void> {
  window.clearTimeout(polling);
  shown = "";

  const url = new URL(window.location.href);
  url.searchParams.set("ticket", String(ticketId));
  window.history.replaceState(null, "", url);

  await draw(ticketId);
}

async function draw(ticketId: number): Promise<void> {
  let flow: Flow;
  try {
    flow = await ask<Flow>(`/flow/${ticketId}`);
  } catch (error) {
    say(el.said, reason(error));
    return;
  }
  say(el.said, "");

  // Redraw only when something actually moved. Replacing the panes on every
  // poll would restart their reveal and make a still page look busy.
  const state = JSON.stringify(flow.stages);
  if (state !== shown) {
    shown = state;
    paintTicket(flow.ticket);
    paintStages(flow.stages);
  }

  const unfinished = flow.stages.filter((stage) => !TERMINAL.has(stage.status));
  const done = flow.stages.length - unfinished.length;
  say(
    el.foot,
    `ticket #${flow.ticket.ticket_id} · ${done} of ${flow.stages.length} stages finished`,
  );

  if (unfinished.length === 0) {
    window.clearTimeout(polling);
    return;
  }
  if (done === 0 && !flow.stages.some((stage) => stage.status === "running")) {
    // Six pending rows and nobody working on them is not a page that is still
    // loading. Say which process is missing rather than spin.
    say(
      el.said,
      "Nothing has moved yet. The six stages exist and no worker has claimed " +
        "them. Start one against this shop's store — `nivaranam showcase` " +
        "printed which store that is when it started — with: " +
        "NIVARANAM_TENANT=<that store> nivaranam run --once",
    );
  }
  polling = window.setTimeout(() => void draw(ticketId), 2000);
}

function paintTicket(ticket: Wrote): void {
  if (!el.wrote) return;
  el.wrote.hidden = false;
  say(el.wroteBody, ticket.body);
  say(
    el.wroteMeta,
    `ticket #${ticket.ticket_id} · order ${ticket.order_ref || "none"} · ` +
      `customer ${ticket.customer_ref}`,
  );
}

function paintStages(stages: Step[]): void {
  if (!el.track || !el.template) return;

  const list = document.createElement("ol");
  list.className = "steps";

  for (const [index, stage] of stages.entries()) {
    const row = el.template.content.firstElementChild?.cloneNode(true);
    if (!(row instanceof HTMLElement)) continue;

    const state = STATE[stage.status] ?? { text: stage.status, className: "waits" };
    row.classList.add(state.className);
    // The one stage a person answers. Brass marks a human hand on this page
    // exactly as it marks the handle in the hall.
    if (stage.stage === "approve") row.classList.add("human");
    row.style.setProperty("--i", String(index));

    say(row.querySelector(".step-name"), stage.stage);
    say(
      row.querySelector(".step-state"),
      stage.attempt > 1 ? `${state.text} · attempt ${stage.attempt}` : state.text,
    );
    say(row.querySelector(".step-does"), DOES[stage.stage] ?? "");

    const out = row.querySelector(".step-out");
    if (out) {
      const lines: [string, string][] = [...stage.came_out];
      if (stage.error_code) {
        lines.push(["error", `${stage.error_code}: ${stage.error_text ?? ""}`.trim()]);
      }
      if (lines.length === 0) {
        out.remove();
      } else {
        for (const [key, value] of lines) {
          const term = document.createElement("dt");
          term.textContent = key;
          const detail = document.createElement("dd");
          const money = MONEY_KEYS.has(key);
          detail.textContent = money ? rupees(Number(value)) : value;
          if (money) detail.className = "money";
          out.append(term, detail);
        }
      }
    }

    say(
      row.querySelector(".step-took"),
      stage.took_ms === null ? "" : `took ${readTime(stage.took_ms)}`,
    );
    list.append(row);
  }

  el.track.replaceChildren(list);
}

// --- small things ------------------------------------------------------------

/** Milliseconds as something a person reads, not as a number with a unit. */
function readTime(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)} s`;
  const minutes = Math.floor(ms / 60_000);
  return `${minutes} min ${Math.round((ms % 60_000) / 1000)} s`;
}

function reason(error: unknown): string {
  if (error instanceof ServerSaidNo) return error.message;
  return "The shop is not answering. Is it running on this machine?";
}

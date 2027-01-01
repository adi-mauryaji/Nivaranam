/**
 * The handful of things all three showcase pages need.
 *
 * No framework here on purpose. The hall, the panes and every transition are
 * CSS; what is left is formatting money, asking the server a question, and
 * the motion switch. Keeping it to this is what lets the showcase load in a
 * fraction of the desk's weight, and it is also the light core the page falls
 * back to when JavaScript does not run at all.
 */

/** Where the showcase's own API lives, whatever path the page is served at. */
export const API = new URL("./api/", window.location.href).pathname.replace(/\/$/, "");

/** Rupees, Indian grouping, always two decimals. Amounts are paise. */
export function rupees(paise: number): string {
  return `₹${(paise / 100).toLocaleString("en-IN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

/** Whole rupees, no decimals. For a limit, which is never a fraction. */
export function wholeRupees(paise: number): string {
  return `₹${Math.round(paise / 100).toLocaleString("en-IN")}`;
}

/** The digits in what somebody typed, as paise, capped at seven figures. */
export function typedRupees(value: string): number {
  const digits = value.replace(/[^\d]/g, "").slice(0, 7);
  return digits === "" ? 0 : Number(digits) * 100;
}

export function groupDigits(rupeeValue: number): string {
  return rupeeValue.toLocaleString("en-IN");
}

export class ServerSaidNo extends Error {
  readonly status: number;

  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
  }
}

/**
 * Ask the showcase's API something.
 *
 * A refusal from the server carries a sentence written for a person; it is
 * shown as it arrived rather than replaced with a generic one, because the
 * refusals in this project are the interesting part.
 */
export async function ask<T>(path: string, body?: unknown): Promise<T> {
  // Built in two shapes rather than one with undefined fields: under
  // `exactOptionalPropertyTypes` a `body: undefined` is not the same as no
  // body, and the strictness is worth keeping for the sake of the amounts
  // these pages print.
  const init: RequestInit =
    body === undefined
      ? { method: "GET" }
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        };
  const response = await fetch(`${API}${path}`, init);
  const text = await response.text();
  let parsed: unknown = null;
  try {
    parsed = text === "" ? null : JSON.parse(text);
  } catch {
    parsed = null;
  }
  if (!response.ok) {
    throw new ServerSaidNo(response.status, detailOf(parsed) ?? response.statusText);
  }
  return parsed as T;
}

function detailOf(parsed: unknown): string | null {
  if (parsed === null || typeof parsed !== "object") return null;
  const detail = (parsed as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  // FastAPI's validation errors arrive as a list of objects.
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { msg?: unknown; loc?: unknown };
    const where = Array.isArray(first.loc) ? first.loc.slice(-1)[0] : null;
    const why = typeof first.msg === "string" ? first.msg : "that is not accepted";
    return where ? `${String(where)}: ${why}` : why;
  }
  return null;
}

/**
 * The motion switch.
 *
 * The device decides first: `prefers-reduced-motion: reduce` means still. But
 * Chrome on Linux reports that whenever GNOME animations are off, which is
 * the default setting on a laptop like the one this was built on, and a
 * visitor who never asked for it would see a page that looks broken rather
 * than calm. So the choice is theirs to change, it is remembered, and nothing
 * turns motion on without a click.
 */
export function motionSwitch(button: HTMLButtonElement | null): void {
  const KEY = "nivaranam-motion";
  const asks = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const saved = window.localStorage.getItem(KEY);
  const root = document.documentElement;

  const apply = (on: boolean) => {
    root.classList.toggle("still", !on);
    // `motion` overrules the media query for a visitor who asked for it back.
    root.classList.toggle("motion", on && asks);
    if (button) {
      button.textContent = `Motion: ${on ? "on" : "off"}`;
      button.setAttribute("aria-pressed", String(!on));
    }
  };

  let on = saved === null ? !asks : saved === "on";
  apply(on);

  button?.addEventListener("click", () => {
    on = !on;
    window.localStorage.setItem(KEY, on ? "on" : "off");
    apply(on);
  });
}

/** Reveal blocks as they arrive. Without this they are simply visible. */
export function revealOnScroll(): void {
  const blocks = document.querySelectorAll<HTMLElement>(".reveal");
  if (blocks.length === 0) return;
  if (!("IntersectionObserver" in window)) {
    blocks.forEach((block) => block.classList.add("seen"));
    return;
  }
  const watcher = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          entry.target.classList.add("seen");
          watcher.unobserve(entry.target);
        }
      }
    },
    // Start the reveal when the block's top reaches about 82% of the viewport.
    { rootMargin: "0px 0px -18% 0px" },
  );
  blocks.forEach((block) => watcher.observe(block));
}

/** Put text on the page. Never markup: nothing here builds HTML from data. */
export function say(element: Element | null, text: string): void {
  if (element) element.textContent = text;
}

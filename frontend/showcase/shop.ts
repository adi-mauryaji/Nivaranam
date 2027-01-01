/**
 * The shop: pick, pay, complain.
 *
 * The order of operations here is the part worth reading. The page opens an
 * order at Razorpay, hands Checkout the public key, and then does **nothing**
 * until the server has verified the signature and asked the provider what it
 * actually holds. Only then does an order exist in the shop's book. A page
 * that booked on its own say-so would be a page that can invent a paid order
 * by changing one line in a console.
 *
 * Checkout's script is loaded at the moment somebody presses pay, not before:
 * a visitor who only reads the shelf never makes a request to Razorpay.
 */

import {
  ServerSaidNo,
  ask,
  motionSwitch,
  rupees,
  say,
  wholeRupees,
} from "./common.ts";

const CHECKOUT_JS = "https://checkout.razorpay.com/v1/checkout.js";

interface SoldItem {
  sku: string;
  description: string;
  amount_paise: number;
}

interface Catalogue {
  items: SoldItem[];
  currency: string;
  ceiling_paise: number;
}

interface Opened {
  order_id: string;
  amount_paise: number;
  currency: string;
  key_id: string;
  lines: string[];
}

interface Booked {
  order_ref: string;
  amount_paise: number;
  lines: string[];
  happened: string;
}

interface Raised {
  ticket_id: number;
  created: boolean;
}

/** Razorpay's Checkout, as much of it as this page uses. */
interface CheckoutOptions {
  key: string;
  amount: number;
  currency: string;
  name: string;
  description: string;
  order_id: string;
  handler: (answer: {
    razorpay_payment_id: string;
    razorpay_order_id: string;
    razorpay_signature: string;
  }) => void;
  modal?: { ondismiss?: () => void };
  theme?: { color?: string };
  prefill?: { name?: string; email?: string; contact?: string };
}

/**
 * What the payment sheet is handed instead of asking the visitor.
 *
 * The shop has no use for a name or an address: the shopper is a cookie, the
 * ticket is synthetic, and nothing is ever sent to anybody. So the sheet gets
 * a reserved example address -- RFC 2606 keeps `example.com` for exactly this
 * -- and it is visibly not a person's.
 *
 * There is deliberately no `contact` here. Razorpay's sheet asks for a mobile
 * number and validates it against their own rules; a prefilled one is either
 * ignored or refused, and inventing a number that passes would mean guessing
 * at somebody's real line. The page says so in its standing notice instead,
 * which is the honest version: that form is Razorpay's, and nothing typed
 * into it reaches this shop.
 */
const NOT_A_CUSTOMER = {
  name: "Showcase visitor",
  email: "shopper@example.com",
} as const;

interface CheckoutInstance {
  open: () => void;
  on: (event: string, handler: (failure: unknown) => void) => void;
}

declare global {
  interface Window {
    Razorpay?: new (options: CheckoutOptions) => CheckoutInstance;
  }
}

type Line = { label: string; paise: number; sku: string | null };

const basket: Line[] = [];
let ceiling = 500_000;
let orderRef = "";

const el = {
  shelf: document.querySelector<HTMLUListElement>("#shelf"),
  shelfLabel: document.querySelector<HTMLElement>("#shelf-label"),
  basket: document.querySelector<HTMLUListElement>("#basket"),
  total: document.querySelector<HTMLElement>("#total"),
  pay: document.querySelector<HTMLButtonElement>("#pay"),
  happened: document.querySelector<HTMLSelectElement>("#happened"),
  buySaid: document.querySelector<HTMLElement>("#buy-said"),
  stepBuy: document.querySelector<HTMLElement>("#step-buy"),
  stepComplain: document.querySelector<HTMLElement>("#step-complain"),
  stepDone: document.querySelector<HTMLElement>("#step-done"),
  receipt: document.querySelector<HTMLElement>("#receipt-body"),
  subject: document.querySelector<HTMLInputElement>("#subject"),
  body: document.querySelector<HTMLTextAreaElement>("#body"),
  complain: document.querySelector<HTMLButtonElement>("#complain"),
  complainSaid: document.querySelector<HTMLElement>("#complain-said"),
  doneLine: document.querySelector<HTMLElement>("#done-line"),
  doneNote: document.querySelector<HTMLElement>("#done-note"),
  doneFlow: document.querySelector<HTMLAnchorElement>("#done-flow"),
  again: document.querySelector<HTMLButtonElement>("#again"),
  customWhat: document.querySelector<HTMLInputElement>("#custom-what"),
  customPrice: document.querySelector<HTMLInputElement>("#custom-price"),
  customAdd: document.querySelector<HTMLButtonElement>("#custom-add"),
};

// --- the shelf --------------------------------------------------------------

function drawShelf(items: SoldItem[]): void {
  if (!el.shelf) return;
  el.shelf.replaceChildren(
    ...items.map((item) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "shelf-item";

      const what = document.createElement("span");
      what.className = "shelf-what";
      what.textContent = item.description;

      const price = document.createElement("span");
      price.className = "shelf-price";
      price.textContent = rupees(item.amount_paise);

      const sku = document.createElement("span");
      sku.className = "shelf-sku";
      sku.textContent = item.sku;

      // Some of the shop's own goods cost more than it will take in one
      // basket. Saying so on the shelf rather than after the click turns a
      // dead end into the thing this whole demonstration is about: a limit
      // you can see before you reach it.
      const overCeiling = item.amount_paise > ceiling;
      if (overCeiling) {
        button.disabled = true;
        button.classList.add("shelf-over");
        sku.textContent = `${item.sku} · over this shop's ceiling`;
      }

      button.append(what, price, sku);
      if (!overCeiling) {
        button.addEventListener("click", () =>
          add({ label: item.description, paise: item.amount_paise, sku: item.sku }),
        );
      }

      const row = document.createElement("li");
      row.append(button);
      return row;
    }),
  );
}

// --- the basket -------------------------------------------------------------

function add(line: Line): void {
  if (basket.length >= 4) {
    say(el.buySaid, "Four things is as much as this demo carries. Remove one first.");
    return;
  }
  basket.push(line);
  say(el.buySaid, "");
  drawBasket();
}

function drawBasket(): void {
  if (!el.basket) return;

  if (basket.length === 0) {
    const empty = document.createElement("li");
    empty.className = "basket-empty";
    empty.textContent = "Nothing in it yet.";
    el.basket.replaceChildren(empty);
  } else {
    el.basket.replaceChildren(
      ...basket.map((line, index) => {
        const row = document.createElement("li");

        const what = document.createElement("span");
        what.className = "basket-what";
        what.textContent = line.label;

        const price = document.createElement("span");
        price.className = "basket-price";
        price.textContent = rupees(line.paise);

        const drop = document.createElement("button");
        drop.type = "button";
        drop.className = "basket-drop";
        drop.textContent = "Remove";
        drop.setAttribute("aria-label", `Remove ${line.label}`);
        drop.addEventListener("click", () => {
          basket.splice(index, 1);
          say(el.buySaid, "");
          drawBasket();
        });

        row.append(what, price, drop);
        return row;
      }),
    );
  }

  const total = basket.reduce((sum, line) => sum + line.paise, 0);
  say(el.total, rupees(total));

  if (el.pay) {
    el.pay.textContent = `Pay ${rupees(total)}`;
    const tooMuch = total > ceiling;
    el.pay.disabled = basket.length === 0 || tooMuch;
    if (tooMuch) {
      say(
        el.buySaid,
        `That is over this shop's ceiling of ${wholeRupees(ceiling)}. It sells invented goods to show a pipeline.`,
      );
    }
  }
}

// --- paying -----------------------------------------------------------------

function loadCheckout(): Promise<void> {
  if (window.Razorpay) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = CHECKOUT_JS;
    script.onload = () => resolve();
    script.onerror = () =>
      reject(new Error("Razorpay's Checkout script did not load. Are you offline?"));
    document.head.append(script);
  });
}

async function pay(): Promise<void> {
  if (!el.pay || basket.length === 0) return;
  el.pay.disabled = true;
  say(el.buySaid, "Opening an order at Razorpay…");

  const custom = basket.find((line) => line.sku === null);
  try {
    await loadCheckout();
    const opened = await ask<Opened>("/checkout", {
      skus: basket.filter((line) => line.sku !== null).map((line) => line.sku),
      custom: custom ? { description: custom.label, amount_paise: custom.paise } : null,
      happened: el.happened?.value ?? "delivered",
    });
    openCheckout(opened);
  } catch (trouble) {
    el.pay.disabled = false;
    say(el.buySaid, trouble instanceof Error ? trouble.message : String(trouble));
  }
}

function openCheckout(opened: Opened): void {
  const Checkout = window.Razorpay;
  if (!Checkout) {
    say(el.buySaid, "Razorpay's Checkout is not available on this page.");
    if (el.pay) el.pay.disabled = false;
    return;
  }

  say(el.buySaid, "Razorpay has the order. Pay it with a test card or test UPI id.");

  const sheet = new Checkout({
    key: opened.key_id,
    amount: opened.amount_paise,
    currency: opened.currency,
    name: "Lamploom",
    description: opened.lines.join(", ").slice(0, 120),
    order_id: opened.order_id,
    theme: { color: "#c9a24a" },
    prefill: { ...NOT_A_CUSTOMER },
    modal: {
      ondismiss: () => {
        if (el.pay) el.pay.disabled = false;
        say(el.buySaid, "You closed the payment sheet. Nothing was taken and nothing booked.");
      },
    },
    handler: (answer) => {
      void confirmPaid(answer);
    },
  });

  sheet.on("payment.failed", () => {
    if (el.pay) el.pay.disabled = false;
    say(
      el.buySaid,
      "Razorpay refused that payment. Nothing was booked — try the test card above.",
    );
  });

  sheet.open();
}

async function confirmPaid(answer: {
  razorpay_payment_id: string;
  razorpay_order_id: string;
  razorpay_signature: string;
}): Promise<void> {
  say(el.buySaid, "Checking the payment with Razorpay before writing anything down…");
  try {
    const booked = await ask<Booked>("/paid", {
      order_id: answer.razorpay_order_id,
      payment_id: answer.razorpay_payment_id,
      signature: answer.razorpay_signature,
    });
    orderRef = booked.order_ref;
    showReceipt(booked, answer.razorpay_payment_id);
  } catch (trouble) {
    if (el.pay) el.pay.disabled = false;
    say(
      el.buySaid,
      trouble instanceof ServerSaidNo
        ? `The shop would not book it: ${trouble.message}`
        : String(trouble),
    );
  }
}

const HAPPENED_AS: Record<string, string> = {
  delivered: "delivered to you",
  in_transit: "still in transit, never delivered",
  cancelled: "cancelled before dispatch",
  returned: "sent back and received",
};

function showReceipt(booked: Booked, paymentId: string): void {
  if (el.receipt) {
    el.receipt.replaceChildren(
      ...([
        ["order", booked.order_ref],
        ["you bought", booked.lines.join(", ")],
        ["paid", rupees(booked.amount_paise)],
        ["fulfilment", HAPPENED_AS[booked.happened] ?? booked.happened],
        ["razorpay payment", paymentId],
      ] as [string, string][]).flatMap(([term, value]) => {
        const dt = document.createElement("dt");
        dt.textContent = term;
        const dd = document.createElement("dd");
        dd.textContent = value;
        return [dt, dd];
      }),
    );
  }
  el.stepBuy?.setAttribute("hidden", "");
  el.stepComplain?.removeAttribute("hidden");
  el.stepComplain?.scrollIntoView({ block: "start" });
  el.subject?.focus();
}

// --- complaining ------------------------------------------------------------

async function complain(): Promise<void> {
  const subject = el.subject?.value.trim() ?? "";
  const body = el.body?.value.trim() ?? "";
  if (subject === "" || body === "") {
    say(el.complainSaid, "A subject and a few words about what happened, please.");
    return;
  }
  if (el.complain) el.complain.disabled = true;
  say(el.complainSaid, "Putting it through the front door…");

  try {
    const raised = await ask<Raised>("/complaint", {
      order_ref: orderRef,
      subject,
      body,
    });
    say(
      el.doneLine,
      `Ticket ${raised.ticket_id} is in the queue against ${orderRef}.`,
    );
    say(
      el.doneNote,
      raised.created
        ? "Six stages are waiting on it: gather, assess, decide, approve, refund, reply."
        : "This complaint was already in the queue, so nothing was added.",
    );
    if (el.doneFlow) el.doneFlow.href = `./flow?ticket=${raised.ticket_id}`;
    el.stepComplain?.setAttribute("hidden", "");
    el.stepDone?.removeAttribute("hidden");
    el.stepDone?.scrollIntoView({ block: "start" });
  } catch (trouble) {
    if (el.complain) el.complain.disabled = false;
    say(el.complainSaid, trouble instanceof Error ? trouble.message : String(trouble));
  }
}

// --- wiring -----------------------------------------------------------------

motionSwitch(document.querySelector<HTMLButtonElement>("#motion"));

el.pay?.addEventListener("click", () => void pay());
el.complain?.addEventListener("click", () => void complain());
el.again?.addEventListener("click", () => {
  window.location.reload();
});

el.customAdd?.addEventListener("click", () => {
  const what = el.customWhat?.value.trim() ?? "";
  const digits = (el.customPrice?.value ?? "").replace(/[^\d]/g, "");
  if (what === "" || digits === "") {
    say(el.buySaid, "Both a description and a price, please.");
    return;
  }
  add({ label: what, paise: Number(digits) * 100, sku: null });
  if (el.customWhat) el.customWhat.value = "";
  if (el.customPrice) el.customPrice.value = "";
});

void (async () => {
  try {
    const shelf = await ask<Catalogue>("/catalogue");
    ceiling = shelf.ceiling_paise;
    drawShelf(shelf.items);
    say(
      el.shelfLabel,
      `THE SHELF · click to add · nothing over ${wholeRupees(ceiling)} in one basket`,
    );
    drawBasket();
  } catch (trouble) {
    say(
      el.shelf?.querySelector(".shelf-empty") ?? null,
      trouble instanceof ServerSaidNo
        ? trouble.message
        : "The shop is not answering. Is `nivaranam showcase` running?",
    );
  }
})();

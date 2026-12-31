/**
 * The JSON the desk reads, and the two requests it sends.
 *
 * These types are a description of what `nivaranam/web/api.py` publishes, not
 * a guarantee about it. The compiler cannot check a server, so the few fields
 * the page would be dangerous to be wrong about -- the amounts -- are read
 * through `paise()`, which returns null rather than guessing zero. A screen
 * that says a nothing-field is "₹0.00" has told a reviewer a figure.
 *
 * Nothing here can ask for money to move. `answer` sends a yes or a no and a
 * note; there is no amount in the body and the server would refuse one -- and
 * since reviewer login there is no name in it either. The signature is copied
 * off the session server-side, so the desk cannot sign as somebody: a body
 * carrying `reviewer` comes back 422 rather than being overridden quietly.
 *
 * A 401 is an ordinary answer here, not a fault. It is what a fresh page load
 * gets before anyone signs in, and what a 12-hour session gets when it runs
 * out mid-shift; both land on the login screen.
 */

export type Finding = { code: string; detail: string }

export type Line = { line_id: string; description: string; amount_paise: number }

export type ShipmentEvent = { kind: string; occurred_at: string }

export type Payment = {
  payment_ref: string
  amount_paise: number
  captured: boolean
  captured_at: string | null
}

export type Order = {
  order_ref: string
  customer_ref: string
  currency: string
  status: string
  placed_at: string
  promised_delivery_at: string | null
  cancelled_before_dispatch: boolean
  lines: Line[]
  payments: Payment[]
  external_refunded_paise: number
}

/** One ticket waiting for a person, with the records it was decided on. */
export type Case = {
  decision_id: number
  ticket_id: number
  customer_ref: string
  order_ref: string | null
  subject: string
  body: string
  order: Order | null
  lines: Line[]
  captured_paise: number
  external_refunded_paise: number
  shipment_events: ShipmentEvent[]
  records_unavailable: boolean
  findings: Finding[]
  reason: string
  line_item_ids: string[]
  proposed_amount_paise: number
  summary: string | null
  model_id: string | null
}

export type PolicyLimits = {
  version: string
  auto_refund_ceiling_paise: number
  unprovable_ceiling_paise: number
  unprovable_daily_store_cap_paise: number
  unprovable_window_days: number
  damage_claim_window_days: number
  customer_refund_window_days: number
  max_refunds_in_window: number
  not_delivered_grace_days: number
}

export type Limits = {
  profile: string
  money_mode: string
  investigator: string
  pipeline: number
  policy: PolicyLimits
}

/** Who is at the desk. No token: that lives in an HttpOnly cookie. */
export type SignedIn = {
  email: string
  display_name: string
}

export type Shape = {
  name: string
  table: string
  required: string[]
  optional: string[]
}

export type ImportReport = {
  files: { shape: string; written: number; skipped: number }[]
  unknown_orders: string[]
}

/**
 * An amount, or null if the server did not send a whole number.
 *
 * Used instead of reading the field straight, because the alternative to
 * null is a zero that looks exactly like a real zero.
 */
export function paise(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) ? value : null
}

/** What the server said went wrong, carried so a screen can say it. */
export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.status = status
    this.name = "ApiError"
  }
}

async function send<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response
  try {
    response = await fetch(path, init)
  } catch {
    // A failed fetch is almost always the process not running. Saying so
    // beats "Failed to fetch", which reads like a bug in the page.
    throw new ApiError(0, "Nivaranam is not answering on this address. Is `nivaranam serve` running?")
  }

  if (!response.ok) {
    // FastAPI puts the reason in `detail`, and for a refused import that
    // reason is a sentence written for a seller, so it is worth digging out.
    let detail = `${response.status} from ${path}`
    try {
      const body: unknown = await response.json()
      if (body && typeof body === "object" && "detail" in body) {
        const reported = (body as { detail: unknown }).detail
        if (typeof reported === "string") detail = reported
      }
    } catch {
      /* no JSON body; the status line is all there is to report */
    }
    throw new ApiError(response.status, detail)
  }

  return (await response.json()) as T
}

const JSON_BODY = { "content-type": "application/json" }

export const api = {
  approvals: () => send<Case[]>("/approvals"),

  limits: () => send<Limits>("/limits"),

  shapes: () => send<{ shapes: Shape[] }>("/imports"),

  /**
   * Record an answer. Does not move money: the worker does, after re-running
   * the whole policy on fresh records.
   *
   * The name comes back in the reply rather than going out in the request --
   * the server reads it off the session, and showing what it recorded is how
   * the page can say "recorded as Priya Nair" truthfully.
   */
  answer: (decisionId: number, approved: boolean, note: string) =>
    send<{ decision_id: number; approved: boolean; reviewer: string }>(
      `/approvals/${decisionId}`,
      {
        method: "POST",
        headers: JSON_BODY,
        body: JSON.stringify({ approved, note }),
      },
    ),

  /** Who is signed in. A 401 here is the usual answer, not a failure. */
  me: () => send<SignedIn>("/me"),

  /**
   * Sign in. The password goes out once and is never held in this client:
   * the reply carries a name and the session arrives as a cookie the page
   * cannot read.
   */
  login: (email: string, password: string) =>
    send<SignedIn>("/login", {
      method: "POST",
      headers: JSON_BODY,
      body: JSON.stringify({ email, password }),
    }),

  logout: () => send<{ signed_out: boolean }>("/logout", { method: "POST" }),

  importCsv: (csv: string) =>
    send<ImportReport>("/imports", {
      method: "POST",
      headers: JSON_BODY,
      body: JSON.stringify({ csv }),
    }),
}

/**
 * Writing numbers and moments for a person to read.
 *
 * This is the only module that turns a figure from the API into a string on
 * the screen, and it is a separate module so it can be tested without a
 * browser: `node --test` runs the file beside it.
 *
 * Nothing here parses money back. Every amount the API sends is whole paise
 * in an integer, these functions return strings, and a string cannot travel
 * back into a calculation -- which is the bug the paise discipline exists to
 * prevent. The server used to format too; it stopped when the desk became a
 * client, so there is one implementation rather than two that agree today.
 */

/**
 * Indian digit grouping: 12,34,567 rather than 1,234,567.
 *
 * Built once at module load. Constructing an `Intl` formatter is not free and
 * a queue redraws on every answer.
 */
const GROUPED = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 })

const DAY = new Intl.DateTimeFormat("en-IN", {
  day: "numeric",
  month: "short",
  year: "numeric",
})

const DAY_AND_TIME = new Intl.DateTimeFormat("en-IN", {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
})

/**
 * Whole paise as rupees. The one place an amount is divided.
 *
 * The division is exact: IEEE-754 returns the correctly rounded quotient, and
 * every integer below 2^53 is representable, so `n / 100` for an integer `n`
 * is never 1248.9999999999998. Only the rupee part goes through `Intl`, as an
 * integer -- handing it a fractional rupee value is how a formatter ends up
 * rounding money.
 */
export function rupees(paise: number): string {
  const sign = paise < 0 ? "\u2212" : ""
  const n = Math.abs(Math.trunc(paise))
  return `${sign}\u20b9${GROUPED.format(Math.trunc(n / 100))}.${String(n % 100).padStart(2, "0")}`
}

/**
 * A policy finding's detail, with its paise written as rupees.
 *
 * `policy/findings.py` writes two shapes that carry a raw figure, because its
 * audience is the audit and the test suite rather than a reviewer:
 *
 *   "89900 paise is above the 50000 allowed for a claim the records cannot prove"
 *   "89900 paise is above the automatic ceiling of 200000"
 *
 * Only those two are rewritten. Everything else a finding says is already
 * plain English and is left exactly as the rules' author wrote it -- a
 * cleverer rewriter here would be the desk editing the policy's own words.
 */
export function legible(detail: string): string {
  return detail
    .replace(/\b(\d+) paise\b/g, (_match, amount: string) => rupees(Number(amount)))
    .replace(
      /\b(above the|ceiling of) (\d+)\b/g,
      (_match, lead: string, limit: string) => `${lead} ${rupees(Number(limit))}`,
    )
}

/**
 * A moment from the records, in the reader's own timezone.
 *
 * A value with no time in it -- `2026-12-20`, which is what a CSV import
 * writes -- is shown as a date, not as midnight. Showing "20 Dec 2026, 00:00"
 * claims a precision the record does not have, and a reviewer comparing a
 * delivery window to a claim date would be reading an invented hour.
 *
 * Anything unparseable comes back exactly as it arrived. A reviewer seeing a
 * raw timestamp knows something is wrong with it; one seeing "Invalid Date"
 * has been told nothing.
 */
export function when(moment: string | null): string {
  if (!moment) return ""
  const parsed = new Date(moment)
  if (Number.isNaN(parsed.getTime())) return moment
  const dateOnly = !moment.includes("T") && !moment.includes(":")
  return (dateOnly ? DAY : DAY_AND_TIME).format(parsed)
}

/**
 * A line id with the order reference taken off the front.
 *
 * `gather` writes line ids as `ORD-3002-L1`, and a column of them under a
 * heading that already says ORD-3002 is eleven characters of noise in front
 * of the one character that differs. The reference is only stripped when it
 * is actually the prefix, so an id from anywhere else is shown whole.
 */
export function shortLine(lineId: string, orderRef: string | null): string {
  if (!orderRef) return lineId
  for (const prefix of [`${orderRef}-`, `${orderRef}_`, orderRef]) {
    if (lineId.startsWith(prefix) && lineId.length > prefix.length) {
      return lineId.slice(prefix.length)
    }
  }
  return lineId
}

/**
 * One waiting case: the record, then why it stopped, then what people wrote.
 *
 * **THE ORDER OF THE SECTIONS BELOW IS A SECURITY PROPERTY, NOT A LAYOUT
 * PREFERENCE.** Blueprint section 11.2 names the reviewer as the remaining
 * injection target: the model's `summary` can be steered by the ticket into
 * arguing for a refund, and a tired reviewer is the last thing between that
 * argument and a soft rule being waived. So the records -- which came out of
 * a database, not out of a sentence -- are rendered first and in full, the
 * customer's own words after them, and the model's summary last, under a
 * label that says nobody checked it. Reordering these four sections changes
 * what the page is for.
 *
 * The customer's subject line is deliberately not in the heading. It is the
 * first paragraph of their message, so it is already below, and a heading is
 * exactly where text somebody else wrote gets read as the page's own voice.
 *
 * React escapes every string below by construction. The shop's line
 * descriptions and the customer's message are both untrusted text (ADR-036),
 * and this is where they are finally shown to a person; the only way to undo
 * that escaping is `dangerouslySetInnerHTML`, which appears nowhere in this
 * directory and which a test greps for.
 */
import { useState } from "react"

import { paise, type Case } from "../api.ts"
import { legible, rupees, shortLine, when } from "../format.ts"

/** An amount, or a dash. Never a zero standing in for "we do not know". */
function Money({ value }: { value: number | null }) {
  return <>{value === null ? "\u2014" : rupees(value)}</>
}

function TheRecord({ waiting }: { waiting: Case }) {
  const order = waiting.order
  const claimed = new Set(waiting.line_item_ids)
  const refunded = paise(waiting.external_refunded_paise)

  return (
    <section>
      <h3 className="part">The record</h3>

      {order === null ? (
        /* Only the first of these can reach this queue today: a ticket that
           names no order has its approve stage skipped (ADR-014), and an
           order this store does not have is denied outright by H1. The
           second is here because the policy decides which decisions are a
           person's, and a page that renders nothing for a case it did not
           expect is worse than one that says what it does not have. */
        <p className="gone">
          {waiting.records_unavailable
            ? "The store did not answer when these records were gathered. The policy decided without them, which is why it decided nothing."
            : "No order record was kept for this ticket. Find the order before answering."}
        </p>
      ) : (
        <>
          <table className="facts">
            <tbody>
              <tr>
                <th scope="row">Status</th>
                <td>{order.status}</td>
              </tr>
              <tr>
                <th scope="row">Placed</th>
                <td>{when(order.placed_at)}</td>
              </tr>
              {order.promised_delivery_at !== null && (
                <tr>
                  <th scope="row">Promised by</th>
                  <td>{when(order.promised_delivery_at)}</td>
                </tr>
              )}
              <tr>
                <th scope="row">Captured</th>
                <td>
                  <Money value={paise(waiting.captured_paise)} />
                </td>
              </tr>
              {refunded !== null && refunded > 0 && (
                <tr>
                  <th scope="row">Already returned</th>
                  <td>
                    <Money value={refunded} /> by the shop, outside Nivaranam
                  </td>
                </tr>
              )}
              {waiting.shipment_events.length > 0 && (
                <tr>
                  <th scope="row">Courier</th>
                  <td>
                    {waiting.shipment_events.map((event, index) => (
                      <span className="courier" key={`${event.kind}-${event.occurred_at}-${index}`}>
                        {event.kind} <span>{when(event.occurred_at)}</span>
                      </span>
                    ))}
                  </td>
                </tr>
              )}
            </tbody>
          </table>

          {waiting.lines.length > 0 && (
            <>
              <table className="lines">
                <thead>
                  <tr>
                    <th scope="col" className="ref">
                      Line
                    </th>
                    <th scope="col">What the shop calls it</th>
                    <th scope="col" className="amount">
                      Amount
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {waiting.lines.map((line) => (
                    <tr key={line.line_id} className={claimed.has(line.line_id) ? "claimed" : ""}>
                      <td className="ref">{shortLine(line.line_id, waiting.order_ref)}</td>
                      <td>{line.description}</td>
                      <td className="amount">
                        <Money value={paise(line.amount_paise)} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {claimed.size > 0 && (
                <p className="legend">
                  {claimed.size === 1 ? "the line" : "the lines"} this claim is about
                </p>
              )}
            </>
          )}
        </>
      )}
    </section>
  )
}

function WhyItStopped({
  waiting,
  reviewer,
  busy,
  onAnswer,
}: {
  waiting: Case
  reviewer: string
  busy: boolean
  onAnswer: (approved: boolean, note: string) => void
}) {
  const [note, setNote] = useState("")
  const proposed = paise(waiting.proposed_amount_paise)
  const noteId = `note-${waiting.decision_id}`

  return (
    <section className="stop">
      <h3 className="part">Stopped by</h3>

      {/* The policy's own verdict first, then every finding behind it. The
          verdict alone drops the detail a reviewer has to weigh; the findings
          alone drop the policy's conclusion. The code is printed verbatim
          because it is a grep handle -- `/explain`, the MCP door and the audit
          all say this same string, and a reviewer who searches for what is on
          their screen has to find the same ticket. */}
      <p className="verdict">
        <code>{waiting.reason}</code>
      </p>

      {waiting.findings.length > 0 && (
        <ul className="findings">
          {waiting.findings.map((finding, index) => (
            <li key={`${finding.code}-${index}`}>
              <span className="code">{finding.code}</span>
              <span>{legible(finding.detail)}</span>
            </li>
          ))}
        </ul>
      )}

      {proposed !== null && proposed > 0 ? (
        <p className="proposal">
          If you approve, the policy computes
          <span className="amount">{rupees(proposed)}</span>
          <span className="caveat">
            Recomputed from fresh records when the refund runs. Nothing on this page sets it.
          </span>
        </p>
      ) : (
        <p className="no-proposal">
          No amount was proposed. Approving waives the soft rules named above; the refund stage
          works out any figure itself, from fresh records.
        </p>
      )}

      <div className="answer">
        <label htmlFor={noteId}>
          Note
          <input
            id={noteId}
            type="text"
            value={note}
            placeholder="what you checked"
            onChange={(event) => setNote(event.target.value)}
          />
        </label>
        <div className="buttons">
          {/* The only filled control on the page, and it carries the figure it
              is agreeing to. A bare "Approve" beside an amount somewhere else
              on the screen is how the wrong case gets approved. */}
          <button
            type="button"
            className="approve"
            disabled={busy || reviewer.trim() === ""}
            onClick={() => onAnswer(true, note)}
          >
            {proposed !== null && proposed > 0 ? `Approve ${rupees(proposed)}` : "Approve"}
          </button>
          <button
            type="button"
            className="refuse"
            disabled={busy || reviewer.trim() === ""}
            onClick={() => onAnswer(false, note)}
          >
            Refuse
          </button>
        </div>
      </div>
    </section>
  )
}

export function CaseSheet({
  waiting,
  reviewer,
  busy,
  leaving,
  onAnswer,
}: {
  waiting: Case
  reviewer: string
  busy: boolean
  leaving: boolean
  onAnswer: (approved: boolean, note: string) => void
}) {
  return (
    <article className="sheet" data-answered={leaving ? "true" : "false"}>
      <header>
        <h2>Ticket {waiting.ticket_id}</h2>
        <span className="who">
          {waiting.order_ref === null ? "no order named" : waiting.order_ref}, from{" "}
          {waiting.customer_ref}
        </span>
      </header>

      <div className="spread">
        <TheRecord waiting={waiting} />
        <WhyItStopped waiting={waiting} reviewer={reviewer} busy={busy} onAnswer={onAnswer} />
      </div>

      <div className="written">
        <section>
          <h3>What the customer wrote</h3>
          <p>{waiting.body}</p>
        </section>

        {/* Last, and labelled. Not hidden behind a click either: a reviewer
            who has to expand the model's claim to see it will approve without
            expanding it, and a claim nobody read is worse than one read with
            suspicion. */}
        <section className="unverified">
          <h3>Nobody checked this. {waiting.model_id ?? "The investigator"} wrote it.</h3>
          {waiting.summary === null || waiting.summary === "" ? (
            <p className="none">No summary was recorded.</p>
          ) : (
            <p>{waiting.summary}</p>
          )}
        </section>
      </div>
    </article>
  )
}

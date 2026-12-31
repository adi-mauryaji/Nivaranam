/**
 * The queue, and the one thing a person does to it.
 *
 * A reviewer answers as themselves, and since reviewer login that is a fact
 * rather than a hope: the name on the row is copied off the session by the
 * server. The box that used to ask for it -- and the line under it admitting
 * nothing checked it -- are both gone, along with the `sessionStorage` key
 * that remembered it. The one thing left to say about the signature is said
 * once, by the sign-in screen.
 *
 * An answered case leaves the list rather than the page reloading. The old
 * server-rendered desk did a POST-redirect-GET so a refresh could not
 * re-approve; here the answer is one request and the case is removed from what
 * is on screen, which is the same guarantee reached differently --
 * `approval_one_per_decision` is still the thing that actually enforces it.
 */
import { useCallback, useEffect, useState } from "react"

import { ApiError, api, type Case } from "../api.ts"
import { CaseSheet } from "./CaseSheet.tsx"

/** How long an answered sheet takes to fade. Matches `.sheet[data-answered]`. */
const LEAVING_MS = 240

type Notice = { text: string; bad: boolean }

export function Queue({ onSignedOut }: { onSignedOut: () => void }) {
  const [cases, setCases] = useState<Case[] | null>(null)
  const [failure, setFailure] = useState<string | null>(null)
  const [notice, setNotice] = useState<Notice | null>(null)
  const [busy, setBusy] = useState<number | null>(null)
  const [leaving, setLeaving] = useState<number | null>(null)

  const load = useCallback(async () => {
    try {
      setCases(await api.approvals())
      setFailure(null)
    } catch (error) {
      // A 12-hour session can run out between two cases. Dropping to the
      // login screen is the honest answer; "the queue could not be read"
      // would send a reviewer looking for a fault in the worker.
      if (error instanceof ApiError && error.status === 401) {
        onSignedOut()
        return
      }
      setFailure(error instanceof ApiError ? error.message : String(error))
    }
  }, [onSignedOut])

  useEffect(() => {
    void load()
  }, [load])

  async function answer(waiting: Case, approved: boolean, note: string) {
    setBusy(waiting.decision_id)
    try {
      const recorded = await api.answer(waiting.decision_id, approved, note)
      setNotice({
        // The name comes back from the server rather than being echoed from
        // this page, so what the notice claims was written is what was.
        text: `${approved ? "Approved" : "Refused"} ticket ${waiting.ticket_id}, recorded as ${recorded.reviewer}. The worker was woken and will look again.`,
        bad: false,
      })
      setLeaving(waiting.decision_id)
      window.setTimeout(() => {
        setCases((current) =>
          current === null ? null : current.filter((c) => c.decision_id !== waiting.decision_id),
        )
        setLeaving(null)
      }, LEAVING_MS)
    } catch (error) {
      // 409 means somebody else answered it while this page was open. Two
      // reviewers at once is ordinary, so the page reloads rather than
      // arguing: the case is gone because it has been dealt with.
      if (error instanceof ApiError && error.status === 401) {
        onSignedOut()
        return
      }
      const message = error instanceof ApiError ? error.message : String(error)
      setNotice({ text: message, bad: true })
      if (error instanceof ApiError && error.status === 409) void load()
    } finally {
      setBusy(null)
    }
  }

  if (failure !== null) {
    return (
      <>
        <div className="queue-head">
          <h1>The queue could not be read</h1>
        </div>
        <p className="notice bad" role="alert">
          {failure}
        </p>
      </>
    )
  }

  if (cases === null) {
    return (
      <div className="queue-head">
        <h1>Reading the queue</h1>
      </div>
    )
  }

  return (
    <>
      <div className="queue-head">
        <h1>
          {cases.length === 0
            ? "Nothing is waiting for a person"
            : `${cases.length} waiting for a person`}
        </h1>
        <p>
          Approving waives only the rules named on that case. Before any money moves the refund
          stage runs the whole policy again on fresh records, and a hard rule or a changed record
          voids the approval.
        </p>
      </div>

      {notice !== null && (
        <p className={notice.bad ? "notice bad" : "notice"} role="status">
          {notice.text}
        </p>
      )}

      {cases.length === 0 ? (
        <div className="empty">
          <h2>The queue is clear</h2>
          <p>
            Every ticket the policy could not settle on its own has been answered. Run{" "}
            <code>nivaranam run --once</code> to work whatever has arrived since, or import more
            orders.
          </p>
        </div>
      ) : (
        cases.map((waiting) => (
          <CaseSheet
            key={waiting.decision_id}
            waiting={waiting}
            // Still disabled while the sheet fades: the request has already
            // been answered, and a second click in that window would come
            // back a 409 about a case the reviewer can see has gone.
            busy={busy === waiting.decision_id || leaving === waiting.decision_id}
            leaving={leaving === waiting.decision_id}
            onAnswer={(approved, note) => void answer(waiting, approved, note)}
          />
        ))
      )}
    </>
  )
}

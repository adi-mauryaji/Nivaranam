/**
 * Paste a CSV table in. One table per paste, everything or nothing.
 *
 * Paste rather than upload: FastAPI needs `python-multipart` for any form
 * field at all, including a plain file input, and adding a dependency for one
 * box is a capability-registry decision rather than a convenience.
 * `nivaranam import FILE.csv` is the path for a real export.
 *
 * A refusal keeps the pasted text in the box. A seller who has to re-type
 * their paste will paste it somewhere else.
 */
import { useEffect, useState } from "react"

import { ApiError, api, type ImportReport, type Shape } from "../api.ts"

export function ImportOrders({ onSignedOut }: { onSignedOut: () => void }) {
  const [shapes, setShapes] = useState<Shape[]>([])
  const [pasted, setPasted] = useState("")
  const [report, setReport] = useState<ImportReport | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let live = true
    api.shapes().then(
      (loaded) => {
        if (live) setShapes(loaded.shapes)
      },
      () => undefined,
    )
    return () => {
      live = false
    }
  }, [])

  async function send() {
    if (pasted.trim() === "") return
    setBusy(true)
    setReport(null)
    setProblem(null)
    try {
      setReport(await api.importCsv(pasted))
      setPasted("")
    } catch (error) {
      // Same as the queue: an expired session is not a refused import.
      if (error instanceof ApiError && error.status === 401) {
        onSignedOut()
        return
      }
      setProblem(error instanceof ApiError ? error.message : String(error))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <div className="queue-head">
        <h1>Import orders from a CSV export</h1>
        <p>
          One table per paste. The header says which one, and a header matching none of the five is
          refused rather than guessed at. A bad row anywhere leaves the store exactly as it was.
        </p>
      </div>

      {report !== null && (
        <p className="notice" role="status">
          {report.files.map((file) => (
            <span key={file.shape}>
              Wrote {file.written} row{file.written === 1 ? "" : "s"} into {file.shape}.{" "}
            </span>
          ))}
          {report.unknown_orders.length > 0 && (
            <>
              <br />
              These rows name orders this store does not have:{" "}
              {report.unknown_orders.join(", ")}. Import the orders table too, or they will never
              be read.
            </>
          )}
        </p>
      )}

      {problem !== null && (
        <p className="notice bad" role="alert">
          {problem}
        </p>
      )}

      <div className="panel">
        <label htmlFor="csv" className="footnote">
          The table, header row first
        </label>
        <textarea
          id="csv"
          value={pasted}
          spellCheck={false}
          placeholder={"order_ref,customer_ref,placed_at,status\nORD-1001,cust-7,2026-12-20,delivered"}
          onChange={(event) => setPasted(event.target.value)}
        />
        <button type="button" className="send" disabled={busy} onClick={() => void send()}>
          {busy ? "Importing" : "Import"}
        </button>
      </div>

      <div className="panel">
        <h3 className="part">The five layouts it accepts</h3>
        <table className="layouts">
          <tbody>
            {shapes.map((shape) => (
              <tr key={shape.name}>
                <th scope="row">{shape.name}</th>
                <td>
                  <code>{shape.required.join(",")}</code>
                  {shape.optional.length > 0 && (
                    <span className="also">optional: {shape.optional.join(", ")}</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <p className="footnote">
          Amounts are whole paise, as integers: &#8377;499.00 is <code>49900</code>. A value with a
          decimal point is refused, because reading rupees as paise would be a hundredfold error in
          what the policy believes was captured.
        </p>
      </div>
    </>
  )
}

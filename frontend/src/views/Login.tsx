/**
 * The door.
 *
 * Built as a sheet, like a case, because that is what this desk is made of --
 * not a centred card floating on a gradient. Its left edge is the plain rule
 * rather than one of the three accents: the three mean "refuses money",
 * "asserted but unchecked" and "lets money move", and a door means none of
 * them.
 *
 * What the page says first is what signing in is for, in the one sentence that
 * is actually true of it: the answer a reviewer gives here is signed, and the
 * approval row carries that account. Before this existed the desk asked for a
 * name in a box and told the reviewer, correctly, that nothing checked it.
 *
 * The standing strip is absent here on purpose. It reports the profile, the
 * money mode and the ceilings, and those come from `GET /limits`, which now
 * needs a session -- an unauthenticated visitor learning that a store is in
 * `live` mode and exactly what it will pay without a person is reconnaissance
 * for free.
 */
import { useState } from "react"

import { ApiError, api, type SignedIn } from "../api.ts"

export function Login({ onSignedIn }: { onSignedIn: (who: SignedIn) => void }) {
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [failure, setFailure] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: React.FormEvent) {
    event.preventDefault()
    if (busy) return

    setBusy(true)
    setFailure(null)
    try {
      onSignedIn(await api.login(email.trim(), password))
    } catch (error) {
      // The server answers the same way for a wrong password and an address
      // with no account, so this says what it was told and does not try to
      // be more specific than the server was willing to be.
      setFailure(error instanceof ApiError ? error.message : String(error))
      setPassword("")
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="door">
      <h1>Sign in to answer cases</h1>
      <p className="door-why">
        Every answer recorded at this desk is signed by the account that gives it. The approval row
        names you, and the refund that follows is paid against it.
      </p>

      <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="email">
          Email
          <input
            id="email"
            type="email"
            value={email}
            autoComplete="username"
            autoFocus
            required
            onChange={(event) => setEmail(event.target.value)}
          />
        </label>

        <label htmlFor="password">
          Password
          <input
            id="password"
            type="password"
            value={password}
            autoComplete="current-password"
            required
            onChange={(event) => setPassword(event.target.value)}
          />
        </label>

        {failure !== null && (
          <p className="notice bad" role="alert">
            {failure}
          </p>
        )}

        <button type="submit" disabled={busy}>
          {busy ? "Checking" : "Sign in"}
        </button>
      </form>

      <p className="door-note">
        Accounts are made at the command line, by somebody with a shell on this machine:{" "}
        <code>nivaranam reviewer add &lt;email&gt;</code>. There is no sign-up here and no password
        reset by email — this process has three outward channels and does not want a fourth.
      </p>
    </div>
  )
}

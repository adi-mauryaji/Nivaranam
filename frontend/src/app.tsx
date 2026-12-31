/**
 * The shell: who is signed in, who is running, what the limits are, and which
 * view is open.
 *
 * The standing strip under the wordmark is not decoration. "Decides inside
 * limits it cannot raise" is the whole claim this project makes, and a desk
 * that makes it without naming a figure is a slogan -- so the ceiling the
 * policy was actually built with is printed where a reviewer can read it, and
 * so is the money mode, because a reviewer should never be unsure whether the
 * rupees on their screen are real ones.
 *
 * The first thing this asks is `GET /me`, because until that answers there is
 * no honest page to draw: a login screen shown to somebody already signed in
 * is a page telling them they are logged out. So the first paint is neither,
 * and it says which question it is waiting on.
 */
import { useCallback, useEffect, useState } from "react"

import { ApiError, api, type Limits, type SignedIn } from "./api.ts"
import { rupees } from "./format.ts"
import { handleLinkClick, useView } from "./route.ts"
import { ImportOrders } from "./views/ImportOrders.tsx"
import { Login } from "./views/Login.tsx"
import { Queue } from "./views/Queue.tsx"

function Standing({ limits }: { limits: Limits | null }) {
  if (limits === null) return null
  return (
    <ul className="standing">
      <li>
        profile <b>{limits.profile}</b>
      </li>
      <li>
        money <b>{limits.money_mode}</b>
      </li>
      <li>
        refunds alone up to <b>{rupees(limits.policy.auto_refund_ceiling_paise)}</b>
      </li>
      <li>
        unproven claims up to <b>{rupees(limits.policy.unprovable_ceiling_paise)}</b>
      </li>
      <li>
        policy <b>{limits.policy.version}</b>
      </li>
    </ul>
  )
}

/** Not yet known, nobody, or somebody. Three states, because two would lie. */
type Who = "asking" | null | SignedIn

export function App() {
  const view = useView()
  const [who, setWho] = useState<Who>("asking")
  const [limits, setLimits] = useState<Limits | null>(null)

  useEffect(() => {
    let live = true
    api.me().then(
      (found) => {
        if (live) setWho(found)
      },
      () => {
        // Any failure is treated as not signed in, including the process
        // being down: the login screen then says so when the form is sent,
        // which is better than a blank page that waits forever.
        if (live) setWho(null)
      },
    )
    return () => {
      live = false
    }
  }, [])

  useEffect(() => {
    if (who === "asking" || who === null) {
      setLimits(null)
      return
    }
    let live = true
    // A failure here is left silent on purpose: the strip is context, and a
    // reviewer who can see the queue should not be blocked from clearing it
    // because one read-only route did not answer.
    api.limits().then(
      (loaded) => {
        if (live) setLimits(loaded)
      },
      () => undefined,
    )
    return () => {
      live = false
    }
  }, [who])

  /** A session that ran out mid-shift lands here, same as never having one. */
  const signedOut = useCallback(() => setWho(null), [])

  async function signOut() {
    try {
      await api.logout()
    } catch (error) {
      // The cookie is the server's to clear and `POST /logout` is written so
      // it cannot refuse; if the process is simply gone, this page has no
      // session to show either way.
      if (!(error instanceof ApiError)) throw error
    }
    setWho(null)
  }

  if (who === "asking") {
    return (
      <div className="shell">
        <header>
          <div className="masthead">
            <p className="wordmark">Nivaranam</p>
          </div>
        </header>
        <main>
          <div className="queue-head">
            <h1>Checking who is signed in</h1>
          </div>
        </main>
      </div>
    )
  }

  if (who === null) {
    return (
      <div className="shell">
        <header>
          <div className="masthead">
            <p className="wordmark">Nivaranam</p>
          </div>
        </header>
        <main>
          <Login onSignedIn={setWho} />
        </main>
      </div>
    )
  }

  return (
    <div className="shell">
      <header>
        <div className="masthead">
          <p className="wordmark">Nivaranam</p>
          <nav aria-label="Desk">
            <a
              href="/desk"
              aria-current={view === "queue" ? "page" : undefined}
              onClick={(event) => handleLinkClick(event, "/desk")}
            >
              Approvals
            </a>
            <a
              href="/desk/import"
              aria-current={view === "import" ? "page" : undefined}
              onClick={(event) => handleLinkClick(event, "/desk/import")}
            >
              Import orders
            </a>
            {/* Named, not a silhouette. The point of the login is that the
                row says who, so the page says who. */}
            <span className="whoami">{who.display_name}</span>
            <button type="button" className="signout" onClick={() => void signOut()}>
              Sign out
            </button>
          </nav>
        </div>
        <Standing limits={limits} />
      </header>

      <main>
        {view === "import" ? (
          <ImportOrders onSignedOut={signedOut} />
        ) : (
          <Queue onSignedOut={signedOut} />
        )}
      </main>
    </div>
  )
}

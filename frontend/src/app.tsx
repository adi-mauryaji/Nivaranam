/**
 * The shell: who is running, what the limits are, and which view is open.
 *
 * The standing strip under the wordmark is not decoration. "Decides inside
 * limits it cannot raise" is the whole claim this project makes, and a desk
 * that makes it without naming a figure is a slogan -- so the ceiling the
 * policy was actually built with is printed where a reviewer can read it, and
 * so is the money mode, because a reviewer should never be unsure whether the
 * rupees on their screen are real ones.
 */
import { useEffect, useState } from "react"

import { api, type Limits } from "./api.ts"
import { rupees } from "./format.ts"
import { handleLinkClick, useView } from "./route.ts"
import { ImportOrders } from "./views/ImportOrders.tsx"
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

export function App() {
  const view = useView()
  const [limits, setLimits] = useState<Limits | null>(null)

  useEffect(() => {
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
  }, [])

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
          </nav>
        </div>
        <Standing limits={limits} />
      </header>

      <main>{view === "import" ? <ImportOrders /> : <Queue />}</main>
    </div>
  )
}

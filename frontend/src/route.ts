/**
 * Two addresses, no router.
 *
 * `/desk` and `/desk/import` are the whole of it, and the server hands out the
 * same file at both, so a reviewer can reload or bookmark either. A routing
 * library for two paths would be a dependency the capability registry has to
 * carry forever; this is the part of one that is actually needed.
 *
 * A plain click is handled here and anything else -- middle click, ctrl, cmd,
 * shift -- is left to the browser, because opening the desk in a second tab is
 * a reasonable thing to want and intercepting it would break it.
 */
import { useEffect, useState } from "react"

import type { MouseEvent } from "react"

export type View = "queue" | "import"

export function viewOf(pathname: string): View {
  return pathname.startsWith("/desk/import") ? "import" : "queue"
}

export function go(to: string): void {
  window.history.pushState({}, "", to)
  // `pushState` does not fire `popstate`, so the one listener below would
  // never hear about a navigation the page itself made.
  window.dispatchEvent(new PopStateEvent("popstate"))
}

export function useView(): View {
  const [view, setView] = useState(() => viewOf(window.location.pathname))

  useEffect(() => {
    const onPop = () => setView(viewOf(window.location.pathname))
    window.addEventListener("popstate", onPop)
    return () => window.removeEventListener("popstate", onPop)
  }, [])

  return view
}

export function handleLinkClick(event: MouseEvent<HTMLAnchorElement>, to: string): void {
  if (event.defaultPrevented) return
  if (event.button !== 0) return
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  event.preventDefault()
  go(to)
}

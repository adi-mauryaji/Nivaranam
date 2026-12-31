import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

/**
 * The build writes into the Python package, not into `frontend/dist`.
 *
 * Nivaranam is one process: FastAPI serves the API and the UI from the same
 * port, which is what lets the whole thing run on a laptop with one command.
 * Putting the built files inside `nivaranam/web/static` keeps them part of the
 * package that serves them, so there is no second path to configure and no
 * second server to start.
 *
 * `emptyOutDir` is set because the directory is outside this project root, and
 * Vite otherwise warns and leaves stale files behind -- stale hashed assets in
 * a static directory are served forever by a browser that cached the old
 * index.
 *
 * The dev server proxies everything the API owns back to `nivaranam serve`, so
 * `npm run dev` gives hot reload against the real database rather than a mock.
 * The list below is every path the client sends to, and it has to stay that:
 * `/limits` and `/imports` were added to `api.ts` and not to this list, so
 * `npm run dev` had been serving a desk whose profile strip never loaded and
 * whose import page could not reach the server. Nothing failed in CI, because
 * CI builds and never runs the dev server.
 */
const API = "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../nivaranam/web/static",
    emptyOutDir: true,
  },
  server: {
    proxy: Object.fromEntries(
      [
        "/approvals",
        "/tickets",
        "/health",
        "/limits",
        "/imports",
        "/login",
        "/logout",
        "/me",
      ].map((path) => [
        path,
        { target: API, changeOrigin: true },
      ]),
    ),
  },
});

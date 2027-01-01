import { defineConfig } from "vite";

/**
 * The second build: the three showcase pages.
 *
 * Separate from `vite.config.ts` because they are a separate application,
 * served by a separate FastAPI app (`nivaranam/storefront/web.py`) from a
 * separate static directory. Folding them into the desk's build would put the
 * showcase's assets inside `nivaranam/web/static`, which is the package that
 * holds the evidence -- and the whole point of the showcase's own store and
 * its own mount is that the two do not share anything they do not have to.
 *
 * No React and no plugin: these pages are HTML, one stylesheet and three
 * small modules. Vite is here for the module graph, the CSS and the hashed
 * filenames, nothing more.
 *
 * `emptyOutDir` for the same reason the desk sets it: the directory is
 * outside this root, so Vite would otherwise warn and leave stale hashed
 * assets that a cached browser goes on fetching forever.
 *
 * The dev server proxies the shop's API back to `nivaranam showcase`, so
 * `npm run dev:showcase` reloads against the real database and real Razorpay
 * test mode rather than a mock. Every path the three pages send to is listed;
 * a path added to a page and not to this list is a page that works when built
 * and not in development, which is a bug nobody sees in CI.
 */
const SHOWCASE = "http://127.0.0.1:8000";

export default defineConfig({
  root: "showcase",
  base: "./",
  build: {
    outDir: "../../nivaranam/storefront/static",
    emptyOutDir: true,
    rollupOptions: {
      input: {
        hall: "showcase/index.html",
        shop: "showcase/shop.html",
        flow: "showcase/flow.html",
      },
    },
  },
  server: {
    proxy: Object.fromEntries(
      ["/api", "/showcase/api", "/health"].map((path) => [
        path,
        { target: SHOWCASE, changeOrigin: true },
      ]),
    ),
  },
});

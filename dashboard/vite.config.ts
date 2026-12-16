import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

/**
 * The dev server proxies /api to the CASE workflow API, so the browser sees a
 * single origin (no CORS, no cookie/header differences). Point VITE_API_BASE at
 * another origin when the API lives elsewhere.
 */
const apiProxy = {
  "/api": {
    // One unified FastAPI app: auth, workflow, AI and audit all live under /api.
    target: process.env.VITE_API_PROXY ?? "http://127.0.0.1:8000",
    // Keep the browser's Host. The API does not use virtual hosts, and the
    // same-origin check on cookie mutations compares Origin with Host, so a
    // dev server on any port stays same-origin instead of returning 403.
    changeOrigin: false,
  },
};

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5174,
    proxy: apiProxy,
    // Tailscale serve and reverse proxies reach Vite with the public host name
    // in the Host header. Accept it instead of Vite's localhost-only default.
    allowedHosts: true,
  },
  // `npm run preview` serves the built bundle; the same proxy keeps /api on one
  // origin, so a production-style run needs no CORS entry and no VITE_API_BASE.
  preview: {
    port: 4174,
    proxy: apiProxy,
    allowedHosts: true,
  },
});

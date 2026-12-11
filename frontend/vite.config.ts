import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

// The FastAPI dashboard (factory/dashboard/app.py) serves the build from /static/.
// `npm run dev` proxies the API to a running `factory dashboard`; the dashboard only
// answers a loopback Host and same-site Origin, so the proxy rewrites both.
// Its port comes from FACTORY_DASHBOARD_PORT in the repo-root .env (default 8765).
export default defineConfig(({ command, mode }) => {
  const env = loadEnv(mode, "..", "FACTORY_DASHBOARD_");
  const api = `http://127.0.0.1:${env.FACTORY_DASHBOARD_PORT || "8765"}`;
  const proxy = { target: api, changeOrigin: true, headers: { origin: api } };
  return {
    plugins: [react()],
    base: command === "build" ? "/static/" : "/", // dev serves the app at / so the routes match
    build: { outDir: "../factory/dashboard/static", emptyOutDir: true },
    server: { proxy: { "/api": proxy, "/screenshots": proxy } },
  };
});

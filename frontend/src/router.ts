// URL scheme kept from the plain-HTML pages: `/?run=<id>#live|#result|#new|#models` and
// `/report?run=<id>&compare=a,b`. No router dependency: history API + popstate.
import { useEffect, useState } from "react";

export type Page = "live" | "result" | "new" | "models" | "report";
export interface Route { page: Page; run: string | null; compare: string[] }

function read(): Route {
  const params = new URLSearchParams(location.search);
  const hash = location.hash.slice(1);
  const page: Page = location.pathname.startsWith("/report") ? "report"
    : hash === "new" || hash === "models" || hash === "result" ? hash : "live";
  return { page, run: params.get("run"), compare: (params.get("compare") ?? "").split(",").filter(Boolean) };
}

export function navigate(url: string, replace = false): void {
  history[replace ? "replaceState" : "pushState"](null, "", url);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

export function pageUrl(page: Page, run: string | null, compare: string[] = []): string {
  const p = new URLSearchParams();
  if (run) p.set("run", run);
  if (compare.length) p.set("compare", compare.join(","));
  const q = p.toString() ? `?${p}` : "";
  return page === "report" ? `/report${q}` : `/${q}#${page}`;
}

export function useRoute(): Route {
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const on = () => setRoute(read());
    window.addEventListener("popstate", on);
    window.addEventListener("hashchange", on);
    return () => {
      window.removeEventListener("popstate", on);
      window.removeEventListener("hashchange", on);
    };
  }, []);
  return route;
}

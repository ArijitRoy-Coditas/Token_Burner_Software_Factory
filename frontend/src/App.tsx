import { useCallback, useEffect, useState } from "react";
import { getJSON } from "./api";
import { usePoll } from "./hooks";
import { navigate, pageUrl, useRoute, type Page } from "./router";
import type { RunsResponse } from "./types";
import { Sidebar } from "./Sidebar";
import { LiveView } from "./views/LiveView";
import { NewRunView } from "./views/NewRunView";
import { ModelsView } from "./views/ModelsView";
import { ReportView } from "./views/ReportView";
import { ResultView } from "./views/ResultView";

const TITLES: Record<Page, string> = { live: "Live view", result: "Result", new: "New run", models: "Models", report: "Run report" };

export function App() {
  const route = useRoute();
  const [runs, setRuns] = useState<RunsResponse | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [subtitle, setSubtitle] = useState("");

  const closeDrawer = useCallback(() => setDrawerOpen(false), []);
  const refreshRuns = useCallback(() => getJSON<RunsResponse>("/api/runs").then(setRuns).catch(() => {}), []);
  usePoll(refreshRuns, 10_000, []);

  const run = route.run ?? runs?.default ?? null;
  useEffect(() => setSubtitle(""), [route.page, run]);
  useEffect(() => { document.title = `${TITLES[route.page]} · Factory`; }, [route.page]);

  const selectRun = (id: string) => navigate(pageUrl(route.page === "report" || route.page === "result" ? route.page : "live", id));
  const started = (id: string) => { navigate(pageUrl("live", id)); void refreshRuns(); };

  let view;
  if (route.page === "new") view = <NewRunView onStarted={started} />;
  else if (route.page === "models") view = <ModelsView />;
  else if (route.page === "result") view = <ResultView key={run ?? ""} run={run} onTitle={setSubtitle} />;
  else if (route.page === "report") view = <ReportView key={run ?? ""} run={run} compare={route.compare} runs={runs?.runs ?? []} onTitle={setSubtitle} />;
  else view = <LiveView key={run ?? ""} run={run} hasRuns={!!runs?.runs.length} onTitle={setSubtitle} />;

  return (
    <div className={`app ${drawerOpen ? "drawer-open" : ""}`}>
      <Sidebar page={route.page} run={run} runs={runs} onSelectRun={selectRun} onClose={closeDrawer} />
      <div className="backdrop" onClick={closeDrawer} />
      <div className="main-col">
        <header className="topbar">
          <button className="hamburger" aria-label="Open menu" aria-expanded={drawerOpen} onClick={() => setDrawerOpen(true)}>
            <span />
          </button>
          <h1>{TITLES[route.page]}</h1>
          {subtitle && <span className="topbar-sub">{subtitle}</span>}
        </header>
        <main>{view}</main>
      </div>
    </div>
  );
}

import { useEffect } from "react";
import { pageUrl, type Page } from "./router";
import type { RunsResponse } from "./types";
import { ENDED } from "./format";
import { Badge, Link } from "./ui";

const NAV: { page: Page; label: string; icon: string }[] = [
  { page: "live", label: "Live view", icon: "◉" },
  { page: "result", label: "Result", icon: "✓" },
  { page: "new", label: "New run", icon: "+" },
  { page: "report", label: "Run report", icon: "▤" },
  { page: "models", label: "Models", icon: "⚙" },
];

export function Sidebar({ page, run, runs, onSelectRun, onClose }: {
  page: Page; run: string | null; runs: RunsResponse | null;
  onSelectRun: (id: string) => void; onClose: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <aside className="sidebar" aria-label="Menu">
      <div className="brand">
        <span className="brand-mark" aria-hidden>F</span>
        <span>Factory</span>
        <button className="sidebar-close" aria-label="Close menu" onClick={onClose}>✕</button>
      </div>
      <nav className="nav">
        {NAV.map((item) => (
          <Link key={item.page} href={pageUrl(item.page, ["live", "report", "result"].includes(item.page) ? run : null)}
                className={`nav-item ${page === item.page ? "active" : ""}`} onClick={onClose}>
            <span className="nav-icon" aria-hidden>{item.icon}</span>{item.label}
          </Link>
        ))}
      </nav>
      <h3 className="sidebar-heading">Runs</h3>
      <div className="run-list">
        {!runs && <p className="sidebar-empty">loading…</p>}
        {runs && !runs.runs.length && <p className="sidebar-empty">No runs yet. Start one with New run.</p>}
        {runs?.runs.map((r) => (
          <button key={r.run_id} className={`run-item ${r.run_id === run ? "current" : ""}`}
                  onClick={() => { onClose(); onSelectRun(r.run_id); }}>
            <span className="run-id">{r.run_id}</span>
            <span className="run-meta">
              <Badge status={ENDED.includes(r.phase) ? r.phase : "running"} label={r.phase} />
              {new Date(r.started_at).toLocaleString()}
            </span>
          </button>
        ))}
      </div>
    </aside>
  );
}

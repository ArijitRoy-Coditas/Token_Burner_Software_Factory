import { useState } from "react";
import { getJSON } from "../api";
import { usePoll } from "../hooks";
import { navigate, pageUrl } from "../router";
import { clock, fmtDur, money, n } from "../format";
import type { CompareRow, ReportResponse, RunReport, RunSummary } from "../types";
import { Badge, Card, Empty, ErrorText, Link, Stat } from "../ui";

export function ReportView({ run, compare, runs, onTitle }: {
  run: string | null; compare: string[]; runs: RunSummary[]; onTitle: (t: string) => void;
}) {
  const [data, setData] = useState<ReportResponse | null>(null);
  const [err, setErr] = useState("");
  const [picked, setPicked] = useState<string[]>(compare);

  const load = async () => {
    const p = new URLSearchParams();
    if (run) p.set("run", run);
    if (compare.length) p.set("compare", compare.join(","));
    try {
      const d = await getJSON<ReportResponse>(`/api/report?${p}`);
      setData(d); setErr("");
      onTitle(`${d.report.run_id} · team ${d.report.team} · ${d.report.phase.replace(/_/g, " ")}`);
    } catch (e) { setErr((e as Error).message); }
  };
  usePoll(load, 5000, [run, compare.join(",")]);

  if (!data) return err ? <ErrorText text={err} /> : <p className="loading">Loading report…</p>;
  const rep = data.report;
  const runCompare = () => navigate(pageUrl("report", rep.run_id, picked.filter((id) => id !== rep.run_id)), true);

  return (
    <div className="grid">
      <ErrorText text={err} />
      <div className="wide report-actions">
        <Link href={pageUrl("live", rep.run_id)} className="btn btn-ghost">← Live view</Link>
      </div>
      <Totals rep={rep} />
      <Card wide title="Where did it go">
        <div className="where">
          <WhereList title="Slowest stations" empty="No stations yet."
                     items={rep.where.slowest_stations.map((s) => [s.station, fmtDur(s.duration_s)])} />
          <WhereList title="Most token-heavy roles" empty="No model calls yet."
                     items={rep.where.heaviest_roles.map((r) => [r.role, `${n(r.tokens)} tokens`])} />
          <WhereList title="Tasks with more than 2 builder runs" empty="None."
                     items={rep.where.long_tasks.map((t) => [`${t.id} ${t.title}`, `${t.builder_runs} runs (${t.status})`])} />
        </div>
      </Card>
      <Stations rep={rep} />
      <Roles rep={rep} />
      <Loops rep={rep} />
      <Card wide title="Compare runs">
        <div className="chips">
          {runs.map((r) => (
            <label key={r.run_id} className="chip-check">
              <input type="checkbox" checked={r.run_id === rep.run_id || picked.includes(r.run_id)} disabled={r.run_id === rep.run_id}
                     onChange={(e) => setPicked((p) => (e.target.checked ? [...p, r.run_id] : p.filter((x) => x !== r.run_id)))} />
              <span className="mono">{r.run_id}</span> <Badge status={r.phase} />
            </label>
          ))}
        </div>
        <div className="form-actions"><button className="btn btn-primary" onClick={runCompare}>Compare selected</button></div>
        {data.compare.length > 0 && <CompareTable rows={data.compare} />}
      </Card>
    </div>
  );
}

function Totals({ rep }: { rep: RunReport }) {
  const t = rep.totals;
  return (
    <div className="stats wide">
      <Stat label="Tokens" value={n(t.tokens_in + t.tokens_out)} hint={`${n(t.tokens_in)} in · ${n(t.tokens_out)} out`} />
      <Stat label="Cost" value={money(t.cost_usd)} />
      <Stat label="Model calls" value={n(t.model_calls)} />
      <Stat label="Wall time" value={fmtDur(t.wall_s)} />
      <Stat label="Active time" value={fmtDur(t.active_s)} hint="excludes time stopped" />
      <Stat label="Commits" value={t.commits} />
      <Stat label="Tests" value={`${t.tests_passing} / ${t.tests_total}`} hint={`${t.tests_baseline} at baseline`}
            progress={t.tests_total ? t.tests_passing / t.tests_total : 0} />
      <Stat label="Hidden tests" value={`${t.hidden_passing} / ${t.hidden_total}`}
            progress={t.hidden_total ? t.hidden_passing / t.hidden_total : 0} />
    </div>
  );
}

function WhereList({ title, items, empty }: { title: string; items: [string, string][]; empty: string }) {
  return (
    <div className="where-col">
      <b>{title}</b>
      {items.length ? (
        <ol>{items.map(([k, v], i) => <li key={i}><span>{k}</span><span className="muted">{v}</span></li>)}</ol>
      ) : <Empty>{empty}</Empty>}
    </div>
  );
}

function Stations({ rep }: { rep: RunReport }) {
  const longest = Math.max(1, ...rep.stations.map((s) => s.duration_s));
  return (
    <Card wide title="Stations">
      {rep.stations.length ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>station</th><th>start</th><th>end</th><th className="num">duration</th><th className="bar-col" />
              <th className="num">model calls</th><th className="num">tokens in</th><th className="num">tokens out</th><th className="num">cost</th></tr></thead>
            <tbody>
              {rep.stations.map((s, i) => (
                <tr key={i}>
                  <td>{s.station.replace(/_/g, " ")}</td><td>{clock(s.start)}</td><td>{clock(s.end)}</td>
                  <td className="num">{fmtDur(s.duration_s)}</td>
                  <td className="bar-col"><div className="bar"><span style={{ width: `${(100 * s.duration_s / longest).toFixed(1)}%` }} /></div></td>
                  <td className="num">{n(s.model_calls)}</td><td className="num">{n(s.tokens_in)}</td>
                  <td className="num">{n(s.tokens_out)}</td><td className="num">{money(s.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <Empty>No stations yet.</Empty>}
    </Card>
  );
}

function Roles({ rep }: { rep: RunReport }) {
  return (
    <Card wide title="Roles">
      {rep.roles.length ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>role</th><th className="num">model calls</th><th className="num">tokens in</th><th className="num">tokens out</th>
              <th className="num">cost</th><th className="num">retries</th><th className="num">fallbacks</th><th className="num">tool calls</th><th className="num">tool denials</th></tr></thead>
            <tbody>
              {rep.roles.map((x) => (
                <tr key={x.role}>
                  <td>{x.role}</td><td className="num">{n(x.model_calls)}</td><td className="num">{n(x.tokens_in)}</td>
                  <td className="num">{n(x.tokens_out)}</td><td className="num">{money(x.cost_usd)}</td><td className="num">{x.retries}</td>
                  <td className="num">{x.fallbacks}</td><td className="num">{x.tool_calls}</td><td className="num">{x.tool_denials}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <Empty>No model calls yet.</Empty>}
    </Card>
  );
}

function Loops({ rep }: { rep: RunReport }) {
  const L = rep.loops;
  const counts: [string, number][] = [["final-gate cycles", L.final_gate_cycles], ["CI cycles", L.ci_fix_cycles], ["retries", L.retries],
    ["fallbacks", L.fallbacks], ["tool denials", L.tool_denials], ["questions", L.questions]];
  return (
    <Card wide title="Loops">
      <div className="pills">{counts.map(([k, v]) => <span key={k} className="pill"><b>{v}</b> {k}</span>)}</div>
      {L.tasks.length ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>task</th><th>title</th><th>status</th><th className="num">builder runs</th><th className="num">review rounds</th></tr></thead>
            <tbody>
              {L.tasks.map((t) => (
                <tr key={t.id}><td className="mono">{t.id}</td><td>{t.title}</td><td><Badge status={t.status} /></td>
                  <td className="num">{t.builder_runs}</td><td className="num">{t.review_rounds}</td></tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <Empty>No plan yet.</Empty>}
    </Card>
  );
}

const COLS: [string, (r: CompareRow) => string | number][] = [
  ["run", (r) => r.run_id], ["outcome", (r) => r.phase], ["tasks", (r) => `${r.tasks_merged}/${r.tasks_total}`],
  ["builder runs", (r) => r.builder_runs], ["review rounds", (r) => r.review_rounds], ["fg cycles", (r) => r.final_gate_cycles],
  ["retries", (r) => r.retries], ["fallbacks", (r) => r.fallbacks], ["denials", (r) => r.tool_denials], ["calls", (r) => r.model_calls],
  ["tokens in", (r) => n(r.tokens_in)], ["tokens out", (r) => n(r.tokens_out)], ["cost", (r) => money(r.cost_usd)],
  ["wall", (r) => fmtDur(r.wall_s)], ["commits", (r) => r.commits], ["tests", (r) => `${r.tests_passing}/${r.tests_total}`],
];

function CompareTable({ rows }: { rows: CompareRow[] }) {
  return (
    <div className="table-wrap">
      <table>
        <thead><tr>{COLS.map(([h]) => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>{rows.map((r) => <tr key={r.run_id}>{COLS.map(([h, f]) => <td key={h} className={h === "run" ? "mono" : ""}>{f(r)}</td>)}</tr>)}</tbody>
      </table>
    </div>
  );
}

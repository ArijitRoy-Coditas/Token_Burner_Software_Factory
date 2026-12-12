import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { getJSON, getText, postJSON, withRun } from "../api";
import { usePoll } from "../hooks";
import { navigate, pageUrl } from "../router";
import { ENDED, fmtDur, money, n } from "../format";
import type { BugBook, EventsPage, FactoryEvent, Launch, QAReport, Question, RunState, RunTicket, TaskDetail } from "../types";
import { Badge, Card, CopyButton, Empty, ErrorText, Link, Stat, copyText, useFlash } from "../ui";
import { AgentActivity } from "./AgentActivity";

const PHASES = ["preflight", "intake", "mapping", "analysing", "planning", "building", "final_gate", "shipping", "ci_wait", "done"];
const POLL_MS = 3000;
const KEEP_EVENTS = 50;
const FINISHED = ["done", "partial", "failed"]; // a run in these phases cannot be resumed (SPEC §23.14)

export function LiveView({ run, hasRuns, onTitle }: { run: string | null; hasRuns: boolean; onTitle: (t: string) => void }) {
  const [state, setState] = useState<RunState | null>(null);
  const [status, setStatus] = useState("");
  const [events, setEvents] = useState<FactoryEvent[]>([]);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [shots, setShots] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [resuming, setResuming] = useState(false); // a Resume launch is starting; the run is not live yet
  const [resumeError, setResumeError] = useState("");
  const [selectedTask, setSelectedTask] = useState<string | null>(null);
  useEffect(() => setSelectedTask(null), [run]);
  const after = useRef(0);
  const alive = useRef(true);
  useEffect(() => () => { alive.current = false; }, []);

  const poll = async () => {
    if (!run) return;
    try {
      const [s, st, ev, qs, sh] = await Promise.all([
        getJSON<RunState>(withRun("/api/state", run)), getText(withRun("/api/status", run)),
        getJSON<EventsPage>(withRun("/api/events", run, { after: after.current })),
        getJSON<Question[]>(withRun("/api/questions", run)), getJSON<string[]>(withRun("/api/screenshots", run))]);
      if (after.current === 0 && ev.total > KEEP_EVENTS) { // first load: start at the last 50
        after.current = ev.total - KEEP_EVENTS;
        return poll();
      }
      after.current = ev.next;
      setState(s); setStatus(st); setQuestions(qs); setShots(sh); setError("");
      if (s.live) setResuming(false);
      if (ev.events.length) setEvents((old) => old.concat(ev.events).slice(-KEEP_EVENTS));
      onTitle(`${s.run_id} · ${s.phase.replace(/_/g, " ")}`);
    } catch (e) {
      setError(`dashboard: ${(e as Error).message}`);
    }
  };
  usePoll(poll, POLL_MS, [run]);

  if (!run) {
    return (
      <div className="hero">
        <h2>No run selected</h2>
        <p>{hasRuns ? "Pick a run from the menu, or start a new one." : "Start your first run: paste a ticket and point it at a repo."}</p>
        <Link href={pageUrl("new", null)} className="btn btn-primary">Start a new run</Link>
      </div>
    );
  }
  if (!state) return error ? <ErrorText text={error} /> : <p className="loading">Loading run…</p>;

  const stop = async () => {
    if (!confirm(`Stop run ${run} after the current job? It can be resumed later.`)) return;
    try { await postJSON("/api/stop", { run }); void poll(); } catch (e) { alert((e as Error).message); }
  };
  const resumeRun = async () => {
    if (resuming) return;
    setResuming(true); setResumeError("");
    try {
      const { launch_id } = await postJSON<{ launch_id: string }>("/api/resume", { run });
      while (alive.current) { // until `factory run --resume` has taken the run, or exited
        const l = await getJSON<Launch>(`/api/launch/${launch_id}`);
        if (l.status === "started") break;
        if (l.status === "exited") {
          setResuming(false);
          setResumeError(`factory run --resume exited (code ${l.returncode}):\n${l.log_tail}`);
          break;
        }
        await new Promise((r) => setTimeout(r, 1000));
      }
      void poll();
    } catch (e) {
      setResuming(false); setResumeError(`resume: ${(e as Error).message}`);
    }
  };
  const recheckRun = async () => {
    if (resuming) return;
    if (!confirm(`Re-check run ${run}? Only the final checks and QA run again on its existing code, with a fresh budget.`)) return;
    setResuming(true); setResumeError("");
    try {
      const { launch_id } = await postJSON<{ launch_id: string }>("/api/recheck", { run });
      while (alive.current) {
        const l = await getJSON<Launch>(`/api/launch/${launch_id}`);
        if (l.status === "started") break;
        if (l.status === "exited") {
          setResuming(false);
          setResumeError(`factory recheck exited (code ${l.returncode}):\n${l.log_tail}`);
          break;
        }
        await new Promise((r) => setTimeout(r, 1000));
      }
      void poll();
    } catch (e) {
      setResuming(false); setResumeError(`re-check: ${(e as Error).message}`);
    }
  };
  const runAgain = async () => {
    if (resuming) return;
    if (!confirm(`Start a new run with the same ticket and repo as ${run}? This run stays as it is.`)) return;
    setResuming(true); setResumeError("");
    try {
      const { launch_id } = await postJSON<{ launch_id: string }>("/api/rerun", { run });
      while (alive.current) { // until the new `factory run` has its run id, or exited
        const l = await getJSON<Launch>(`/api/launch/${launch_id}`);
        if (l.status === "started" && l.run_id) { navigate(pageUrl("live", l.run_id)); return; }
        if (l.status === "exited") {
          setResuming(false);
          setResumeError(`factory run exited (code ${l.returncode}):\n${l.log_tail}`);
          return;
        }
        await new Promise((r) => setTimeout(r, 1000));
      }
    } catch (e) {
      setResuming(false); setResumeError(`run again: ${(e as Error).message}`);
    }
  };
  const recheckable = !state.live && ["failed", "partial"].includes(state.phase) && state.tasks.length > 0
    && state.tasks.every((t) => ["merged", "failed", "skipped"].includes(t.status));
  const ended = ENDED.includes(state.phase);
  const finished = FINISHED.includes(state.phase);
  const liveMsg = state.live ? "running" : resuming ? (finished ? "starting…" : "resuming…") : finished ? "" : "not running (stopped or killed)";
  const elapsed = ((ended ? Date.parse(state.updated_at) : Date.now()) - Date.parse(state.started_at)) / 1000;
  const resume = `factory run --resume ${state.run_id}`;

  return (
    <div className="grid">
      <Card wide title="Pipeline" actions={
        <>
          {liveMsg && <span className={state.live ? "live-dot muted small" : "muted small"}>{liveMsg}</span>}
          {!state.live && !finished && <button className="btn btn-primary" disabled={resuming} onClick={resumeRun}>Resume</button>}
          {!state.live && state.phase === "failed" && (
            <button className="btn btn-primary" disabled={resuming} onClick={runAgain}
                    title="A failed run cannot be resumed: start a new run with the same ticket and repo">Run again</button>
          )}
          {recheckable && <button className="btn btn-primary" disabled={resuming} onClick={recheckRun}
                                  title="Run the final checks and QA again on the existing code, with a fresh budget">Re-check</button>}
          {state.live && <button className="btn btn-danger" onClick={stop}>Stop (graceful)</button>}
        </>
      }>
        <PhaseStepper phase={state.phase} />
        <div className="pipeline-foot">
          {!finished && <div className="cmd-line"><span className="muted">Resume</span><code>{resume}</code><CopyButton text={resume} /></div>}
          <span className={state.stuck_on ? "warn-text" : "muted"}>stuck on: {state.stuck_on || "nothing"}</span>
          {state.budget_note && <span className="muted small">budget: {state.budget_note}</span>}
          {(state.rechecks ?? 0) > 0 && <span className="muted small">re-checked {state.rechecks}×</span>}
        </div>
        <ErrorText text={resumeError} />
        <ErrorText text={error} />
      </Card>

      <div className="stats wide">
        <Stat label="Tests" value={`${state.tests.passing} / ${state.tests.total}`}
              progress={state.tests.total ? state.tests.passing / state.tests.total : 0}
              hint={`${state.tests.baseline_passing} at baseline`} />
        <Stat label="Hidden tests" value={`${state.hidden.passing} / ${state.hidden.total}`}
              progress={state.hidden.total ? state.hidden.passing / state.hidden.total : 0} />
        <Stat label="Commits" value={state.commits} />
        <Stat label="Tokens" value={n(state.tokens.in + state.tokens.out)} hint={`${n(state.tokens.in)} in · ${n(state.tokens.out)} out`} />
        <Stat label="Cost" value={money(state.cost_usd)} />
        <Stat label="Elapsed" value={fmtDur(elapsed)} hint={ended ? "finished" : "running"} />
        <Stat label="Final-gate cycles" value={state.final_gate_cycles} />
        <Stat label="Open questions" value={state.open_questions.length} />
      </div>

      <TicketCard run={run} />

      <Card title="Latest status" actions={<span className="muted small">tester: {state.tester.status} · {state.tester.files} file(s) · {state.tester.ui_checks} UI check(s)</span>}>
        <pre className="status">{status || "(no status report yet)"}</pre>
      </Card>

      <Card title={<>Questions {questions.length > 0 && <span className="count">{questions.length}</span>}</>}>
        {questions.length ? questions.map((q) => <QuestionCard key={q.id} q={q} run={run} onAnswered={poll} />)
          : <Empty>No open questions.</Empty>}
      </Card>

      <QACard run={run} />

      <BugsCard run={run} onTask={(id) => setSelectedTask(id)} />

      <Card wide title="Tasks" actions={<span className="muted small">click a task for its details</span>}>
        <TaskTable state={state} selected={selectedTask} onSelect={(id) => setSelectedTask(id === selectedTask ? null : id)} />
      </Card>

      {selectedTask && <TaskDetailCard run={run} id={selectedTask} live={state.live}
                                       onClose={() => setSelectedTask(null)} />}

      <AgentActivity run={run} live={state.live} />

      <EventsCard run={run} events={events} />

      <Card wide title="Screenshots">
        {shots.length ? (
          <div className="thumbs">
            {shots.map((name) => {
              const src = withRun(`/screenshots/${encodeURIComponent(name)}`, run);
              return <a key={name} href={src} target="_blank" rel="noreferrer"><img src={src} alt={name} title={name} /></a>;
            })}
          </div>
        ) : <Empty>None yet.</Empty>}
      </Card>
    </div>
  );
}

function PhaseStepper({ phase }: { phase: string }) {
  const idx = PHASES.indexOf(phase);
  return (
    <>
      {(phase === "failed" || phase === "stopped") && <p className="phase-banner"><Badge status={phase} /> the run {phase} during or after the last highlighted step</p>}
      <ol className="stepper">
        {PHASES.map((p, i) => {
          const cls = p === phase ? "current" : idx > i || phase === "done" ? "done" : "";
          return <li key={p} className={cls}><span className="dot" />{p.replace(/_/g, " ")}</li>;
        })}
      </ol>
    </>
  );
}

function TaskTable({ state, selected, onSelect }: { state: RunState; selected: string | null; onSelect: (id: string) => void }) {
  if (!state.tasks.length) return <Empty>No plan yet.</Empty>;
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>id</th><th>title</th><th>status</th><th>why</th><th className="num">builder runs</th><th className="num">review rounds</th><th>commit</th></tr></thead>
        <tbody>
          {state.tasks.map((t) => (
            <tr key={t.id} onClick={() => onSelect(t.id)} title="Show what this task did"
                className={`row-click ${state.current_task === t.id ? "row-current" : ""} ${selected === t.id ? "row-selected" : ""}`}>
              <td className="mono">{t.id}</td>
              <td>{t.title}</td>
              <td><Badge status={t.status} />{state.current_task === t.id && <span className="now">now</span>}</td>
              <td className={`why ${t.status === "failed" ? "error-text" : "muted"}`}>{t.reason || ""}</td>
              <td className="num">{t.builder_runs}</td>
              <td className="num">{t.review_rounds}</td>
              <td className="mono">{(t.commit || "").slice(0, 10)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** One task's story: what it was asked to do, each builder run and its gate, reviews, changes. */
function TaskDetailCard({ run, id, live, onClose }: { run: string; id: string; live: boolean; onClose: () => void }) {
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [error, setError] = useState("");
  usePoll(async () => {
    try { setDetail(await getJSON<TaskDetail>(withRun("/api/task", run, { id }))); setError(""); }
    catch (e) { setError(`task ${id}: ${(e as Error).message}`); }
  }, live ? 5000 : 60000, [run, id]);
  useEffect(() => setDetail(null), [run, id]);
  const t = detail?.task;
  return (
    <Card wide title={<>Task {id}{t && <> · {t.title} <Badge status={t.status} /></>}</>}
          actions={<button className="btn" onClick={onClose}>Close</button>}>
      <ErrorText text={error} />
      {!detail ? <p className="loading">Loading task…</p> : (
        <div className="task-detail">
          {t?.reason && <p className={t.status === "failed" ? "error-text" : "muted"}><b>Why: </b>{t.reason}</p>}
          {detail.plan && (
            <section>
              <h4>What it was asked to do</h4>
              <p>{detail.plan.description}</p>
              <p className="muted small">kind {detail.plan.kind} · covers {detail.plan.covers.join(", ") || "none"}
                {" "}· check <code>{detail.plan.check}</code> · depends on {detail.plan.depends_on.join(", ") || "nothing"}
                {detail.plan.files_hint.length > 0 && <> · files {detail.plan.files_hint.join(", ")}</>}</p>
            </section>
          )}
          <section>
            <h4>Builder runs ({detail.runs.length})</h4>
            {detail.runs.length === 0 && <Empty>No builder run yet.</Empty>}
            {detail.runs.map((r) => (
              <details key={r.n} className="run-item" open={r.n === detail.runs.length}>
                <summary>
                  <b>Run {r.n}</b> <span className="muted">builder said</span> {r.status || "no valid finish"}
                  {" · "}{r.files_changed.length ? `${r.files_changed.length} file(s) changed` : <span className="warn-text">no files changed</span>}
                  {" · "}{r.gate === null ? <span className="muted">gate not run</span>
                    : r.gate.passed ? <span className="ok-text">gate passed</span> : <span className="error-text">gate failed</span>}
                </summary>
                {r.summary && <p>{r.summary}</p>}
                {r.files_changed.length > 0 && <p className="muted small">files: {r.files_changed.join(", ")}</p>}
                {r.notes && <p className="muted small">notes: {r.notes}</p>}
                {r.gate && (
                  <ul className="gate-rows">
                    {r.gate.checks.map((c) => (
                      <li key={c.name}><span className={c.passed ? "ok-text" : "error-text"}>{c.passed ? "✓" : "✗"} {c.name}</span>
                        {!c.passed && c.detail && <pre className="status">{c.detail}</pre>}</li>
                    ))}
                  </ul>
                )}
              </details>
            ))}
          </section>
          {detail.reviews.length > 0 && (
            <section>
              <h4>Reviews</h4>
              {detail.reviews.map((rv) => (
                <div key={rv.n}><b>Round {rv.n}:</b> <Badge status={rv.verdict === "approve" ? "approved" : "changes_requested"} label={rv.verdict} />
                  <ul>{rv.issues.map((i, k) => <li key={k}><span className="muted">{i.severity}</span> {i.file ? <code>{i.file}</code> : null} {i.message}</li>)}</ul>
                </div>
              ))}
            </section>
          )}
          <section>
            <h4>What it changed</h4>
            {detail.changes ? <pre className="status">{detail.changes}</pre> : <Empty>No commit.</Empty>}
          </section>
          {detail.problems.length > 0 && (
            <section>
              <h4>Denied tools, retries and errors</h4>
              <ul>{detail.problems.map((p, k) => <li key={k} className="small"><span className="muted">{p.type} {p.role || ""}</span> {p.detail}</li>)}</ul>
            </section>
          )}
          {detail.transcripts.length > 0 && (
            <p className="muted small">Transcripts (see Agent activity): {detail.transcripts.join(", ")}</p>
          )}
        </div>
      )}
    </Card>
  );
}

const EVENT_TONE: Record<string, string> = {
  error: "bad", budget_exceeded: "bad", tool_denied: "bad",
  retry: "warn", fallback: "warn", budget_warning: "warn", question: "warn",
  gate_result: "ok", merge: "ok", commit: "ok", answer: "ok",
  phase_change: "run", status_report: "run",
};

/** One event as a line of text; `full` keeps the whole detail (for copying). */
export function eventLine(e: FactoryEvent, full: boolean): [string, string, string, string] {
  const who = [e.station, e.task, e.role].filter(Boolean).join("/");
  const detail = JSON.stringify(e.detail ?? {});
  const extra = e.type === "model_call"
    ? `${e.model ?? ""} ${e.tokens_in ?? 0}→${e.tokens_out ?? 0} tok`
    : full ? detail : detail.slice(0, 300);
  return [new Date(e.ts).toLocaleTimeString(), e.type, who, extra];
}

const eventsText = (events: FactoryEvent[]) => events.map((e) => eventLine(e, true).join(" ")).join("\n");

const VERDICT_TONE = { pass: "ok", fail: "bad", not_testable: "idle" } as const;
const BUG_TONE: Record<string, string> = {
  open: "bad", reopened: "bad", accepted: "run", fixed: "warn",
  retest_passed: "ok", not_a_bug: "idle", wont_fix: "idle",
};
const WHO_LABEL: Record<string, string> = { qa: "QA", developer: "Developer", ba: "BA", factory: "Factory" };

/** The bug book: QA files, the developer triages, the BA rules, QA retests (SPEC §11.9). */
function BugsCard({ run, onTask }: { run: string; onTask: (id: string) => void }) {
  const [book, setBook] = useState<BugBook | null>(null);
  usePoll(async () => { try { setBook(await getJSON<BugBook>(withRun("/api/bugs", run))); } catch { /* keep last */ } },
    5000, [run]);
  useEffect(() => setBook(null), [run]);
  if (!book || !book.bugs.length) return null;
  const open = book.bugs.filter((b) => !["retest_passed", "not_a_bug", "wont_fix"].includes(b.status)).length;
  return (
    <Card wide title={<>Bugs <span className="count">{open} open / {book.bugs.length}</span></>}
          actions={<span className="muted small">QA files · developer triages · BA rules · QA retests</span>}>
      <div className="qa-list">
        {book.bugs.map((b) => (
          <details key={b.id} className="qa-item" open={["open", "reopened"].includes(b.status)}>
            <summary>
              <span className={`badge tone-${BUG_TONE[b.status] || "idle"}`}>{b.status.replace(/_/g, " ")}</span>
              <b>{b.id}</b> <span className="muted">{b.criterion}</span> {b.title}
              {b.reopens > 0 && <span className="warn-text"> · reopened {b.reopens}×</span>}
              {b.task && <> · <a href="#" onClick={(e) => { e.preventDefault(); onTask(b.task!); }}>{b.task}</a></>}
            </summary>
            <p className="small"><span className="muted">expected</span> {b.expected}</p>
            <p className="small"><span className="muted">actual</span> {b.actual}</p>
            <ol className="bug-history">
              {b.history.map((h, k) => (
                <li key={k}><span className="muted small">{new Date(h.ts).toLocaleTimeString()}</span>{" "}
                  <b>{WHO_LABEL[h.who] || h.who}</b> {h.action}{h.note && <span className="muted"> — {h.note}</span>}</li>
              ))}
            </ol>
          </details>
        ))}
      </div>
    </Card>
  );
}

/** The QA agent's latest pass: a verdict per criterion, with the actions code recorded as evidence. */
function QACard({ run }: { run: string }) {
  const [report, setReport] = useState<QAReport | null>(null);
  usePoll(async () => { try { setReport(await getJSON<QAReport | null>(withRun("/api/qa", run))); } catch { /* keep last */ } },
    5000, [run]);
  useEffect(() => setReport(null), [run]);
  if (!report) return null;
  const evidence = new Map(report.evidence.map((e) => [e.id, e]));
  const passed = report.results.filter((r) => r.verdict === "pass").length;
  return (
    <Card wide title={<>QA verification <span className="count">{passed}/{report.results.length}</span></>}
          actions={<span className="muted small">pass {report.cycle} · {report.evidence.length} recorded action(s)</span>}>
      {report.status !== "done" && <p className="warn-text">QA did not finish: {report.note || report.status}</p>}
      <div className="qa-list">
        {report.results.map((r) => (
          <details key={r.id} className="qa-item" open={r.verdict !== "pass"}>
            <summary>
              <span className={`badge tone-${VERDICT_TONE[r.verdict]}`}>{r.verdict.replace("_", " ")}</span>
              <b>{r.id}</b> <span className="muted">expected</span> {r.expected}
              {r.observed && <> <span className="muted">· observed</span> <code>{r.observed}</code></>}
              {r.reason && <span className="muted"> · {r.reason}</span>}
            </summary>
            {r.evidence.map((id) => {
              const e = evidence.get(id);
              return e ? (
                <pre key={id} className="status qa-evidence">{`${e.id} ${e.action}${e.criterion ? ` (${e.criterion})` : ""}\n`
                  + (e.expect ? `expected first: ${e.expect}\n` : "") + `${e.request}\n→ ${e.output}`}</pre>
              ) : null;
            })}
          </details>
        ))}
      </div>
    </Card>
  );
}

/** What the run is solving: the ticket, then the Analyst's acceptance criteria once they exist. */
function TicketCard({ run }: { run: string }) {
  const [ticket, setTicket] = useState<RunTicket | null>(null);
  const [error, setError] = useState("");
  usePoll(async () => {
    if (ticket && ticket.criteria.length) return; // both settled: nothing changes any more
    try { setTicket(await getJSON<RunTicket>(withRun("/api/ticket", run))); setError(""); }
    catch (e) { setError(`ticket: ${(e as Error).message}`); }
  }, 10000, [run]);
  useEffect(() => setTicket(null), [run]);
  return (
    <Card wide title="Problem statement" actions={ticket && <CopyButton text={ticket.ticket} />}>
      {ticket?.ticket ? <pre className="status ticket">{ticket.ticket}</pre> : <Empty>{error || "No ticket yet."}</Empty>}
      {ticket && ticket.criteria.length > 0 && (
        <details className="criteria" open>
          <summary>Acceptance criteria ({ticket.criteria.length})</summary>
          <ul>{ticket.criteria.map((c) => (
            <li key={c.id}><b>{c.id}</b> <span className="muted small">{c.type}</span> {c.statement}</li>))}</ul>
        </details>
      )}
      <ErrorText text={error} />
    </Card>
  );
}

/** Every event of the run: `/api/events` pages them, so follow `next` until it stops moving. */
async function allEvents(run: string): Promise<FactoryEvent[]> {
  let after = 0, out: FactoryEvent[] = [];
  for (;;) {
    const page = await getJSON<EventsPage>(withRun("/api/events", run, { after }));
    out = out.concat(page.events);
    if (page.next === after || page.next >= page.total) return out;
    after = page.next;
  }
}

function EventsCard({ run, events }: { run: string; events: FactoryEvent[] }) {
  const [msg, flash] = useFlash();
  const copy = async (list: FactoryEvent[]) =>
    flash((await copyText(eventsText(list))) ? `copied ${list.length} event(s)` : "copy failed: the browser blocked the clipboard");
  const copyAll = async () => {
    try { await copy(await allEvents(run)); } catch (e) { flash(`copy failed: ${(e as Error).message}`); }
  };
  return (
    <Card wide title="Events" actions={
      <>
        <span className="muted small" aria-live="polite">{msg || `last ${KEEP_EVENTS}`}</span>
        <button className="btn btn-sm" title="Copy the events shown, with full detail" disabled={!events.length} onClick={() => copy(events)}>Copy shown</button>
        <button className="btn btn-sm" title="Copy every event of this run, with full detail" onClick={copyAll}>Copy all</button>
      </>
    }>
      <EventLog events={events} />
    </Card>
  );
}

function EventLog({ events }: { events: FactoryEvent[] }) {
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true); // follow new events while scrolled to the bottom
  useLayoutEffect(() => {
    if (stick.current && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [events]);
  const onScroll = () => {
    const b = box.current!;
    stick.current = b.scrollTop + b.clientHeight >= b.scrollHeight - 10;
  };
  if (!events.length) return <Empty>No events yet.</Empty>;
  return (
    <div className="events" ref={box} onScroll={onScroll}>
      {events.map((e, i) => {
        const [time, , who, extra] = eventLine(e, false);
        return (
          <div className="ev" key={i}>
            <span className="ev-time">{time}</span>
            <span className={`ev-type tone-${EVENT_TONE[e.type] ?? "idle"}`}>{e.type.replace(/_/g, " ")}</span>
            <span className="ev-who">{who.replace(/\//g, " / ")}</span>
            <span className="ev-extra">{extra === "{}" ? "" : extra}</span>
          </div>
        );
      })}
    </div>
  );
}

function QuestionCard({ q, run, onAnswered }: { q: Question; run: string; onAnswered: () => void }) {
  const [text, setText] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async (answer: string) => {
    setBusy(true); setErr("");
    try { await postJSON("/api/answer", { id: q.id, answer, run }); onAnswered(); }
    catch (e) { setErr((e as Error).message); }
    setBusy(false);
  };
  return (
    <div className="question">
      <div className="question-head"><b>{q.id}</b><span className="muted">{q.station}</span></div>
      <p>{q.question}</p>
      <div className="muted small">default: <b>{q.default}</b> · deadline {new Date(q.deadline).toLocaleTimeString()}</div>
      <div className="options">
        {q.options.map((o) => <button key={o} className="btn btn-sm" disabled={busy} onClick={() => send(o)}>{o}</button>)}
      </div>
      <form className="inline-form" onSubmit={(e) => { e.preventDefault(); void send(text); }}>
        <input value={text} onChange={(e) => setText(e.target.value)} placeholder="or type an answer" />
        <button className="btn btn-primary" disabled={busy || !text.trim()}>Answer</button>
      </form>
      <ErrorText text={err} />
    </div>
  );
}

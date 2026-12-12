import { useLayoutEffect, useRef, useState } from "react";
import { getJSON, getText, postJSON, waitForLaunch, withRun } from "../api";
import { usePoll } from "../hooks";
import { pageUrl } from "../router";
import { ENDED, fmtDur, money, n } from "../format";
import type { EventsPage, FactoryEvent, Question, RunState } from "../types";
import { Badge, Card, CopyButton, Empty, ErrorText, Link, Stat } from "../ui";

const PHASES = ["preflight", "intake", "mapping", "analysing", "planning", "building", "final_gate", "shipping", "ci_wait", "done"];
const POLL_MS = 3000;
const KEEP_EVENTS = 50;

export function LiveView({ run, hasRuns, onTitle, onStarted }:
  { run: string | null; hasRuns: boolean; onTitle: (t: string) => void; onStarted: (runId: string) => void }) {
  const [state, setState] = useState<RunState | null>(null);
  const [status, setStatus] = useState("");
  const [events, setEvents] = useState<FactoryEvent[]>([]);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [shots, setShots] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [rerunning, setRerunning] = useState(false);
  const after = useRef(0);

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
  const rerun = async () => {
    if (!confirm(`Start a new run of the same ticket on the same repo as ${run}?`)) return;
    setRerunning(true);
    try {
      const { launch_id } = await postJSON<{ launch_id: string }>("/api/rerun", { run });
      const runId = await waitForLaunch(launch_id, () => true);
      if (runId) onStarted(runId);
    } catch (e) { alert((e as Error).message); }
    setRerunning(false);
  };
  const ended = ENDED.includes(state.phase);
  const elapsed = ((ended ? Date.parse(state.updated_at) : Date.now()) - Date.parse(state.started_at)) / 1000;
  const resume = `factory run --resume ${state.run_id}`;

  return (
    <div className="grid">
      <Card wide title="Pipeline" actions={ended
        ? <button className="btn btn-primary" onClick={rerun} disabled={rerunning}>{rerunning ? "Starting…" : "Rerun"}</button>
        : <button className="btn btn-danger" onClick={stop}>Stop (graceful)</button>}>
        <PhaseStepper phase={state.phase} />
        <div className="pipeline-foot">
          <div className="cmd-line"><span className="muted">Resume</span><code>{resume}</code><CopyButton text={resume} /></div>
          <span className={state.stuck_on ? "warn-text" : "muted"}>stuck on: {state.stuck_on || "nothing"}</span>
        </div>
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

      <Card title="Latest status" actions={<span className="muted small">tester: {state.tester.status} · {state.tester.files} file(s) · {state.tester.ui_checks} UI check(s)</span>}>
        <pre className="status">{status || "(no status report yet)"}</pre>
      </Card>

      <Card title={<>Questions {questions.length > 0 && <span className="count">{questions.length}</span>}</>}>
        {questions.length ? questions.map((q) => <QuestionCard key={q.id} q={q} run={run} onAnswered={poll} />)
          : <Empty>No open questions.</Empty>}
      </Card>

      <Card wide title="Tasks">
        <TaskTable state={state} />
      </Card>

      <Card wide title="Events" actions={<span className="muted small">last {KEEP_EVENTS}</span>}>
        <EventLog events={events} />
      </Card>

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

function TaskTable({ state }: { state: RunState }) {
  if (!state.tasks.length) return <Empty>No plan yet.</Empty>;
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>id</th><th>title</th><th>status</th><th className="num">builder runs</th><th className="num">review rounds</th><th>commit</th></tr></thead>
        <tbody>
          {state.tasks.map((t) => (
            <tr key={t.id} className={state.current_task === t.id ? "row-current" : ""}>
              <td className="mono">{t.id}</td>
              <td>{t.title}</td>
              <td><Badge status={t.status} />{state.current_task === t.id && <span className="now">now</span>}</td>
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

const EVENT_TONE: Record<string, string> = {
  error: "bad", budget_exceeded: "bad", tool_denied: "bad",
  retry: "warn", fallback: "warn", budget_warning: "warn", question: "warn",
  gate_result: "ok", merge: "ok", commit: "ok", answer: "ok",
  phase_change: "run", status_report: "run",
};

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
        const who = [e.station, e.task, e.role].filter(Boolean).join(" / ");
        const extra = e.type === "model_call"
          ? `${e.model ?? ""} ${e.tokens_in ?? 0}→${e.tokens_out ?? 0} tok`
          : JSON.stringify(e.detail ?? {}).slice(0, 300);
        return (
          <div className="ev" key={i}>
            <span className="ev-time">{new Date(e.ts).toLocaleTimeString()}</span>
            <span className={`ev-type tone-${EVENT_TONE[e.type] ?? "idle"}`}>{e.type.replace(/_/g, " ")}</span>
            <span className="ev-who">{who}</span>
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

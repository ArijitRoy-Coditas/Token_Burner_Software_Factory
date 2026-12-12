// Agent activity (SPEC §23.15): one agent's transcript, live. What the agent reads,
// thinks, calls and gets back. Records are redacted when written (§19) and shown as text.
import { useLayoutEffect, useRef, useState } from "react";
import { getJSON, withRun } from "../api";
import { usePoll } from "../hooks";
import type { ToolCall, TranscriptInfo, TranscriptPage, TranscriptRecord } from "../types";
import { Card, Empty, copyText, useFlash } from "../ui";

const POLL_MS = 3000;
const CLIP = 2000; // longer texts are folded

export function AgentActivity({ run, live }: { run: string; live: boolean }) {
  const [list, setList] = useState<TranscriptInfo[]>([]);
  const [follow, setFollow] = useState(true);
  const [picked, setPicked] = useState<string | null>(null);
  const [records, setRecords] = useState<TranscriptRecord[]>([]);
  const [shown, setShown] = useState<string | null>(null);
  const [msg, flash] = useFlash();
  const tx = useRef<{ name: string | null; after: number; records: TranscriptRecord[] }>({ name: null, after: 0, records: [] });
  const busy = useRef(false);

  const poll = async () => {
    if (busy.current) return; // the previous catch-up is still paging
    busy.current = true;
    try {
      const all = await getJSON<TranscriptInfo[]>(withRun("/api/transcripts", run));
      setList(all);
      if (!all.length) {
        tx.current = { name: null, after: 0, records: [] };
        setRecords([]); setShown(null);
        return;
      }
      const latest = all[all.length - 1].name;
      const want = follow ? latest : picked && all.some((t) => t.name === picked) ? picked : latest;
      if (want !== tx.current.name) tx.current = { name: want, after: 0, records: [] };
      for (;;) { // catch up page by page
        const page = await getJSON<TranscriptPage>(withRun("/api/transcript", run, { name: want, after: tx.current.after }));
        if (!page.records.length) break;
        tx.current.records = tx.current.records.concat(page.records);
        tx.current.after = page.next;
        if (page.next >= page.total) break;
      }
      setRecords(tx.current.records); setShown(want);
    } catch {
      // the live view's own poll reports dashboard errors
    } finally {
      busy.current = false;
    }
  };
  usePoll(poll, POLL_MS, [run, follow, picked]);

  const pick = (name: string) => { setFollow(false); setPicked(name); };
  const copy = async () => {
    const ok = await copyText(records.map(recordText).join("\n\n"));
    flash(ok ? `copied ${records.length} record(s)` : "copy failed: the browser blocked the clipboard");
  };
  const last = records[records.length - 1];
  const waiting = live && follow && !!last && last.role !== "assistant" && records.length > 1;

  return (
    <Card wide title="Agent activity" actions={
      <>
        <span className="muted small" aria-live="polite">{msg || (waiting ? "waiting for the model…" : "")}</span>
        <button className="btn btn-sm" title="Copy this agent's conversation as text" disabled={!records.length} onClick={copy}>Copy</button>
      </>
    }>
      <div className="tx-bar">
        <select className="tx-select" aria-label="Agent transcript" value={(follow ? shown : picked ?? shown) ?? ""} onChange={(e) => pick(e.target.value)}>
          {list.length === 0 && <option value="">no agents yet</option>}
          {list.slice().reverse().map((t) => <option key={t.name} value={t.name}>{t.role} · {t.ident} · run {t.n}</option>)}
        </select>
        <label className="check small">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> follow the latest agent
        </label>
        <span className="muted small">What the agent reads, thinks, calls and gets back. Thinking shows only for models that report it.</span>
      </div>
      {records.length ? <Transcript key={shown} records={records} /> : <Empty>No agent has run yet.</Empty>}
    </Card>
  );
}

function Transcript({ records }: { records: TranscriptRecord[] }) {
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true); // follow new records while scrolled to the bottom
  useLayoutEffect(() => {
    if (stick.current && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [records]);
  const onScroll = () => {
    const b = box.current!;
    stick.current = b.scrollTop + b.clientHeight >= b.scrollHeight - 20;
  };
  return (
    <div className="tx" ref={box} onScroll={onScroll}>
      {records.map((r, i) => <Record key={i} r={r} />)}
    </div>
  );
}

const time = (r: TranscriptRecord) => (r.ts ? new Date(r.ts).toLocaleTimeString() + " · " : "");

function Record({ r }: { r: TranscriptRecord }) {
  const content = r.content ?? "";
  if (r.role === "system") {
    return (
      <div className="tx-rec">
        <div className="tx-who">{time(r)}system prompt</div>
        <details><summary>instructions and inputs ({content.length} chars)</summary><pre>{content}</pre></details>
      </div>
    );
  }
  if (r.role === "assistant") {
    const calls = r.tool_calls ?? [];
    return (
      <div className="tx-rec tx-assistant">
        <div className="tx-who">{time(r)}model{r.model ? ` · ${r.model}` : ""}</div>
        {r.reasoning && <div className="tx-think"><span className="muted small">thinking</span><Folded text={r.reasoning} open /></div>}
        {content && <Folded text={content} open />}
        {calls.map((c, i) => (
          <div key={i}><div className="tx-call">→ {c.function?.name}</div><Folded text={callArgs(c)} /></div>
        ))}
        {!r.reasoning && !content && !calls.length && <span className="muted">(empty reply)</span>}
      </div>
    );
  }
  if (r.role === "tool") {
    const denied = content.startsWith("DENIED");
    return (
      <div className={`tx-rec ${denied ? "tx-denied" : "tx-tool"}`}>
        <div className="tx-who">{time(r)}tool result{denied ? " · denied" : ""}</div>
        <Folded text={content} />
      </div>
    );
  }
  if (r.role === "unreadable") {
    return <div className="tx-rec tx-denied"><div className="tx-who">unreadable line</div><Folded text={content} /></div>;
  }
  return (
    <div className="tx-rec tx-user">
      <div className="tx-who">{time(r)}factory → model</div>
      <Folded text={content} open />
    </div>
  );
}

/** A text; past CLIP characters it is folded behind its first 160. */
function Folded({ text, open = false }: { text: string; open?: boolean }) {
  if (text.length <= CLIP) return <pre>{text}</pre>;
  return (
    <details open={open}>
      <summary>{text.slice(0, 160)}… ({text.length} chars)</summary>
      <pre>{text}</pre>
    </details>
  );
}

function callArgs(c: ToolCall): string {
  const raw = c.function?.arguments ?? "";
  try { return JSON.stringify(JSON.parse(raw), null, 1); } catch { return raw; }
}

/** One record as plain text, for Copy. */
export function recordText(r: TranscriptRecord): string {
  const head = `[${r.ts ?? ""}] ${r.role}${r.model ? ` (${r.model})` : ""}`;
  const body = [r.reasoning ? `thinking: ${r.reasoning}` : "", r.content ?? "",
    ...(r.tool_calls ?? []).map((c) => `call ${c.function?.name} ${c.function?.arguments}`)].filter(Boolean).join("\n");
  return `${head}\n${body}`;
}

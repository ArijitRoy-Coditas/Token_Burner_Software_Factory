import { useEffect, useState } from "react";
import { getJSON, postJSON, withRun } from "../api";
import { usePoll } from "../hooks";
import { pageUrl } from "../router";
import type { ResultFile, RunResult } from "../types";
import { Badge, Card, CopyButton, Empty, ErrorText, Link, Stat } from "../ui";

/** What a run delivered (SPEC §23.34): where the code is, what changed, run it, download it. */
export function ResultView({ run, onTitle }: { run: string | null; onTitle: (t: string) => void }) {
  const [result, setResult] = useState<RunResult | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);

  const load = async () => {
    if (!run) return;
    try {
      const r = await getJSON<RunResult>(withRun("/api/result", run));
      setResult(r); setError("");
      onTitle(`${r.run_id} · ${r.phase}`);
      setSelected((s) => s ?? r.files[0]?.path ?? null);
    } catch (e) { setError(`result: ${(e as Error).message}`); }
  };
  usePoll(load, 5000, [run]);

  if (!run) return <Empty>No run selected. Pick a run from the menu.</Empty>;
  if (!result) return error ? <ErrorText text={error} /> : <p className="loading">Loading result…</p>;

  const startApp = async () => {
    setBusy(true); setError("");
    try { await postJSON("/api/result/run", { run }); await load(); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const stopApp = async () => {
    setBusy(true);
    try { await postJSON("/api/result/stop", { run }); await load(); } finally { setBusy(false); }
  };
  const pr = result.pr_url;
  const webPr = pr && /^https?:\/\//.test(pr);
  const added = result.files.reduce((n, f) => n + (f.added ?? 0), 0);
  const removed = result.files.reduce((n, f) => n + (f.removed ?? 0), 0);

  return (
    <div className="grid">
      <Card wide title={<>Delivered code <Badge status={result.phase} /></>}
            actions={result.files.length > 0 &&
              <a className="btn" href={withRun("/api/result/download", run)} download>Download .zip</a>}>
        {result.files.length === 0 ? <Empty>This run has not delivered any code yet.</Empty> : (
          <div className="result-where">
            <p><span className="muted">Branch</span> <code>{result.branch}</code></p>
            <p><span className="muted">In repo</span> <code>{result.repo}</code>
              {!result.in_source_repo && <span className="muted small"> (the run's own clone: the source repo does not have it)</span>}</p>
            <p><span className="muted">Pull request</span>{" "}
              {webPr ? <a href={pr!} target="_blank" rel="noreferrer">{pr}</a>
                : <span className="muted">none: this run used local mode, so the code is only on the branch above</span>}</p>
            <div className="cmd-line"><span className="muted">Check out</span><code>{result.commands.checkout}</code><CopyButton text={result.commands.checkout} /></div>
            <div className="cmd-line"><span className="muted">See the diff</span><code>{result.commands.diff}</code><CopyButton text={result.commands.diff} /></div>
          </div>
        )}
        <ErrorText text={error} />
      </Card>

      <Card wide title="Try it" actions={result.preview.running
        ? <button className="btn btn-danger" disabled={busy} onClick={stopApp}>Stop app</button>
        : <button className="btn btn-primary" disabled={busy || !result.start_command || !result.files.length}
                  onClick={startApp}>{busy ? "Starting…" : "Run app"}</button>}>
        {result.preview.running && result.preview.url ? (
          <p>Running at <a href={result.preview.url} target="_blank" rel="noreferrer">{result.preview.url}</a>
            {" "}<span className="muted small">from a fresh checkout of the branch, on this machine only</span></p>
        ) : result.start_command ? (
          <p className="muted">Starts the delivered app with the command QA used: <code>{result.start_command}</code>
            {" "}(<code>{"{port}"}</code> and <code>{"{data_dir}"}</code> are filled in).</p>
        ) : <Empty>No app to start: this result may be a library. Read the code below, or QA's function calls on the Live view.</Empty>}
      </Card>

      <div className="stats wide">
        <Stat label="QA verdicts" value={result.qa ? `${result.qa.passed} / ${result.qa.total}` : "not run"}
              progress={result.qa && result.qa.total ? result.qa.passed / result.qa.total : 0} />
        <Stat label="Open bugs" value={`${result.bugs.open} / ${result.bugs.total}`} />
        <Stat label="Tests" value={`${result.tests.passing} / ${result.tests.total}`}
              progress={result.tests.total ? result.tests.passing / result.tests.total : 0} />
        <Stat label="Files changed" value={result.files.length} hint={`+${added} −${removed}`} />
      </div>
      <p className="muted small wide">Evidence for every verdict and bug: <Link href={pageUrl("live", run)}>Live view</Link>.</p>

      {result.files.length > 0 && (
        <Card wide title="Files">
          <div className="result-files">
            <ul className="file-list">
              {result.files.map((f) => (
                <li key={f.path}>
                  <button className={`file-btn ${selected === f.path ? "active" : ""}`} onClick={() => setSelected(f.path)}>
                    <span className={`file-status st-${f.status}`}>{f.status[0].toUpperCase()}</span>
                    <span className="mono">{f.path}</span>
                    <span className="small"><span className="ok-text">+{f.added ?? "?"}</span> <span className="error-text">−{f.removed ?? "?"}</span></span>
                  </button>
                </li>
              ))}
            </ul>
            {selected && <FileViewer run={run} path={selected} />}
          </div>
        </Card>
      )}
    </div>
  );
}

function FileViewer({ run, path }: { run: string; path: string }) {
  const [file, setFile] = useState<ResultFile | null>(null);
  const [mode, setMode] = useState<"code" | "diff">("code");
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    setFile(null); setError("");
    getJSON<ResultFile>(withRun("/api/result/file", run, { path }))
      .then((f) => { if (live) setFile(f); })
      .catch((e) => { if (live) setError((e as Error).message); });
    return () => { live = false; };
  }, [run, path]);
  return (
    <div className="file-view">
      <div className="file-view-head">
        <code>{path}</code>
        <div className="seg">
          <button className={mode === "code" ? "active" : ""} onClick={() => setMode("code")}>Code</button>
          <button className={mode === "diff" ? "active" : ""} onClick={() => setMode("diff")}>Changes</button>
        </div>
      </div>
      <ErrorText text={error} />
      {!file ? <p className="loading">Loading…</p> : mode === "code" ? (
        file.deleted ? <Empty>This file was deleted.</Empty> :
        <pre className="code">{file.content.split("\n").map((line, i) => (
          <span key={i} className="code-line"><span className="ln">{i + 1}</span>{line}{"\n"}</span>))}</pre>
      ) : (
        <pre className="code">{file.diff.split("\n").map((line, i) => (
          <span key={i} className={`code-line ${line.startsWith("+") && !line.startsWith("+++") ? "add"
            : line.startsWith("-") && !line.startsWith("---") ? "del" : line.startsWith("@@") ? "hunk" : ""}`}>{line}{"\n"}</span>))}</pre>
      )}
      {file?.truncated && <p className="muted small">Shown up to 200 KB.</p>}
    </div>
  );
}

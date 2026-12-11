import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, getJSON, postJSON } from "../api";
import type { Launch, RepoCheck } from "../types";
import { Card, ErrorText } from "../ui";

export function NewRunView({ onStarted }: { onStarted: (runId: string) => void }) {
  const [ticket, setTicket] = useState("");
  const [repo, setRepo] = useState("");
  const [canCreate, setCanCreate] = useState(false);
  const [create, setCreate] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [check, setCheck] = useState<RepoCheck | null>(null);
  const alive = useRef(true);
  useEffect(() => () => { alive.current = false; }, []);

  // Check the path as it is typed (400 ms after the last key): a missing or empty folder
  // offers "Create new project here", ticked; anything else says what the path is.
  useEffect(() => {
    let current = true;
    const timer = setTimeout(async () => {
      let r: RepoCheck;
      try { r = await getJSON<RepoCheck>("/api/repo-check?" + new URLSearchParams({ path: repo })); }
      catch (e) { r = { state: "error", message: (e as Error).message }; }
      if (!current) return; // a newer check is on its way
      const creatable = r.state === "missing" || r.state === "empty";
      setCheck(r); setCanCreate(creatable); setCreate(creatable);
    }, 400);
    return () => { current = false; clearTimeout(timer); };
  }, [repo]);

  const waitForRun = async (launchId: string) => {
    while (alive.current) {
      const l = await getJSON<Launch>(`/api/launch/${launchId}`);
      if (l.status === "started" && l.run_id) return onStarted(l.run_id);
      if (l.status === "exited") throw new Error(`factory run exited (code ${l.returncode}) before creating a run:\n${l.log_tail}`);
      await new Promise((r) => setTimeout(r, 1000));
    }
  };

  const start = async (e: FormEvent) => {
    e.preventDefault();
    setErr(""); setMsg("starting…"); setBusy(true);
    try {
      const { launch_id } = await postJSON<{ launch_id: string }>("/api/runs",
        { ticket_text: ticket, repo_path: repo, create_project: create });
      setMsg("waiting for the run to start…");
      await waitForRun(launch_id);
    } catch (e) {
      setMsg(""); setErr((e as Error).message);
      if (e instanceof ApiError && e.canCreate) setCanCreate(true);
    }
    if (alive.current) setBusy(false);
  };

  return (
    <Card className="narrow" title="Start a new run">
      <p className="muted">
        Writes <code>ticket.md</code> and starts <code>factory run</code> in the background with this dashboard's config
        and the keys from the Models page. Only on 127.0.0.1.
      </p>
      <form className="form" onSubmit={start}>
        <label className="field">
          <span>Ticket <em>markdown; the first heading is the title</em></span>
          <textarea className="mono" rows={12} value={ticket} onChange={(e) => setTicket(e.target.value)}
                    placeholder={"# Add a price filter\n\n…"} />
        </label>
        <label className="field">
          <span>Repo path <em>local git repo; the factory works on its own clone. Leave empty for a new project.</em></span>
          <input value={repo} placeholder="/home/me/code/target-repo (empty: new project)"
                 onChange={(e) => setRepo(e.target.value)} />
        </label>
        {check?.message && (
          <div className={`small ${check.state === "git" ? "ok-text" : ["not_git", "not_dir", "error"].includes(check.state) ? "error-text" : "muted"}`}
               aria-live="polite">{check.message}</div>
        )}
        {canCreate && (
          <label className="check">
            <input type="checkbox" checked={create} onChange={(e) => setCreate(e.target.checked)} />
            Create new project here (new folder, <code>git init</code>, one empty initial commit)
          </label>
        )}
        <div className="form-actions">
          <button className="btn btn-primary" disabled={busy}>Start run</button>
          {msg && <span className="muted">{msg}</span>}
        </div>
        <ErrorText text={err} />
      </form>
    </Card>
  );
}

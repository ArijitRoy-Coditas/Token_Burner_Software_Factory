import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, getJSON, postJSON, waitForLaunch } from "../api";
import type { RepoCheck } from "../types";
import { Card, ErrorText } from "../ui";

const CREATABLE = new Set(["missing", "empty"]);
const BAD_REPO = new Set(["not_git", "not_dir", "error"]);

/** Problems the form can see before it calls the server; the button stays enabled and these are shown instead. */
function formErrors(ticket: string, repo: string, check: RepoCheck | null, create: boolean) {
  const errors: { ticket?: string; repo?: string } = {};
  if (!ticket.trim()) errors.ticket = "Write the ticket first.";
  if (!repo.trim()) errors.repo = "Enter the path of the repo the factory should work on.";
  else if (check && BAD_REPO.has(check.state)) errors.repo = check.message;
  else if (check && CREATABLE.has(check.state) && !create) errors.repo = "Tick \"Create new project here\" or pick an existing git repo.";
  return errors;
}

export function NewRunView({ onStarted }: { onStarted: (runId: string) => void }) {
  const [ticket, setTicket] = useState("");
  const [repo, setRepo] = useState("");
  const [check, setCheck] = useState<RepoCheck | null>(null);
  const [create, setCreate] = useState(false);
  const [canCreate, setCanCreate] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const alive = useRef(true);
  // set on every mount: StrictMode mounts, unmounts and mounts again in dev
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  // check the repo path as it is typed (debounced): new project / existing repo / error
  useEffect(() => {
    let current = true;
    const t = setTimeout(async () => {
      let r: RepoCheck;
      try { r = await getJSON<RepoCheck>(`/api/repo-check?${new URLSearchParams({ path: repo })}`); }
      catch (e) { r = { state: "error", path: repo, files: null, message: (e as Error).message }; }
      if (!current) return; // a newer check is on its way
      setCheck(r);
      const creatable = CREATABLE.has(r.state);
      setCanCreate(creatable); setCreate(creatable);
    }, 400);
    return () => { current = false; clearTimeout(t); };
  }, [repo]);

  const errors = formErrors(ticket, repo, check, create);
  const shown = submitted ? errors : {};

  const start = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitted(true);
    if (busy) { setErr("A run is already starting; wait for it."); return; }
    if (errors.ticket || errors.repo) { setErr(""); return; }
    setErr(""); setMsg("starting…"); setBusy(true);
    try {
      const { launch_id } = await postJSON<{ launch_id: string }>("/api/runs",
        { ticket_text: ticket, repo_path: repo, create_project: create });
      setMsg("waiting for the run to start…");
      const runId = await waitForLaunch(launch_id, () => alive.current);
      if (runId) onStarted(runId);
    } catch (e) {
      setMsg(""); setErr((e as Error).message);
      if (e instanceof ApiError && e.canCreate) setCanCreate(true);
    }
    if (alive.current) setBusy(false);
  };

  const repoNote = !shown.repo && check?.message
    ? <span className={check.state === "git" ? "ok-text" : "muted"} aria-live="polite">{check.message}</span> : null;

  return (
    <Card className="narrow" title="Start a new run">
      <p className="muted">
        Writes <code>ticket.md</code> and starts <code>factory run</code> in the background with this dashboard's config
        and the keys from the Models page. Only on 127.0.0.1.
      </p>
      <form className="form" onSubmit={start} noValidate>
        <label className="field">
          <span>Ticket <em>markdown; the first heading is the title</em></span>
          <textarea className="mono" rows={12} value={ticket} onChange={(e) => setTicket(e.target.value)}
                    aria-invalid={!!shown.ticket} placeholder={"# Add a price filter\n\n…"} />
          {shown.ticket && <span className="error-text" role="alert">{shown.ticket}</span>}
        </label>
        <label className="field">
          <span>Repo path <em>local git repo; the factory works on its own clone</em></span>
          <input value={repo} placeholder="/home/me/code/target-repo" aria-invalid={!!shown.repo}
                 onChange={(e) => setRepo(e.target.value)} />
          {shown.repo && <span className="error-text" role="alert">{shown.repo}</span>}
          {repoNote}
        </label>
        {canCreate && (
          <label className="check">
            <input type="checkbox" checked={create} onChange={(e) => setCreate(e.target.checked)} />
            Create new project here (new folder, <code>git init</code>, one empty initial commit)
          </label>
        )}
        <div className="form-actions">
          <button className="btn btn-primary">Start run</button>
          {msg && <span className="muted">{msg}</span>}
        </div>
        <ErrorText text={err} />
      </form>
    </Card>
  );
}

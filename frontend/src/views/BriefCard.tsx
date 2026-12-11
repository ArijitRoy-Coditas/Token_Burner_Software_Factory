// Problem statement (SPEC §23.21): the ticket the run was given, the repo it works on,
// and once the Analyst ran, the acceptance criteria and spec. All shown as text.
import { useState } from "react";
import { getJSON, withRun } from "../api";
import { usePoll } from "../hooks";
import type { Brief } from "../types";
import { Card, CopyButton, Empty } from "../ui";

const POLL_MS = 10_000; // only until the acceptance criteria and spec exist

export function BriefCard({ run }: { run: string }) {
  const [brief, setBrief] = useState<Brief | null>(null);
  const complete = !!brief?.ticket && !!brief.acceptance && !!brief.spec;
  usePoll(async () => {
    if (complete) return;
    try { setBrief(await getJSON<Brief>(withRun("/api/brief", run))); } catch { /* the live view reports errors */ }
  }, POLL_MS, [run, complete]);

  return (
    <Card wide title="Problem statement" actions={brief?.ticket && <CopyButton text={brief.ticket} />}>
      {!brief ? <p className="loading">Loading…</p> : (
        <>
          {brief.ticket ? <pre className="ticket">{brief.ticket}</pre> : <Empty>The ticket has not been read yet.</Empty>}
          <div className="brief-meta muted small">
            {brief.repo && <span>repo <code>{brief.repo}</code></span>}
            {brief.ticket_meta && <span>received {new Date(brief.ticket_meta.received_at).toLocaleString()}</span>}
          </div>
          {brief.acceptance && (
            <details className="brief-section">
              <summary>Acceptance criteria ({brief.acceptance.length})</summary>
              <ul className="criteria">
                {brief.acceptance.map((c) => (
                  <li key={c.id}><span className="mono crit-id">{c.id}</span><span className="crit-type">{c.type}</span>{c.statement}</li>
                ))}
              </ul>
            </details>
          )}
          {brief.spec && (
            <details className="brief-section">
              <summary>Spec (written by the Analyst)</summary>
              <pre className="ticket">{brief.spec}</pre>
            </details>
          )}
        </>
      )}
    </Card>
  );
}

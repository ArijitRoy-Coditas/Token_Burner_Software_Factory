export const ENDED = ["done", "partial", "failed", "stopped"];

export function fmtDur(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h ? `${h}h ${pad(m)}m` : m ? `${m}m ${pad(x)}s` : `${x}s`;
}

export const money = (v: number) => "$" + v.toFixed(2);
export const n = (v: number) => v.toLocaleString();
export const clock = (ts: string | null) => (ts ? new Date(ts).toLocaleTimeString() : "running");

/** CSS tone for a run phase or task status. */
export function tone(status: string): "ok" | "bad" | "warn" | "run" | "idle" {
  if (["done", "merged", "approved"].includes(status)) return "ok";
  if (["failed", "skipped", "gate_failed"].includes(status)) return "bad";
  if (["stopped", "partial", "changes_requested"].includes(status)) return "warn";
  if (["pending"].includes(status)) return "idle";
  return "run";
}

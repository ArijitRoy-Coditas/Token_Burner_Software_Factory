import type { Launch } from "./types";

// fetch helpers. Every POST is JSON: the dashboard refuses anything else (SPEC §15).

export class ApiError extends Error {
  canCreate = false; // New run: "Create new project here" is on offer
}

function errText(detail: unknown, fallback: string): string {
  if (!detail) return fallback;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((e: { loc?: unknown[]; msg?: string }) => `${(e.loc ?? []).slice(1).join(".")}: ${e.msg}`).join("\n");
  }
  const d = detail as { errors?: string[]; message?: string };
  if (d.errors) return d.errors.join("\n");
  if (d.message) return d.message;
  return JSON.stringify(detail);
}

async function parse<T>(r: Response): Promise<T> {
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const err = new ApiError(errText(data.detail, r.statusText));
    err.canCreate = !!data.detail?.can_create;
    throw err;
  }
  return data as T;
}

export const getJSON = <T>(url: string) => fetch(url).then((r) => parse<T>(r));

export async function getText(url: string): Promise<string> {
  const r = await fetch(url);
  if (!r.ok) throw new ApiError(r.statusText);
  return r.text();
}

export const postJSON = <T>(url: string, body: unknown) =>
  fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((r) => parse<T>(r));

/** Polls a New run / rerun launch until `factory run` has created its run; returns the run id (null if stopped). */
export async function waitForLaunch(launchId: string, alive: () => boolean): Promise<string | null> {
  while (alive()) {
    const l = await getJSON<Launch>(`/api/launch/${launchId}`);
    if (l.status === "started" && l.run_id) return l.run_id;
    if (l.status === "exited") throw new Error(`factory run exited (code ${l.returncode}) before creating a run:\n${l.log_tail}`);
    await new Promise((r) => setTimeout(r, 1000));
  }
  return null;
}

/** `path?run=<run>&…`, the run-scoped query every endpoint takes. */
export function withRun(path: string, run: string | null, extra: Record<string, string | number> = {}): string {
  const p = new URLSearchParams(Object.entries(extra).map(([k, v]) => [k, String(v)]));
  if (run) p.set("run", run);
  const s = p.toString();
  return s ? `${path}?${s}` : path;
}

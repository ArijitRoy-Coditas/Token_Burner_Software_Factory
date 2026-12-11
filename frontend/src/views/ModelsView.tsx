import { useEffect, useState, type FormEvent } from "react";
import { getJSON, postJSON } from "../api";
import type { ModelsView as View, Provider } from "../types";
import { Card, Empty, ErrorText } from "../ui";

const DEFAULT_CONTEXT = 32768;
const keyText = (k: Provider["key"]) => (k.set ? (k.hint ? `set, ends in ${k.hint}` : "set") : "not set");

export function ModelsView() {
  const [view, setView] = useState<View | null>(null);
  const [loads, setLoads] = useState(0); // re-seeds the choices form after every save
  const [err, setErr] = useState("");

  const load = async () => {
    try { setView(await getJSON<View>("/api/models")); setLoads((x) => x + 1); setErr(""); }
    catch (e) { setErr((e as Error).message); }
  };
  useEffect(() => { void load(); }, []);

  if (!view) return err ? <ErrorText text={err} /> : <p className="loading">Loading models…</p>;
  return (
    <div className="grid">
      <Card wide title="Providers and models">
        <p className="muted">
          Saved in <code>{view.config_path}</code> (the old file is kept as .bak). Keys are stored only in
          ~/.config/factory/secrets.env and are never shown again.
        </p>
        <ErrorText text={err || (view.errors.length ? "factory.yaml problems:\n" + view.errors.join("\n") : "")} />
        {view.providers.length ? <div className="providers">{view.providers.map((p) => <ProviderCard key={p.name} p={p} />)}</div>
          : <Empty>No providers yet. Add one below.</Empty>}
      </Card>
      <ProviderForm view={view} onSaved={load} />
      <AssignForm key={loads} view={view} onSaved={load} />
    </div>
  );
}

function ProviderCard({ p }: { p: Provider }) {
  return (
    <div className="provider">
      <div className="provider-head">
        <h3>{p.name}</h3>
        <span className={`badge tone-${p.key.set ? "ok" : "bad"}`}>key {keyText(p.key)}</span>
      </div>
      <div className="muted small mono">{p.base_url || "(no base URL)"} · {p.api_key_env || "–"}</div>
      {p.models.length ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>name</th><th>model id</th><th className="num">context</th><th /></tr></thead>
            <tbody>{p.models.map((m) => <ModelRowView key={m.name} name={m.name} id={m.id} context={m.context} />)}</tbody>
          </table>
        </div>
      ) : <Empty>No models.</Empty>}
    </div>
  );
}

function ModelRowView({ name, id, context }: { name: string; id: string | null; context: number | null }) {
  const [result, setResult] = useState<{ ok: boolean | null; text: string }>({ ok: null, text: "" });
  const test = async () => {
    setResult({ ok: null, text: "testing…" });
    try {
      const r = await postJSON<{ ok: boolean; detail: string }>("/api/models/test", { model: name });
      setResult({ ok: r.ok, text: (r.ok ? "OK · " : "Failed · ") + r.detail });
    } catch (e) { setResult({ ok: false, text: (e as Error).message }); }
  };
  return (
    <tr>
      <td><b>{name}</b></td>
      <td className="mono">{id}</td>
      <td className="num">{context?.toLocaleString()}</td>
      <td>
        <div className="test-cell">
          <button className="btn btn-sm" disabled={result.text === "testing…"} onClick={test}>Test</button>
          <span className={result.ok === null ? "muted" : result.ok ? "ok-text" : "error-text"}>{result.text}</span>
        </div>
      </td>
    </tr>
  );
}

interface Row { key: number; id: string; name: string; context: string }
let rowKey = 0;
const blankRow = (): Row => ({ key: rowKey++, id: "", name: "", context: String(DEFAULT_CONTEXT) });

function ProviderForm({ view, onSaved }: { view: View; onSaved: () => void }) {
  const first = Object.keys(view.presets)[0] ?? "custom";
  const urlFor = (preset: string, name: string) =>
    view.providers.find((p) => p.name === name)?.base_url || view.presets[preset]?.base_url || "";
  const [preset, setPreset] = useState(first);
  const [name, setName] = useState(first === "custom" ? "" : first);
  const [url, setUrl] = useState(() => urlFor(first, first));
  const [key, setKey] = useState("");
  const [rows, setRows] = useState<Row[]>(() => [blankRow()]);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const existing = view.providers.find((p) => p.name === name.trim().toLowerCase());
  const pickPreset = (next: string) => {
    const nextName = next === "custom" ? "" : next;
    setPreset(next); setName(nextName); setUrl(urlFor(next, nextName));
  };
  const setRow = (k: number, patch: Partial<Row>) => setRows((rs) => rs.map((r) => (r.key === k ? { ...r, ...patch } : r)));

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setMsg("saving…"); setErr("");
    const models = rows.filter((r) => r.id.trim()).map((r) => ({
      id: r.id.trim(), name: r.name.trim() || null, context: parseInt(r.context, 10) || DEFAULT_CONTEXT }));
    try {
      const r = await postJSON<{ provider: string; models: string[]; missing_keys: string[] }>("/api/models/provider",
        { preset, name: name.trim() || null, base_url: url.trim(), api_key: key.trim() || null, models });
      setKey(""); setRows([blankRow()]);
      setMsg(`saved ${r.provider}: ${r.models.join(", ") || "no model changes"}`
        + (r.missing_keys.length ? ` · still missing: ${r.missing_keys.join(", ")}` : ""));
      onSaved();
    } catch (e) { setMsg(""); setErr((e as Error).message); }
  };

  return (
    <Card title="Add or update a provider">
      <form className="form" onSubmit={save}>
        <div className="field-row">
          <label className="field">
            <span>Provider</span>
            <select value={preset} onChange={(e) => pickPreset(e.target.value)}>
              {Object.entries(view.presets).map(([k, p]) => <option key={k} value={k}>{p.label}</option>)}
            </select>
          </label>
          <label className="field">
            <span>Name <em>used in factory.yaml</em></span>
            <input value={name} autoComplete="off" onChange={(e) => setName(e.target.value)} />
          </label>
        </div>
        <label className="field">
          <span>Base URL</span>
          <input value={url} autoComplete="off" onChange={(e) => setUrl(e.target.value)} />
        </label>
        <label className="field">
          <span>API key {existing && <em>{existing.api_key_env} {keyText(existing.key)}{existing.key.set && "; leave empty to keep it"}</em>}</span>
          <input type="password" value={key} autoComplete="new-password" spellCheck={false}
                 placeholder={existing?.key.set ? "keep the saved key" : "paste the API key"} onChange={(e) => setKey(e.target.value)} />
        </label>
        <div className="field">
          <span>Models <em>model id as the provider names it; name and context are optional</em></span>
          {rows.map((r) => (
            <div className="model-row" key={r.key}>
              <input placeholder="model id, e.g. openai/gpt-oss-120b" value={r.id} onChange={(e) => setRow(r.key, { id: e.target.value })} />
              <input placeholder="name (optional)" value={r.name} onChange={(e) => setRow(r.key, { name: e.target.value })} />
              <input type="number" min={1} title="context window (tokens)" value={r.context} onChange={(e) => setRow(r.key, { context: e.target.value })} />
              <button type="button" className="btn btn-ghost btn-icon" aria-label="Remove model"
                      onClick={() => setRows((rs) => rs.filter((x) => x.key !== r.key))}>✕</button>
            </div>
          ))}
        </div>
        <div className="form-actions">
          <button type="button" className="btn" onClick={() => setRows((rs) => [...rs, blankRow()])}>+ model</button>
          <span className="spacer" />
          <button className="btn btn-primary">Save provider</button>
        </div>
        {msg && <p className="muted">{msg}</p>}
        <ErrorText text={err} />
      </form>
    </Card>
  );
}

function AssignForm({ view, onSaved }: { view: View; onSaved: () => void }) {
  const names = view.providers.flatMap((p) => p.models.map((m) => m.name));
  const [def, setDef] = useState(view.default || names[0] || "");
  const [fallbacks, setFallbacks] = useState<string[]>(view.fallbacks);
  const [roles, setRoles] = useState<Record<string, string | null>>(view.roles);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const toggle = (m: string, on: boolean) => setFallbacks((f) => (on ? [...f, m] : f.filter((x) => x !== m)));
  const save = async (e: FormEvent) => {
    e.preventDefault();
    setMsg("saving…"); setErr("");
    try {
      // keep the order the models are listed in; the default is never its own fallback
      const fb = names.filter((m) => fallbacks.includes(m) && m !== def);
      const r = await postJSON<{ missing_keys: string[] }>("/api/models/assign", { default: def, fallbacks: fb, roles });
      setMsg("saved" + (r.missing_keys.length ? ` · missing keys: ${r.missing_keys.join(", ")}` : ""));
      onSaved();
    } catch (e) { setMsg(""); setErr((e as Error).message); }
  };

  return (
    <Card title="Model choices">
      <form className="form" onSubmit={save}>
        <label className="field">
          <span>Default model</span>
          <select value={def} onChange={(e) => setDef(e.target.value)}>
            {names.map((m) => <option key={m} value={m}>{m}</option>)}
          </select>
        </label>
        <div className="field">
          <span>Fallbacks <em>tried in order when the default fails</em></span>
          <div className="chips">
            {names.map((m) => (
              <label key={m} className={`chip-check ${m === def ? "disabled" : ""}`}>
                <input type="checkbox" disabled={m === def} checked={fallbacks.includes(m) && m !== def}
                       onChange={(e) => toggle(m, e.target.checked)} />{m}
              </label>
            ))}
            {!names.length && <span className="muted">Add a provider with models first.</span>}
          </div>
        </div>
        <div className="field">
          <span>Per role <em>optional</em></span>
          <div className="roles">
            {view.role_names.map((role) => (
              <label key={role} className="field">
                <span>{role}</span>
                <select value={roles[role] ?? ""} onChange={(e) => setRoles((r) => ({ ...r, [role]: e.target.value || null }))}>
                  <option value="">(default)</option>
                  {names.map((m) => <option key={m} value={m}>{m}</option>)}
                </select>
              </label>
            ))}
          </div>
        </div>
        <div className="form-actions">
          <button className="btn btn-primary" disabled={!def}>Save choices</button>
          {msg && <span className="muted">{msg}</span>}
        </div>
        <ErrorText text={err} />
      </form>
    </Card>
  );
}

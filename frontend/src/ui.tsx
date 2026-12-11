// Small shared building blocks for the views.
import { useState, type MouseEvent, type ReactNode } from "react";
import { navigate } from "./router";
import { tone } from "./format";

export function Card({ title, actions, wide, children, className = "" }: {
  title?: ReactNode; actions?: ReactNode; wide?: boolean; children: ReactNode; className?: string;
}) {
  return (
    <section className={`card ${wide ? "wide" : ""} ${className}`}>
      {(title || actions) && (
        <header className="card-head">
          {title && <h2>{title}</h2>}
          {actions && <div className="card-actions">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export const Badge = ({ status, label }: { status: string; label?: string }) => (
  <span className={`badge tone-${tone(status)}`}>{(label ?? status).replace(/_/g, " ")}</span>
);

export function Stat({ label, value, hint, progress }: {
  label: string; value: ReactNode; hint?: ReactNode; progress?: number;
}) {
  return (
    <div className="stat">
      <span className="stat-label">{label}</span>
      <b className="stat-value">{value}</b>
      {progress !== undefined && (
        <div className="meter" role="progressbar" aria-valuenow={Math.round(progress * 100)} aria-valuemin={0} aria-valuemax={100}>
          <span style={{ width: `${Math.min(100, progress * 100)}%` }} />
        </div>
      )}
      {hint && <span className="stat-hint">{hint}</span>}
    </div>
  );
}

export const Empty = ({ children }: { children: ReactNode }) => <p className="empty">{children}</p>;

export const ErrorText = ({ text }: { text: string }) => (text ? <div className="error" role="alert">{text}</div> : null);

export function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    await navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };
  return <button className="btn btn-ghost btn-sm" onClick={copy}>{copied ? "Copied" : "Copy"}</button>;
}

/** An in-app link: same-tab clicks change the route without a page load. */
export function Link({ href, className, children, onClick }: {
  href: string; className?: string; children: ReactNode; onClick?: () => void;
}) {
  const go = (e: MouseEvent) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    navigate(href);
    onClick?.();
  };
  return <a href={href} className={className} onClick={go}>{children}</a>;
}

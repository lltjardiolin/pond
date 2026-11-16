import type { Connectivity, TrustLabel } from "./api";
import { ago, exact } from "./format";
import { TRUST_CHIP } from "./board";
import { Icon } from "./icons";

import { orchName } from "./orchestrator.ts";
const LABEL: Record<Connectivity, string> = {
  online: "Online", degraded: "Degraded", offline: "Offline", auth_error: "No key", unknown: "Unknown",
};

export function Status({ value }: { value: Connectivity }) {
  return <span className={`status status-${value}`}><i aria-hidden />{LABEL[value]}</span>;
}

export function When({ iso, prefix }: { iso: string | null | undefined; prefix?: string }) {
  return <time dateTime={iso ?? undefined} title={exact(iso)}>{prefix}{ago(iso)}</time>;
}

export function SourceTag({ source }: { source: string | null }) {
  return <span className={`tag tag-${source ?? "unknown"}`}>{source ?? "unknown"}</span>;
}

export function ErrorNote({ error }: { error: unknown }) {
  if (!error) return null;
  const detail = (error as { detail?: { error_class?: string } }).detail;
  const cls = typeof detail === "object" && detail ? detail.error_class : undefined;
  const text = cls === "auth_error" ? "This profile has no API key yet, so it can't be read."
    : cls === "unreachable" ? "The agent gateway didn't answer. It may be offline or busy."
    : cls === "busy" ? "The agent is at its concurrency limit. Try again in a moment."
    : cls === "not_found" ? "Not found on the agent. It may have been pruned upstream."
    : (error as Error).message;
  return <p className="note note-error" role="alert">{text}</p>;
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <p className="empty">{children}</p>;
}

// --- trust chips (the orchestrator answers, Chat, the board, Decisions) ----------------------------------------------------

/** A trust label. With onClick it is a button (an orchestrator citation); without, a plain label with its meaning on hover. */
export function TrustChip({ label, onClick, pressed }: { label: TrustLabel | string; onClick?: () => void; pressed?: boolean }) {
  // A label this screen does not know (a newer server) shows as unchecked rather than breaking the page (review M-9).
  const l: TrustLabel = label in TRUST_CHIP ? (label as TrustLabel) : "AGENT-REPORTED";
  const c = TRUST_CHIP[l];
  if (!onClick) {
    return <span className={`chip chip-static chip-${c.cls}`} title={c.hint}><Icon name={c.icon} size={12} />{l}</span>;
  }
  return (
    <button type="button" className={`chip chip-${c.cls}`} title={c.hint} aria-pressed={pressed} onClick={onClick}>
      <Icon name={c.icon} size={12} />{l}
    </button>
  );
}

/** Release 3.3: marks text the orchestrator wrote in the planner's place (the Friday assessment), instead of the AGENT-REPORTED chip. */
export function OrchLabel() {
  return <span className="chip chip-static chip-loki" title={`${orchName()} wrote this in the planner's place; untrusted like any model text`}>
    <Icon name="star" size={12} />{orchName()}</span>;
}

// --- Release 3.4: ventures (spec 18.4) ------------------------------------------------------------------------

/** An owner's "My ventures" switch (the same one Leads and Ideas carry): it only hides, it never refuses. */
export function MineToggle({ mine, setMine }: { mine: boolean; setMine: (on: boolean) => void }) {
  return (
    <label className="lead-mine"><span><span className="lead-wide-i">My ventures</span><span className="lead-narrow-i">Mine</span></span>
      <button type="button" role="switch" aria-checked={mine} aria-label="Show my ventures only" className={`toggle${mine ? " on" : ""}`}
        onClick={() => setMine(!mine)}><span className="knob" /></button></label>
  );
}

/** The line under the switch while it is on, or the server's hint when no ventures are saved. */
export function MineNote({ line, hint }: { line: string; hint?: string | null }) {
  if (hint) return <p className="note note-warn small" role="status">{hint}</p>;
  return line ? <p className="mine-note small" role="status">{line}</p> : null;
}

/** A member asked for a record outside their ventures: the server's 403, shown as a warn card. */
export function NotInVentures({ children }: { children?: React.ReactNode }) {
  return (
    <div className="denied-card" role="alert">
      <p className="denied-head"><b className="grow">Not in your ventures</b><span className="pill pill-warn vault-pill"><i aria-hidden />403</span></p>
      <p className="small muted">{children ?? "Members only see their own ventures; an owner can add a venture in Settings → People. The attempt is logged."}</p>
    </div>
  );
}

// /connect?req=<id>: the consent page Claude or ChatGPT's waiting page points to (Figma "06 /connect"). The same pending
// request card as Settings → Connections, full screen, plus the expired / already handled / answered states.
import { useEffect, useState } from "react";
import { api, ApiError, type PendingRequest } from "../api";
import { Icon } from "../icons";
import { appName, appTitle, decidedLine, decidedOutcome, type Outcome } from "../connectorText";
import { PendingRequestCard } from "./Connections";

const SETTINGS = "/#settings?section=connections";

function StateCard({ icon, tone, title, children }: {
  icon: "clock" | "checkOk" | "ban"; tone: "idle" | "ok" | "bad"; title: string; children: React.ReactNode;
}) {
  return (
    <div className="state-card">
      <span className={`state-badge ${tone}`}><Icon name={icon} size={icon === "clock" ? 24 : 18} /></span>
      <p className="state-title">{title}</p>
      <p className="state-text">{children}</p>
      <button className="big" onClick={() => location.assign(SETTINGS)}>Open Settings → Connections</button>
    </div>
  );
}

export default function Connect({ reqId }: { reqId: string | null }) {
  const [req, setReq] = useState<PendingRequest | null>(null);
  const [outcome, setOutcome] = useState<Outcome | null>(reqId ? null : { kind: "expired" });
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!reqId) return;
    api.get<PendingRequest>(`/api/v2/connections/pending/${encodeURIComponent(reqId)}`).then(setReq, (e) => {
      if (e instanceof ApiError && (e.status === 404 || e.status === 422)) setOutcome({ kind: "expired" });
      else if (e instanceof ApiError && e.status === 409) setOutcome(decidedOutcome(e, "other"));
      else setError(e instanceof ApiError && e.status === 403 ? "Only an owner can answer connection requests." : "Couldn't load this request.");
    });
  }, [reqId]);

  const app = req ? appName(req.app) : "the app";
  return (
    <div className="connect-page">
      <main className="connect-col">
        <div className="connect-brand">
          <img className="connect-logo" src="/icons/icon-192.png" alt="Pond" width={64} height={64} />
        </div>
        <p className="conn-eyebrow center">Connection request</p>
        {error && <p className="note note-error" role="alert">{error}</p>}
        {!outcome && !req && !error && <p className="muted center">Loading…</p>}
        {!outcome && req && <PendingRequestCard req={req} onDone={setOutcome} />}
        {outcome?.kind === "expired" && (
          <StateCard icon="clock" tone="idle" title="This request expired">
            Requests last 10 minutes. Go back to {app} and connect again to get a new code.</StateCard>
        )}
        {outcome?.kind === "handled" && (
          <StateCard icon="checkOk" tone="ok" title="Already handled">
            This request was already answered, here or on another device. Nothing more to do.</StateCard>
        )}
        {outcome?.kind === "approved" && outcome.elsewhere && (
          <StateCard icon="checkOk" tone="ok" title={decidedLine(outcome)}>
            This request was already answered, here or on another device. Nothing more to do.</StateCard>
        )}
        {outcome?.kind === "approved" && !outcome.elsewhere && (
          <StateCard icon="checkOk" tone="ok" title={decidedLine(outcome)}>
            {appTitle(outcome.app)} is connected. You can go back to {appName(outcome.app)} now; it moves on by itself.</StateCard>
        )}
        {outcome?.kind === "denied" && (
          <StateCard icon="ban" tone="bad" title={decidedLine(outcome)}>
            {outcome.elsewhere ? "This request was already answered, here or on another device. Nothing was connected."
              : `${req ? appTitle(req.app) : "The app"} was told no. Nothing was connected.`}</StateCard>
        )}
        {!outcome && req && (
          <p className="meta center">Not expecting this? Deny it. You can revoke any app later in Settings → Connections.</p>
        )}
      </main>
    </div>
  );
}

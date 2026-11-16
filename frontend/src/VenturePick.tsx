// Release 3.7 (spec Part 1, call 5): the venture picker of a shared agent's card ("For: <venture> ▾") and of a Chat
// conversation's header. A small list in a popover (on document.body: a card in a blurred pane would otherwise be the
// fixed menu's frame). Venture titles are shown as text, never HTML.
import { useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { Icon } from "./icons";
import { Overlay } from "./screens/Channels";

export interface Choice { id: string | null; title: string }

export function VenturePick({ prefix, label, heading, choices, current, disabled, onPick, className = "", foot }: {
  /** "For" on a card, "Venture" in the Chat header. */
  prefix: string; label: string; heading: string; choices: Choice[]; current: string | null; disabled?: boolean;
  onPick: (id: string | null) => void; className?: string; foot?: string;
}) {
  const [anchor, setAnchor] = useState<DOMRect | null>(null);
  // One Tab stop in the list (the current venture, else the first); arrows, Home and End move between the options,
  // Enter or Space picks (fix round 1, M2: the radiogroup keyboard pattern with a roving tabindex).
  const at = choices.findIndex((c) => c.id === current);
  const tabStop = at >= 0 ? at : 0;
  const roam = (e: KeyboardEvent<HTMLDivElement>) => {
    const items = [...e.currentTarget.querySelectorAll<HTMLButtonElement>("[role=radio]")];
    const i = items.indexOf(document.activeElement as HTMLButtonElement);
    const next = e.key === "ArrowDown" || e.key === "ArrowRight" ? (i + 1) % items.length
      : e.key === "ArrowUp" || e.key === "ArrowLeft" ? (i - 1 + items.length) % items.length
      : e.key === "Home" ? 0 : e.key === "End" ? items.length - 1 : null;
    if (next === null || !items.length) return;
    e.preventDefault();
    items.forEach((b, k) => { b.tabIndex = k === next ? 0 : -1; });
    items[next].focus();
  };
  return (
    <>
      <button type="button" className={`venture-pick ${className}`} disabled={disabled} aria-haspopup="dialog"
        aria-label={`${prefix}: ${label}. Change the venture`}
        onClick={(e) => setAnchor(e.currentTarget.getBoundingClientRect())}>
        <span className="muted">{prefix}:</span><b>{label}</b><Icon name="down" size={14} />
      </button>
      {anchor && createPortal(
        <Overlay label={heading} anchor={anchor} placement="below-start" onClose={() => setAnchor(null)} className="chat-model-menu venture-menu"
          initialFocus="[role=radio][tabindex='0']">
          <p className="ch-eyebrow">{heading.toUpperCase()}</p>
          <div role="radiogroup" aria-label={heading} onKeyDown={roam}>
            {choices.map((c, i) => (
              <button key={c.id ?? "shared"} type="button" role="radio" aria-checked={c.id === current}
                tabIndex={i === tabStop ? 0 : -1}
                className={`menu-item chat-model${c.id === current ? " on" : ""}`}
                onClick={() => { setAnchor(null); if (c.id !== current) onPick(c.id); }}>
                <span className="grow">{c.title}</span>{c.id === current && <Icon name="checkOk" size={16} />}
              </button>
            ))}
          </div>
          {foot && <p className="meta chat-model-foot">{foot}</p>}
        </Overlay>,
        document.body,
      )}
    </>
  );
}

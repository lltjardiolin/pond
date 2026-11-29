// Browser storage that belongs to one person (unsent words, a question waiting for the 07:00/18:00 run, when the orchestrator
// was last seen on this device). Every key carries the signed-in person's id from /auth/status, and everything is
// removed on sign-out and when the session ends (401), so the next person in the same tab never sees it.

// "uacc-pending-<session>" is Composer.tsx's unconfirmed agent message (the words and its command id): sessionStorage,
// one per session, and never left behind for the next person either.
const PREFIXES = ["uacc-loki-held:", "uacc-loki-restore:", "uacc-chat-voice-restore:", "uacc-loki-last-visible:", "uacc-pending-",
  "uacc-last-thread"];  // The orchestrator's last open conversation (keyed per person; also the older unkeyed name)
// Not in PREFIXES, so it survives sign-out: "uacc-lead-no:<person>" (Release 3.4), the Mail threads that person answered
// "Not a lead" on. Opaque thread keys only, and keyed by the person's id, so the next person never sees it.
let person: string | null = null;

/** Set from /auth/status (user_id); null when signed out. */
export const setPerson = (id: string | null) => { person = id; };

/** The signed-in person's id (null when signed out): whose calendar a mark names is said against it. */
export const currentPerson = () => person;

/** The storage key for this person, or null when nobody is signed in (then nothing is stored). */
export const personKey = (base: string) => (person ? `${base}:${person}` : null);

const stores = (): Storage[] => {
  const out: Storage[] = [];
  try { out.push(sessionStorage); } catch { /* blocked */ }
  try { out.push(localStorage); } catch { /* blocked */ }
  return out;
};

export function readKey(kind: "session" | "local", base: string): string | null {
  const k = personKey(base);
  if (!k) return null;
  try { return (kind === "session" ? sessionStorage : localStorage).getItem(k); } catch { return null; }
}

export function writeKey(kind: "session" | "local", base: string, value: string | null) {
  const k = personKey(base);
  if (!k) return;
  try {
    const s = kind === "session" ? sessionStorage : localStorage;
    if (value === null) s.removeItem(k); else s.setItem(k, value);
  } catch { /* blocked */ }
}

/** Remove every per-person entry (any person) from both storages: sign-out and an ended session. */
export function clearPersonal() {
  for (const s of stores()) {
    try {
      const keys: string[] = [];
      for (let i = 0; i < s.length; i++) { const k = s.key(i); if (k && PREFIXES.some((p) => k.startsWith(p))) keys.push(k); }
      keys.forEach((k) => s.removeItem(k));
      // The unkeyed names of fix round 1, in case an older build left them.
      ["uacc-chat-voice-restore", "uacc-loki-last-visible"].forEach((k) => s.removeItem(k));
    } catch { /* blocked */ }
  }
}

// Per-device settings: not tied to a person and kept across sign-outs (today only Appearance, src/appearance.ts).
// Unkeyed names that never start with a PREFIXES entry, so clearPersonal leaves them alone.
export function readDevice(name: string): string | null {
  try { return localStorage.getItem(name); } catch { return null; }
}

export function writeDevice(name: string, value: string | null) {
  try {
    if (value === null) localStorage.removeItem(name); else localStorage.setItem(name, value);
  } catch { /* blocked: the choice lasts until the page closes */ }
}

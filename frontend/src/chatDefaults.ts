// The models new chats start with, picked in Settings → Chat. Kept on this device only (there is no server setting);
// a chat remembers its own models on the server once it exists.
import type { ChatEngine, ChatEngines } from "./api";

const KEY = "uacc-chat-models";

export function savedModels(): Partial<Record<ChatEngine, string>> {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    return typeof v === "object" && v ? v : {};
  } catch { return {}; }
}

export function saveModel(engine: ChatEngine, model: string) {
  try { localStorage.setItem(KEY, JSON.stringify({ ...savedModels(), [engine]: model })); } catch { /* storage may be blocked */ }
}

/** The model a new chat starts with: the saved pick while the engine still offers it, else the server default. */
export function startModel(engine: ChatEngine, engines: ChatEngines | null): string | null {
  if (!engines) return null;
  const saved = savedModels()[engine];
  return saved && engines[engine].models.includes(saved) ? saved : engines[engine].default;
}

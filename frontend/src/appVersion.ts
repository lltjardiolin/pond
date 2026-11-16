import { orchName } from "./orchestrator.ts";
// Release 3.6.2 Task 2: "A new version of Pond is ready." iOS keeps a home-screen app's old page alive after a deploy;
// when it comes back to the front, the app asks the server which build it serves (GET /api/v2/version) and, if that
// differs from its own, offers Update (a reload). It never reloads by itself: the owner may be typing. Pure helpers, kept
// apart from the shell so `npm run check` tests them (scripts/check-app-version.ts).

/** At most one check per minute (visibilitychange and focus often fire together). */
export const CHECK_EVERY_MS = 60_000;

const PLAIN_ASSET = /^\/assets\/([A-Za-z0-9_-][A-Za-z0-9_.-]*\.js)$/;

/** The build id from a module script's src: its file name when it is a same-origin /assets/<name>.js (the built app),
 * else null (the dev page's /src/main.tsx, anything else). The server reads the same name from index.html. */
export function buildFromSrc(src: string | null | undefined, origin: string): string | null {
  if (!src) return null;
  try {
    const url = new URL(src, origin);
    if (url.origin !== new URL(origin).origin) return null;
    return PLAIN_ASSET.exec(url.pathname)?.[1] ?? null;
  } catch {
    return null;
  }
}

/** This page's own build id (its module script), or null on the dev page. */
export function ownBuild(): string | null {
  const scripts = Array.from(document.querySelectorAll<HTMLScriptElement>('script[type="module"][src]'));
  for (const s of scripts) {
    const id = buildFromSrc(s.src, location.origin);
    if (id) return id;
  }
  return null;
}

/** Whether the bar shows: both builds known and different. Equal (the page after Update) or null never shows it. */
export function newVersion(own: string | null, server: unknown): boolean {
  return typeof own === "string" && own !== "" && typeof server === "string" && server !== "" && server !== own;
}

/** The Update button. An orchestrator run survives a reload (Release 3.6), so the bar says so instead of waiting for it. */
export const updateLabel = (orchLive: boolean): string => (orchLive ? `Update (${orchName()} keeps working)` : "Update");

/** One check, throttled: the first call asks, then at most one per CHECK_EVERY_MS (a failed request counts too).
 * Resolves true/false (bar or no bar) when it asked and got an answer, null when it did not ask or the request failed
 * (the bar stays as it was). A page with no build of its own never asks. */
export function createVersionCheck({ own, now, fetchBuild }: {
  own: string | null; now: () => number; fetchBuild: () => Promise<unknown>;
}): () => Promise<boolean | null> {
  let last = -Infinity;
  return async () => {
    if (!own) return null;
    const t = now();
    if (t - last < CHECK_EVERY_MS) return null;
    last = t;
    try {
      const body = await fetchBuild();
      const build = body && typeof body === "object" ? (body as { build?: unknown }).build : undefined;
      return newVersion(own, build);
    } catch {
      return null;
    }
  };
}

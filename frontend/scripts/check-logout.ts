// Focused check for sign-out (Release 3.4): `node scripts/check-logout.ts`. Logout is a signed-in route, so an
// already-dead session answers 401; the sign-out must still finish. Other failures still throw.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { ApiError, logout } from "../src/api.ts";

const calls: string[] = [];
function answer(status: number) {
  globalThis.fetch = (async (path: string, init?: RequestInit) => {
    calls.push(`${init?.method} ${path}`);
    return new Response(JSON.stringify(status === 200 ? { ok: true } : { detail: "sign in required" }), { status });
  }) as typeof fetch;
}

answer(200);
await logout();
answer(401);
await logout();  // already signed out: done, no throw
assert.deepEqual(calls, ["POST /api/v2/auth/logout", "POST /api/v2/auth/logout"]);
answer(500);
await assert.rejects(logout(), (e: unknown) => e instanceof ApiError && e.status === 500);
answer(403);
await assert.rejects(logout(), (e: unknown) => e instanceof ApiError && e.status === 403);
console.log("check-logout: ok");

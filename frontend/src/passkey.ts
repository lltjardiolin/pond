// WebAuthn ceremonies. User verification (Face ID / Touch ID / device PIN) is required server-side.
import { startAuthentication, startRegistration } from "@simplewebauthn/browser";
import { api, ApiError } from "./api";

export async function registerPasskey(label: string, bootstrapToken?: string, inviteToken?: string) {
  const { challenge_id, options } = await api.post<{ challenge_id: string; options: string }>(
    "/api/v2/auth/register/options", { bootstrap_token: bootstrapToken, invite_token: inviteToken });
  const credential = await startRegistration({ optionsJSON: JSON.parse(options) });
  await api.post("/api/v2/auth/register/verify",
    { challenge_id, credential, label, bootstrap_token: bootstrapToken, invite_token: inviteToken });
}

export async function signInWithPasskey() {
  const { challenge_id, options } = await api.post<{ challenge_id: string; options: string }>(
    "/api/v2/auth/login/options");
  const credential = await startAuthentication({ optionsJSON: JSON.parse(options) });
  await api.post("/api/v2/auth/login/verify", { challenge_id, credential });
}

/** Confirm with any of the owner's passkeys; opens a 10-minute verified window on this session. */
export async function stepUp() {
  const { challenge_id, options } = await api.post<{ challenge_id: string; options: string }>("/api/v2/auth/stepup/options");
  const credential = await startAuthentication({ optionsJSON: JSON.parse(options) });
  await api.post("/api/v2/auth/stepup/verify", { challenge_id, credential });
}

export const needsStepUp = (e: unknown) =>
  e instanceof ApiError && e.status === 401 && typeof e.detail === "object" && e.detail !== null
  && (e.detail as { step_up_required?: boolean }).step_up_required === true;

/** Run fn; if the server asks for a recent passkey check, do it once and retry. */
export async function withStepUp<T>(fn: () => Promise<T>): Promise<T> {
  try {
    return await fn();
  } catch (e) {
    if (!needsStepUp(e)) throw e;
    await stepUp();
    return fn();
  }
}

// Phone push for this browser (spec 14.1). Turn on = ask the browser's permission, subscribe with the server's VAPID
// key, POST the subscription; Turn off = unsubscribe here and DELETE it on the server. The subscription itself lives
// in the browser's push manager, never in app storage.
import { api } from "./api";
import { keyBytes, sameKey } from "./mailText";

export const pushSupported = () =>
  typeof window !== "undefined" && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

/** The app's service worker (registered by main.tsx in production; registered here when it is not yet). */
async function registration(): Promise<ServiceWorkerRegistration> {
  // `ready` waits for an active worker: on a first visit the registration exists while the worker still installs,
  // and pushManager.subscribe would reject then.
  if (!(await navigator.serviceWorker.getRegistration("/"))) await navigator.serviceWorker.register("/sw.js");
  return navigator.serviceWorker.ready;
}

export async function currentSubscription(): Promise<PushSubscription | null> {
  if (!pushSupported()) return null;
  const reg = await navigator.serviceWorker.getRegistration("/");
  return reg ? reg.pushManager.getSubscription() : null;
}

export class PushRefused extends Error {}

/** Ask permission (inside the tap), subscribe with `key` and register this device on the server. */
export async function turnOn(key: string): Promise<void> {
  const permission = await Notification.requestPermission();
  if (permission !== "granted") {
    throw new PushRefused(permission === "denied"
      ? "Notifications are blocked for this app. Allow them in the browser or phone settings, then tap Turn on again."
      : "Notifications were not allowed. Tap Turn on again and choose Allow.");
  }
  const reg = await registration();
  const bytes = keyBytes(key);
  let sub = await reg.pushManager.getSubscription();
  // A subscription made with another server key (the key was replaced) would never receive anything.
  if (sub && !sameKey(sub.options.applicationServerKey, bytes)) { await sub.unsubscribe(); sub = null; }
  sub ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes });
  try {
    await api.post("/api/v2/push/subscription", sub.toJSON());
  } catch (e) {
    await sub.unsubscribe().catch(() => undefined);  // the server did not take it: leave nothing half on
    throw e;
  }
}

/** Unsubscribe this browser and remove its subscription on the server (all of this device's when none is known). */
export async function turnOff(): Promise<void> {
  const sub = await currentSubscription();
  const endpoint = sub?.endpoint;
  if (sub) await sub.unsubscribe().catch(() => undefined);
  await api.del("/api/v2/push/subscription", endpoint ? { endpoint } : {});
}

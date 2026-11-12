// App-shell service worker. It caches only static UI files so the app opens offline with a
// "disconnected" banner. API responses are never cached: agent data must always be live (PRD 7.2).
const CACHE = "uacc-shell-v12";  // v12: Pond look and icons (theme-init.js before first paint); v11: badge, renewal
const SHELL = ["/", "/manifest.webmanifest", "/theme-init.js", "/icons/icon-192.png", "/icons/icon-512.png", "/icons/apple-touch-icon.png", "/icons/badge-96.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/api/")) {
    return; // network only
  }
  if (event.request.mode === "navigate") {
    event.respondWith(fetch(event.request).catch(() => caches.match("/")));
    return;
  }
  // theme-init.js too, so a pinned Dark/Light also holds when the app opens offline.
  if (url.pathname.startsWith("/assets/") || url.pathname.startsWith("/icons/") || url.pathname === "/theme-init.js") {
    event.respondWith(
      caches.match(event.request).then((hit) =>
        hit || fetch(event.request).then((resp) => {
          if (resp.ok) caches.open(CACHE).then((c) => c.put(event.request, resp.clone()));
          return resp;
        })),
    );
  }
});

// Phone push (Release 3). The payload carries counts and kinds only ("3 new: 2 agent replies, 1 card") and a
// same-origin deep link; nothing else is ever shown.
function sameOriginPath(raw) {
  try {
    const url = new URL(raw || "/", self.location.origin);
    return url.origin === self.location.origin ? url.pathname + url.search + url.hash : "/";
  } catch {
    return "/";
  }
}

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = {};
  }
  const title = typeof data.title === "string" && data.title ? data.title : "Pond";
  const body = typeof data.body === "string" ? data.body : "";
  event.waitUntil(self.registration.showNotification(title, {
    body,
    tag: typeof data.tag === "string" ? data.tag : "uacc",
    renotify: true,
    icon: "/icons/icon-192.png",
    badge: "/icons/badge-96.png",  // Android draws the badge as a one-colour mask: white glyph on transparent
    data: { url: sameOriginPath(data.url) },
    actions: [{ action: "mute", title: "Mute 1 hour" }],
  }));
});

// "HH:MM" in the device's own time zone.
function muteClock(iso) {
  const d = new Date(typeof iso === "string" ? iso : Date.now() + 3600000);
  if (Number.isNaN(d.getTime())) return "an hour from now";
  return d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  if (event.action === "mute") {
    // The server holds pushes for an hour (like quiet hours), then sends one summary. Same-origin POST with the
    // session cookie and the app's request header; nothing is opened.
    // A short confirming notification on success; on failure (signed out, offline) the app opens on
    // Settings -> Notifications so the tap is never silently lost.
    event.waitUntil(fetch("/api/v2/push/mute", {
      method: "POST", credentials: "same-origin",
      headers: { "content-type": "application/json", "x-uacc-request": "1" },
      body: JSON.stringify({ minutes: 60 }),
    }).then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
      .then((prefs) => self.registration.showNotification("Muted for an hour", {
        body: `Notifications wait until ${muteClock(prefs && prefs.muted_until)}, then one summary.`,
        tag: "uacc-mute", icon: "/icons/icon-192.png", badge: "/icons/badge-96.png",
        data: { url: "/#settings?section=notifications" },
      }))
      .catch(() => self.clients.openWindow(new URL("/#settings?section=notifications", self.location.origin).href)));
    return;
  }
  const path = sameOriginPath(event.notification.data && event.notification.data.url);
  const target = new URL(path, self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((wins) => {
      const open = wins.find((w) => new URL(w.url).origin === self.location.origin);
      if (open) {  // focus the app that is already open and take it to the screen
        return open.focus().then(() => open.navigate(target)).catch(() => self.clients.openWindow(target));
      }
      return self.clients.openWindow(target);
    }),
  );
});

// The push service replaced this browser's subscription (keys rotated or expired): subscribe again with the same
// server key and tell the server, so pushes keep arriving without opening Settings. Signed out -> the POST fails
// and nothing else happens; Settings -> Notifications shows "Off" and Turn on fixes it.
self.addEventListener("pushsubscriptionchange", (event) => {
  const old = event.oldSubscription;
  const key = old && old.options ? old.options.applicationServerKey : null;
  if (!key) return;
  event.waitUntil(
    self.registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key })
      .then((sub) => fetch("/api/v2/push/subscription", {
        method: "POST", credentials: "same-origin",
        headers: { "content-type": "application/json", "x-uacc-request": "1" },
        body: JSON.stringify(sub.toJSON()),
      }))
      .catch(() => undefined),
  );
});

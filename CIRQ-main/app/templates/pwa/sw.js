/* CIRQ service worker. Generated for deploy {{ version }}; a new deploy produces a new worker and phones pick it up on their own.

   What it does:
     - saves the app's own small static files (stylesheets, main script, icons) and an offline page when the app is installed;
     - opens pages from the network as normal, and shows the offline page if the server can't be reached;
     - serves stylesheets/scripts network-first (always fresh when online, cached copy when not) and images/icons from cache;
     - shows device notifications (messages, likes, follows, event updates) when the server pushes one, even if CIRQ is closed,
       and opens the right page when the person taps it.

   What it never does (this is deliberate, it keeps people's accounts private on shared phones):
     - cache a page, an API answer, a chat, a form or anything that belongs to a logged-in person;
     - touch requests to other sites (photos, videos, fonts, live streams) or anything that isn't a plain GET. */
"use strict";

const VERSION = {{ version|tojson }};
const STATIC_CACHE = `cirq-static-${VERSION}`;
const OFFLINE_URL = {{ offline_url|tojson }};
const PRECACHE = {{ precache|tojson }};
const NETWORK_TIMEOUT_MS = 4000;

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(STATIC_CACHE);
    await Promise.all(PRECACHE.map(async (url) => {
      const res = await fetch(new Request(url, { cache: "reload" }));       // "reload" skips the browser's HTTP cache, so a new version never saves stale files
      if (!res.ok) throw new Error(`${url} returned ${res.status}`);        // fail the whole install rather than run half-installed
      await cache.put(url, res);
    }));
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith("cirq-") && key !== STATIC_CACHE) await caches.delete(key);   // drop the previous version's files
    }
    if (self.registration.navigationPreload) await self.registration.navigationPreload.enable();   // start the page request while the worker wakes up
    await self.clients.claim();
  })());
});

self.addEventListener("message", (event) => {
  if (!event.data) return;
  if (event.data.type === "SKIP_WAITING") self.skipWaiting();              // the person tapped "Update"
  if (event.data.type === "CLEAR_CACHES") event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k.startsWith("cirq-")).map((k) => caches.delete(k)))));
});

/* ---------- device notifications ---------- */
const NOTIFICATION_ICON = {{ url_for('static', filename='images/icon-192.png')|tojson }};

self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (_) { data = { body: event.data ? event.data.text() : "" }; }
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    // Open pages get a message so they can show it inside the app (and refresh badges).
    windows.forEach((w) => w.postMessage({ type: "PUSH", title: data.title, body: data.body, url: data.url, kind: data.kind, count: data.count }));
    if (typeof data.count === "number" && self.navigator && self.navigator.setAppBadge) {      // number on the installed app's icon
      try { await (data.count > 0 ? self.navigator.setAppBadge(data.count) : self.navigator.clearAppBadge()); } catch (_) { /* not supported here */ }
    }
    // If the person is looking at CIRQ right now, don't put a pop-up on top of what they're already seeing (the test button is the exception).
    if (windows.some((w) => w.visibilityState === "visible" && w.focused) && data.kind !== "test") return;
    const options = { body: data.body || "", icon: data.icon || NOTIFICATION_ICON, badge: NOTIFICATION_ICON, data: { url: data.url || "/notifications" }, timestamp: Date.now() };
    if (data.tag) { options.tag = data.tag; options.renotify = true; }       // a newer message in the same chat replaces the older pop-up but still alerts
    await self.registration.showNotification(data.title || "CIRQ", options);
  })());
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  let target;
  try { target = new URL((event.notification.data && event.notification.data.url) || "/notifications", self.location.origin); } catch (_) { return; }
  if (target.origin !== self.location.origin) return;                        // a pop-up can only ever open CIRQ itself
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of windows) {                                               // CIRQ is already open somewhere: use that window
      try { await w.focus(); if ("navigate" in w) await w.navigate(target.href); return; } catch (_) { /* try the next one */ }
    }
    if (self.clients.openWindow) await self.clients.openWindow(target.href);
  })());
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET" || req.headers.has("range")) return;             // posts, uploads and video ranges go straight to the network
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;                          // other sites are never touched

  if (req.mode === "navigate") {
    event.respondWith(page(event));
  } else if (url.pathname.startsWith("/static/")) {
    // A link with ?v=<file time> never changes its content (a changed file gets a new address), so it is served straight from
    // the saved copy with no network wait at all. Only un-versioned links still check the network first.
    event.respondWith(url.searchParams.has("v") ? cacheFirst(req)
      : /\.(css|js)$/.test(url.pathname) ? networkFirst(req) : staleWhileRevalidate(event, req));
  }
  // everything else (API calls, polling, chat, uploads, auth) is not handled here at all: it behaves exactly as without a service worker
});

async function page(event) {
  try {
    const preloaded = await event.preloadResponse;
    const res = preloaded || await fetch(event.request);
    if ([502, 503, 504].includes(res.status)) return (await offlinePage()) || res;      // the server is down or still starting up
    return res;
  } catch (_) {
    return (await offlinePage()) || new Response("CIRQ can't be reached right now.", { status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" } });
  }
}

async function offlinePage() {
  return (await caches.open(STATIC_CACHE)).match(OFFLINE_URL);
}

function withTimeout(promise, ms) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("timeout")), ms);
    promise.then((v) => { clearTimeout(timer); resolve(v); }, (e) => { clearTimeout(timer); reject(e); });
  });
}

async function cacheFirst(req) {
  const cache = await caches.open(STATIC_CACHE);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res && res.ok) cache.put(req, res.clone());
  return res;
}

async function networkFirst(req) {
  const cache = await caches.open(STATIC_CACHE);
  try {
    const res = await withTimeout(fetch(req), NETWORK_TIMEOUT_MS);
    if (res.status === 200) cache.put(req, res.clone());
    return res;
  } catch (error) {
    const saved = await cache.match(req, { ignoreSearch: true });
    if (saved) return saved;
    throw error;
  }
}

async function staleWhileRevalidate(event, req) {
  const cache = await caches.open(STATIC_CACHE);
  const saved = await cache.match(req);
  const refresh = fetch(req).then((res) => { if (res.status === 200) cache.put(req, res.clone()); return res; }).catch(() => null);
  event.waitUntil(refresh);
  return saved || (await refresh) || Response.error();
}

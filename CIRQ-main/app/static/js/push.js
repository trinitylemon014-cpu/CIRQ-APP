/* Device notifications: pop-ups on this phone / computer / installed app, even when CIRQ is closed.
   Everything is progressive: where a browser can't do it, the card explains why and the rest of CIRQ works as before.
   Needs: <meta name="cirq-vapid" content="PUBLIC KEY" data-uid="USER ID"> (only rendered when the server has push keys set up). */
(() => {
  "use strict";
  const meta = document.querySelector('meta[name="cirq-vapid"]');
  if (!meta || !meta.content) return;
  const KEY = meta.content, UID = meta.dataset.uid || "";
  const $ = (sel, scope = document) => scope.querySelector(sel);
  const $$ = (sel, scope = document) => [...scope.querySelectorAll(sel)];
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (_) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) { /* private mode */ } },
    del(k) { try { localStorage.removeItem(k); } catch (_) { /* private mode */ } },
  };
  // Remembered per person, so someone else signing in on a shared phone is never switched on without choosing it.
  const MINE = "cirq.push." + UID, SYNCED = "cirq.push.synced." + UID, SNOOZE = "cirq.push.snooze." + UID;
  const mq = (q) => { try { return window.matchMedia(q).matches; } catch (_) { return false; } };
  const standalone = () => mq("(display-mode: standalone)") || mq("(display-mode: window-controls-overlay)") || window.navigator.standalone === true;
  const ios = () => /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const toast = (m, kind) => { if (window.CIRQ && window.CIRQ.toast) window.CIRQ.toast(m, kind || "ok"); };
  const call = (url, json) => window.CIRQ.api(url, { json: json || {} });

  const TEXT = {
    on: "On for this device. You'll get a pop-up for messages, likes, follows and event updates, even when CIRQ is closed.",
    off: "Get a pop-up when someone messages you, likes your post or follows you, even when CIRQ is closed.",
    denied: "Notifications are blocked for CIRQ. Allow them in your browser or phone settings (the lock or tune icon next to the address), then come back.",
    unsupported: "This browser can't show notifications. Try Chrome, Edge, Firefox or Safari, or install the CIRQ app.",
    "ios-install": "On iPhone and iPad, first add CIRQ to your Home Screen (Share, then Add to Home Screen). Open CIRQ from there and turn notifications on.",
    checking: "Checking…",
  };

  function keyBytes() {                                              // the server's public key as the browser wants it
    const pad = "=".repeat((4 - (KEY.length % 4)) % 4), raw = atob((KEY + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }
  const sameKey = (sub) => {
    const have = sub && sub.options && sub.options.applicationServerKey;
    if (!have) return true;                                          // can't tell: assume fine
    const a = new Uint8Array(have), b = keyBytes();
    return a.length === b.length && a.every((v, i) => v === b[i]);
  };
  async function worker() {                                          // the page's service worker (registered by pwa.js)
    return Promise.race([navigator.serviceWorker.ready, new Promise((_, no) => setTimeout(() => no(new Error("The app isn't ready yet. Reload the page and try again.")), 8000))]);
  }
  async function liveSubscription() {
    try { const reg = await worker(); return { reg, sub: await reg.pushManager.getSubscription() }; } catch (_) { return { reg: null, sub: null }; }
  }
  async function register(sub) {                                     // tell the server about this device
    await call("/api/push/subscribe", sub.toJSON());
    store.set(MINE, sub.endpoint); store.set(SYNCED, String(Date.now()));
  }

  async function state() {
    if (ios() && !standalone() && !supported) return "ios-install";
    if (!supported) return "unsupported";
    if (Notification.permission === "denied") return "denied";
    if (Notification.permission !== "granted" || !store.get(MINE)) return "off";
    const { sub } = await liveSubscription();
    return sub ? "on" : "off";
  }
  async function render() {
    const st = await state();
    $$("[data-push-card]").forEach((card) => {
      card.dataset.state = st;
      const text = $("[data-push-text]", card); if (text) text.textContent = TEXT[st] || "";
      const show = (sel, on) => $$(sel, card).forEach((el) => { el.hidden = !on; });
      show("[data-push-on]", st === "off"); show("[data-push-off]", st === "on"); show("[data-push-extra]", st === "on");
      if (card.hasAttribute("data-push-banner")) card.hidden = !(st === "off" && Number(store.get(SNOOZE) || 0) < Date.now());   // the invitation only shows while it is useful
    });
  }

  async function enable(button) {
    if (button) button.disabled = true;
    try {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") { await render(); if (permission === "denied") toast("Notifications were blocked.", "error"); return; }
      const { reg, sub: old } = await liveSubscription();
      if (!reg) throw new Error("The app isn't ready yet. Reload the page and try again.");
      let sub = old;
      if (sub && !sameKey(sub)) { await sub.unsubscribe(); sub = null; }
      if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes() });
      await register(sub);
      toast("Notifications are on for this device.");
    } catch (err) { toast(err.message || "Couldn't turn notifications on.", "error"); }
    finally { if (button) button.disabled = false; await render(); }
  }
  async function disable(button) {
    if (button) button.disabled = true;
    try {
      const { sub } = await liveSubscription();
      store.del(MINE);                                               // remembered first, so a failure below can't turn it back on by itself
      if (sub) { try { await call("/api/push/unsubscribe", { endpoint: sub.endpoint }); } catch (_) { /* the server drops dead devices on its own */ } await sub.unsubscribe(); }
      toast("Notifications are off for this device.", "info");
    } catch (err) { toast(err.message || "Couldn't turn notifications off.", "error"); }
    finally { if (button) button.disabled = false; await render(); }
  }
  async function test(button) {
    if (button) button.disabled = true;
    try { await call("/api/push/test"); toast("Test sent. It should pop up in a moment.", "info"); }
    catch (err) { toast(err.message || "The test didn't go through.", "error"); }
    finally { if (button) setTimeout(() => { button.disabled = false; }, 4000); }
  }

  document.addEventListener("click", (event) => {
    const hit = (sel) => event.target.closest(sel);
    let el;
    if ((el = hit("[data-push-on]"))) enable(el);
    else if ((el = hit("[data-push-off]"))) disable(el);
    else if ((el = hit("[data-push-test]"))) test(el);
    else if (hit("[data-push-dismiss]")) { store.set(SNOOZE, String(Date.now() + 14 * 86400000)); render(); }
  });

  // Logging out: hand the server this device's address, so the next person on a shared phone never gets this account's pop-ups.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form || !form.action || !/\/logout\/?$/.test(new URL(form.action, location.href).pathname)) return;
    const endpoint = store.get(MINE);
    if (!endpoint || form.querySelector('[name="push_endpoint"]')) return;
    const field = document.createElement("input"); field.type = "hidden"; field.name = "push_endpoint"; field.value = endpoint; form.append(field);
  }, true);

  // A message from the service worker while CIRQ is open: show it inside the app (the OS pop-up is skipped while you're looking at CIRQ).
  if ("serviceWorker" in navigator) navigator.serviceWorker.addEventListener("message", (event) => {
    const d = event.data;
    if (!d || d.type !== "PUSH" || document.visibilityState !== "visible") return;
    if (d.kind === "message" && d.url && location.pathname === d.url) return;       // you're already in that chat
    toast((d.title ? d.title + ": " : "") + (d.body || ""), "info");
  });

  // Quietly keep this device linked: re-create the subscription if the browser dropped it, and refresh the server's copy now and then.
  async function keepLinked() {
    if (!supported || Notification.permission !== "granted" || !store.get(MINE)) return;          // only for a person who turned it on here
    try {
      const { reg, sub: old } = await liveSubscription();
      if (!reg) return;
      let sub = old;
      if (sub && !sameKey(sub)) { await sub.unsubscribe(); sub = null; }
      if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes() });
      if (store.get(MINE) !== sub.endpoint || Date.now() - Number(store.get(SYNCED) || 0) > 12 * 3600 * 1000) await register(sub);
    } catch (_) { /* try again on the next page */ }
  }

  render();
  keepLinked();
})();

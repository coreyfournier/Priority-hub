// Priority Hub's service worker: keeps the page's own files, so the app opens when the server can't be reached and
// Notes work offline (see "notes on this device" in app.js). Network first, so a new version shows up on the next load
// as before; the kept copy is used only when the server doesn't answer within NETWORK_MS or the proxy says it's down
// (5xx). Nothing under api/ is touched: data always comes from the server. Nor oauth2/: the sign-in gate's pages (its
// sign-in round trip can take longer than NETWORK_MS, and the kept page must never stand in for it).
const CACHE = "priority-hub-v1";
const SHELL = ["./", "index.html", "app.js", "style.css", "manifest.webmanifest", "vendor/milkdown.js",
  "vendor/milkdown.css", "icons/icon-192.png"];
const NETWORK_MS = 5000;

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url), scope = new URL(self.registration.scope);
  if (url.origin !== scope.origin || !url.pathname.startsWith(scope.pathname)) return;
  const rel = url.pathname.slice(scope.pathname.length);
  if (rel.startsWith("api/") || rel.startsWith("oauth2/")) return;
  e.respondWith(page(req));
});

async function page(req) {
  const cache = await caches.open(CACHE);
  const key = req.mode === "navigate" ? new URL("./", self.registration.scope).href : req;  // every page is index.html
  const net = fetch(req).then(res => {
    if (res.status === 200) cache.put(key, res.clone()).catch(() => {});
    return res;
  });
  const slow = new Promise(resolve => setTimeout(() => resolve(null), NETWORK_MS));
  try {
    const res = await Promise.race([net, slow]);
    if (res && res.status < 500) return res;
  } catch { /* no answer: the kept copy */ }
  const hit = await cache.match(key, { ignoreSearch: true });
  if (hit) return hit;
  return net;  // nothing kept: wait for the server after all
}

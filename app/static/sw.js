// ヤマシッペ（スマホ）を圏外でも動かす仕組み。
// ・画面と地図の部品：つながれば新しいものを取り、圏外なら保存したものを使う
// ・地図タイル：一度取ったものは保存して、次からはそれを使う
// ・スマホに持っていくデータ（境界・杭・等高線・公図）：つながれば新しいもの、圏外なら保存したもの
const CORE = "yamashippe-core-v4";  // 画面や部品を変えたら、数字を上げる（スマホが新しいものに入れ替える）
const TILES = "yamashippe-tiles";
const CORE_FILES = ["/m", "/static/vendor/maplibre-gl.js", "/static/vendor/maplibre-gl.css",
  "/manifest.webmanifest", "/static/icon-192.png", "/static/icon-512.png", "/static/icon-maskable-192.png", "/static/icon-maskable-512.png"];
const DATA_KEY = "/offline/mobile-data.json";

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CORE).then(c => c.addAll(CORE_FILES)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => e.waitUntil(
  caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith("yamashippe-core-") && k !== CORE).map(k => caches.delete(k))))
    .then(() => self.clients.claim())));

// つながるなら新しいもの。圏外・電波が弱くて時間がかかるときは、保存したもの
async function networkFirst(req, cacheName, key = req, waitMs = 4000) {
  const cache = await caches.open(cacheName);
  try {
    const res = await Promise.race([
      fetch(req),
      new Promise((_, ng) => setTimeout(() => ng(new Error("timeout")), waitMs)),
    ]);
    if (res.ok) cache.put(key, res.clone());
    return res;
  } catch (err) {
    const hit = await cache.match(key);
    if (hit) return hit;
    throw err;
  }
}

async function cacheFirst(req) {
  const cache = await caches.open(TILES);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok) cache.put(req, res.clone());
  return res;
}

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin || e.request.method !== "GET") return;
  if (url.pathname.startsWith("/tiles/")) e.respondWith(cacheFirst(e.request));
  else if (url.pathname.startsWith("/overlay/")) e.respondWith(networkFirst(e.request, TILES, url.pathname, 8000));
  else if (url.pathname === "/api/mobile/data") e.respondWith(networkFirst(e.request, CORE, DATA_KEY, 6000));
  else if (CORE_FILES.includes(url.pathname)) e.respondWith(networkFirst(e.request, CORE, url.pathname));
});

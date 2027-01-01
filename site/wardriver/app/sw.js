// Offline copy of the Wardriver page.
//
// The network always comes first, so a new version of the page is never held back by this
// cache: it is only a fallback for when the site cannot be reached (no signal, outage) or is
// very slow. It handles two things and leaves everything else (the API, map tiles, status.json)
// to the browser:
//   1. the page itself, under this folder
//   2. the MapLibre script and stylesheet, in ../vendor/
//
// To retire this worker, publish a version of this file that unregisters itself.

const CACHE = 'wardriver-app-v40';
const SCOPE = self.registration.scope;                       // e.g. https://loraaprs.io/wardriver/app/
const MAPLIBRE = /\/vendor\/maplibre-gl-[^/]+\/maplibre-gl\.(js|css)$/;
const SLOW_MS = 4000;                                        // serve the saved copy if the network takes longer than this

self.addEventListener('install', e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.add(SCOPE)).catch(() => {}));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k.startsWith('wardriver-app-') && k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// The page tells us which library files it uses, so they are saved on the first visit.
self.addEventListener('message', e => {
  const urls = ((e.data && e.data.cache) || []).filter(u => typeof u === 'string' && MAPLIBRE.test(new URL(u, SCOPE).pathname));
  if (!urls.length) return;
  e.waitUntil(caches.open(CACHE).then(c => Promise.all(urls.map(async u => {
    if (await c.match(u, { ignoreVary: true })) return;
    try { await c.add(u); } catch (err) { /* try again on a later visit */ }
  }))));
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (MAPLIBRE.test(url.pathname)) e.respondWith(cacheFirst(req));
  else if (url.href.startsWith(SCOPE)) e.respondWith(networkFirst(req));
});

// Saving a copy must never be able to break loading the page.
function save(cache, key, res) {
  try { cache.put(key, res.clone()).catch(() => {}); } catch (err) { /* ignore */ }
}

async function networkFirst(req) {
  const cache = await caches.open(CACHE);
  const saved = (await cache.match(req, { ignoreSearch: true }))
             || (req.mode === 'navigate' ? await cache.match(SCOPE, { ignoreSearch: true }) : undefined);
  const net = fetch(req).then(res => { if (res.status === 200) save(cache, req, res); return res; });
  if (!saved) return net;
  const slow = new Promise(done => setTimeout(() => done(saved), SLOW_MS));
  // A failed or error response falls back to the saved copy; a slow one does too, while the fresh copy still updates the cache.
  return Promise.race([net.then(res => (res.ok ? res : saved), () => saved), slow]);
}

async function cacheFirst(req) {
  const cache = await caches.open(CACHE);
  const saved = await cache.match(req.url, { ignoreVary: true });
  if (saved) return saved;
  try {
    const res = await fetch(req.url, { mode: 'cors' });      // the version is in the folder name, so a saved copy never goes stale
    if (res.status === 200) save(cache, req.url, res);
    return res;
  } catch (err) {
    return fetch(req);
  }
}

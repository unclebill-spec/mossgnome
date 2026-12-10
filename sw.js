// Network-first home-screen worker: online loads always use a fresh response. Any same-origin GET under
// 12 MB is stored (all file types), the shell is precached on install, and an update copies the old cache
// forward before deleting it. Offline navigations fall back to the cached scope root, then index.html.
const CACHE = 'n64-app-v2';
const PREFIX = CACHE.replace(/v\d+$/, ''); // n64-app-v2 -> n64-app-
const MAX_BYTES = 12 * 1024 * 1024;
const SHELL = ['./', 'index.html', 'app.webmanifest', 'manifest.json'];

function overLimit(res) {
  const n = Number(res.headers.get('content-length'));
  return Number.isFinite(n) && n > MAX_BYTES;
}

function cacheable(res) {
  return !!res && res.ok && res.status === 200 && res.type !== 'opaque' && !overLimit(res);
}

self.addEventListener('install', (e) => {
  self.skipWaiting();
  e.waitUntil(precacheShell());
});

async function precacheShell() {
  try {
    const cache = await caches.open(CACHE);
    await Promise.all(SHELL.map((path) => putFresh(cache, path)));
  } catch (err) {}
}

async function putFresh(cache, path) {
  try {
    const url = new URL(path, self.registration.scope);
    const res = await fetch(url, { cache: 'reload' });
    if (!cacheable(res)) return;
    await cache.put(url, res);
  } catch (err) {}
}

self.addEventListener('activate', (e) => {
  e.waitUntil(activate());
});

async function activate() {
  try {
    const cache = await caches.open(CACHE);
    const names = await caches.keys();
    const oldNames = names.filter((name) => name.startsWith(PREFIX) && name !== CACHE);
    const copied = [];
    for (const name of oldNames) {
      try {
        const old = await caches.open(name);
        const reqs = await old.keys();
        for (const req of reqs) {
          try {
            if (await cache.match(req)) continue;
            const res = await old.match(req);
            if (res) await cache.put(req, res);
          } catch (err) {}
        }
        copied.push(name);
      } catch (err) {}
    }
    await Promise.all(copied.map((name) => caches.delete(name).catch(() => false)));
  } finally {
    await self.clients.claim();
  }
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  let url;
  try { url = new URL(req.url); } catch (err) { return; }
  if (req.method !== 'GET' || url.origin !== location.origin || req.headers.has('range')) return; // audio range requests etc. go straight to the network
  // waitUntil is armed synchronously so a slow cache write cannot replace a fresh response or drop it.
  let finishSave = function () {};
  const saved = new Promise((resolve) => { finishSave = resolve; });
  e.respondWith(fetch(req).then((res) => {
    try {
      if (cacheable(res)) {
        const copy = res.clone();
        finishSave(caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {}));
      } else finishSave();
    } catch (err) { finishSave(); }
    return res;
  }).catch(() => {
    finishSave();
    return cachedOrShell(req);
  }));
  e.waitUntil(saved);
});

async function cachedOrShell(req) {
  try {
    const hit = await caches.match(req, { ignoreSearch: true });
    if (hit) return hit;
    if (req.mode === 'navigate') {
      const root = await caches.match(new URL('./', self.registration.scope), { ignoreSearch: true });
      if (root) return root;
      const page = await caches.match(new URL('index.html', self.registration.scope), { ignoreSearch: true });
      if (page) return page;
    }
  } catch (err) {}
  return Response.error();
}

self.addEventListener('message', (e) => {
  const data = e.data;
  if (!data || data.type !== 'cache-urls' || !Array.isArray(data.urls)) return;
  e.waitUntil(cacheUrls(data.urls));
});

async function cacheUrls(urls) {
  let cache;
  try {
    cache = await caches.open(CACHE);
  } catch (err) {
    return;
  }
  for (const raw of urls) {
    try {
      const url = new URL(raw, self.registration.scope);
      if (url.origin !== location.origin) continue;
      url.hash = '';
      if (await cache.match(url)) continue;
      const res = await fetch(url);
      if (!cacheable(res)) continue;
      await cache.put(url, res);
    } catch (err) {}
  }
}

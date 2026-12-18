// Network-first home-screen worker. Install precaches the boot set (precache.json) plus the shell,
// so a first visit can reload offline as soon as the worker activates. Audio keeps one full 200
// per URL and answers Range requests from that body when the network fails. An update copies the
// previous n64-app-* cache forward, but entries already precached into this version win.
const CACHE = 'n64-app-v4';
const PREFIX = CACHE.replace(/v\d+$/, ''); // n64-app-v3 -> n64-app-
const MAX_BYTES = 12 * 1024 * 1024;
const SHELL = ['./', 'index.html', 'app.webmanifest', 'manifest.json'];
const PRECACHE_CONCURRENCY = 6;
const AUDIO_EXT = /\.(wav|mp3|ogg|m4a|aac|flac)$/i;
const inflightFull = new Map();

function overLimit(res) {
  const n = Number(res.headers.get('content-length'));
  return Number.isFinite(n) && n > MAX_BYTES;
}

function cacheable(res) {
  return !!res && res.ok && res.status === 200 && res.type !== 'opaque' && !overLimit(res);
}

function canonical(input) {
  const url = new URL(input, self.registration.scope);
  url.hash = '';
  url.search = '';
  return url;
}

function isAudioRequest(req, url) {
  if (AUDIO_EXT.test(url.pathname)) return true;
  return req.destination === 'audio' || req.destination === 'video';
}

// A failed revalidation must not abort the client request (XHR model loads do this
// when the inner fetch shares the client's abort signal). Navigation requests cannot
// take a replacement signal, so those are cloned as-is.
function detached(req) {
  if (req.mode === 'navigate') {
    try { return req.clone(); } catch (err) { return req; }
  }
  try {
    const ctrl = new AbortController();
    return new Request(req, { signal: ctrl.signal });
  } catch (err) {
    try { return req.clone(); } catch (err2) { return req; }
  }
}

function contentType(res, url) {
  const raw = res && res.headers ? res.headers.get('content-type') : '';
  if (raw && raw.trim()) return raw.split(';')[0].trim();
  const path = (url.pathname || '').toLowerCase();
  if (path.endsWith('.wav')) return 'audio/wav';
  if (path.endsWith('.mp3')) return 'audio/mpeg';
  if (path.endsWith('.ogg')) return 'audio/ogg';
  if (path.endsWith('.m4a')) return 'audio/mp4';
  if (path.endsWith('.aac')) return 'audio/aac';
  if (path.endsWith('.flac')) return 'audio/flac';
  return 'application/octet-stream';
}

self.addEventListener('install', (e) => {
  self.skipWaiting();
  e.waitUntil(precacheAll());
});

async function precacheAll() {
  try {
    const cache = await caches.open(CACHE);
    const paths = dedupe(await loadPrecacheList());
    await runPool(paths, PRECACHE_CONCURRENCY, (path) => putFresh(cache, path));
  } catch (err) {
    console.warn('precache failed', err);
  }
}

async function loadPrecacheList() {
  const list = SHELL.slice();
  const url = new URL('precache.json', self.registration.scope);
  try {
    const res = await fetch(url, { cache: 'reload' });
    if (!res.ok) {
      console.warn('precache.json failed', res.status);
      return list;
    }
    const data = await res.json();
    const urls = Array.isArray(data) ? data : (data && Array.isArray(data.urls) ? data.urls : null);
    if (!urls) {
      console.warn('precache.json failed', 'missing urls');
      return list;
    }
    for (const entry of urls) list.push(entry);
  } catch (err) {
    console.warn('precache.json failed', err);
  }
  return list;
}

function dedupe(paths) {
  const seen = new Set();
  const out = [];
  for (const path of paths) {
    let href;
    try {
      href = canonical(path).href;
    } catch (err) {
      console.warn('precache bad url', path, err);
      continue;
    }
    if (seen.has(href)) continue;
    seen.add(href);
    out.push(path);
  }
  return out;
}

async function runPool(items, limit, worker) {
  if (!items.length) return;
  let cursor = 0;
  const n = Math.max(1, Math.min(limit, items.length));
  async function next() {
    while (cursor < items.length) {
      const path = items[cursor++];
      try {
        await worker(path);
      } catch (err) {
        console.warn('precache failed', path, err);
      }
    }
  }
  await Promise.all(Array.from({ length: n }, next));
}

async function putFresh(cache, path) {
  let url;
  try {
    url = canonical(path);
  } catch (err) {
    console.warn('precache failed', path, err);
    return;
  }
  try {
    const res = await fetch(url, { cache: 'reload' });
    if (res.status === 206) {
      console.warn('precache failed', url.href, 'partial');
      return;
    }
    if (!cacheable(res)) {
      console.warn('precache failed', url.href, res.status);
      return;
    }
    await cache.put(url, await buffered(res));
  } catch (err) {
    console.warn('precache failed', url.href, err);
  }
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
            // A v3 precache entry is already stored: never replace it with a stale copy.
            if (await cache.match(req, { ignoreSearch: true })) continue;
            const res = await old.match(req);
            if (res && res.status === 200) await cache.put(req, await buffered(res));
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
  if (req.method !== 'GET' || url.origin !== self.location.origin) return;

  const range = req.headers.get('range');
  if (isAudioRequest(req, url)) {
    const key = canonical(url);
    // Full-file fill is independent of the client request. Skip it offline so a
    // doomed fetch cannot race the playback request.
    if (self.navigator.onLine !== false) e.waitUntil(ensureFullCached(key));
    e.respondWith(audioResponse(req, url, key, range));
    return;
  }
  e.respondWith(assetResponse(req, url, range));
});

// Online audio stays network-first (a Range request is forwarded and a 206 stays a 206).
// The fetch is built from the URL, not the client Request: a failed fetch of the client
// Request aborts that request (net::ERR_ABORTED) even when a cached body is ready.
async function audioResponse(req, url, key, range) {
  if (self.navigator.onLine === false) return serveCachedAudio(key, range);
  try {
    // audioNetwork() already returns the fetch promise; wrapping it in fetch() would
    // request the URL "[object Promise]" (404) for every online audio load.
    return await audioNetwork(url, range);
  } catch (err) {
    return serveCachedAudio(key, range);
  }
}

function audioNetwork(url, range) {
  const headers = new Headers();
  if (range) headers.set('Range', range);
  return fetch(url.href, {
    method: 'GET',
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
  });
}

// A cached full 200 is served without a network revalidation. fetch() of a client
// request that fails offline aborts that request (net::ERR_ABORTED), and
// navigator.onLine can still read true inside the worker for a moment.
// Uncached URLs stay network-first.
async function assetResponse(req, url, range) {
  const key = canonical(url);
  let fresh = null;
  try {
    const cache = await caches.open(CACHE);
    const hit = await cache.match(key, { ignoreSearch: true });
    if (hit && hit.status === 200) fresh = hit;
    if (range) {
      if (self.navigator.onLine === false) {
        return fresh ? rangedFrom(fresh, range, key) : Response.error();
      }
      try {
        return await fetch(detached(req));
      } catch (err) {
        return fresh ? rangedFrom(fresh, range, key) : Response.error();
      }
    }
    // Replay without Cache-Control: no-store. Chromium reports net::ERR_ABORTED
    // for a fully read no-store body when the page uses response.body.getReader()
    // (three.js FileLoader), which fails the offline model loads.
    if (fresh) return buffered(fresh);
    if (self.navigator.onLine === false) return cachedOrShell(req);
    const res = await fetch(detached(req));
    if (cacheable(res)) {
      const copy = res.clone();
      buffered(copy).then((body) => cache.put(key, body)).catch(() => {});
    }
    return res;
  } catch (err) {
    if (fresh) return fresh;
    return cachedOrShell(req);
  }
}

// One full 200 per audio URL. Concurrent callers share a single network read.
function ensureFullCached(url) {
  const href = url.href;
  const existing = inflightFull.get(href);
  if (existing) return existing;
  const job = (async () => {
    try {
      const cache = await caches.open(CACHE);
      const hit = await cache.match(url);
      if (hit && hit.status === 200) return;
      const res = await fetch(url, { cache: 'reload' });
      if (res.status === 206) return;
      if (!cacheable(res)) return;
      await cache.put(url, await buffered(res));
    } catch (err) {}
  })();
  inflightFull.set(href, job);
  job.finally(() => {
    if (inflightFull.get(href) === job) inflightFull.delete(href);
  });
  return job;
}

async function serveCachedAudio(url, range) {
  try {
    const cache = await caches.open(CACHE);
    const hit = await cache.match(url, { ignoreSearch: true });
    if (!hit || hit.status !== 200) return Response.error();
    if (!range) return withAcceptRanges(hit);
    return await rangedFrom(hit, range, url);
  } catch (err) {
    return Response.error();
  }
}

async function withAcceptRanges(res) {
  return buffered(res, (headers) => headers.set('Accept-Ranges', 'bytes'));
}

// bytes=start-end, bytes=start-, bytes=-suffix. End is clamped to size-1.
function parseByteRange(header, size) {
  if (!header || size < 0) return null;
  const match = /^bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$/i.exec(String(header).trim());
  if (!match || size === 0) return null;
  const startText = match[1];
  const endText = match[2];
  if (startText === '' && endText === '') return null;
  if (startText === '') {
    const suffix = parseInt(endText, 10);
    if (!Number.isFinite(suffix) || suffix <= 0) return null;
    const start = suffix >= size ? 0 : size - suffix;
    return { start: start, end: size - 1 };
  }
  const start = parseInt(startText, 10);
  if (!Number.isFinite(start) || start < 0 || start >= size) return null;
  let end = endText === '' ? size - 1 : parseInt(endText, 10);
  if (!Number.isFinite(end) || end < start) return null;
  if (end > size - 1) end = size - 1;
  return { start: start, end: end };
}

async function rangedFrom(res, rangeHeader, url) {
  const blob = await res.blob();
  const size = blob.size;
  const parsed = parseByteRange(rangeHeader, size);
  if (!parsed) {
    return new Response(null, {
      status: 416,
      statusText: 'Range Not Satisfiable',
      headers: { 'Content-Range': 'bytes */' + size },
    });
  }
  const part = blob.slice(parsed.start, parsed.end + 1);
  const headers = new Headers();
  headers.set('Content-Type', contentType(res, url));
  headers.set('Content-Length', String(part.size));
  headers.set('Content-Range', 'bytes ' + parsed.start + '-' + parsed.end + '/' + size);
  headers.set('Accept-Ranges', 'bytes');
  return new Response(part, { status: 206, statusText: 'Partial Content', headers });
}

async function buffered(res, tweak) {
  const buf = await res.arrayBuffer();
  const headers = new Headers(res.headers);
  // no-store + a streaming reader is reported as net::ERR_ABORTED even when
  // every byte was delivered. Drop the directive before the page reads the body.
  headers.delete('cache-control');
  headers.delete('pragma');
  headers.delete('content-encoding');
  headers.set('Content-Length', String(buf.byteLength));
  if (tweak) tweak(headers);
  return new Response(buf, { status: res.status, statusText: res.statusText || 'OK', headers });
}

async function cachedOrShell(req) {
  try {
    const hit = await caches.match(req, { ignoreSearch: true });
    if (hit && hit.status === 200) return buffered(hit);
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
      const url = canonical(raw);
      if (url.origin !== self.location.origin) continue;
      if (await cache.match(url)) continue;
      if (AUDIO_EXT.test(url.pathname)) {
        await ensureFullCached(url);
        continue;
      }
      const res = await fetch(url, { cache: 'reload' });
      if (res.status === 206 || !cacheable(res)) continue;
      await cache.put(url, await buffered(res));
    } catch (err) {}
  }
}

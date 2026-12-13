#!/usr/bin/env python3
"""Rebuild precache.json from a real boot of this repo.

Serves the repo on a free localhost port, loads index.html in headless Chromium,
and records same-origin GETs from navigation through the title screen plus a few
seconds of idle. Every sfx/*.wav and music/title.wav is included. Other music/*.wav
files are left out (they cache on first play). Nothing over 12 MB is listed.

Re-run from the repo root:

    python3 -B tools/gen-precache.py
"""
import contextlib
import fcntl
import json
import os
import socket
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, unquote

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'precache.json')
MAX_BYTES = 12 * 1024 * 1024
LOCK_PATH = '/workspace/.hm-logs/browser.lock'
CHROME_ARGS = ['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist']
TITLE_JS = """() => {
  if (!window.__ready) return false;
  const dbg = window.__debug && window.__debug();
  if (!dbg || dbg.mode !== 'title') return false;
  const title = document.querySelector('.mg-title');
  if (!title || title.classList.contains('hide') || !title.textContent.trim()) return false;
  const renderer = window.__renderer;
  return !!(renderer && renderer.info && renderer.info.render && renderer.info.render.frame > 0);
}"""
SHELL = ['./', 'index.html', 'app.webmanifest', 'manifest.json']


class QuietHandler(SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        return

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()


@contextlib.contextmanager
def browser_lock():
    if not os.path.exists(LOCK_PATH):
        yield
        return
    fh = open(LOCK_PATH, 'a+')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def free_port():
    while True:
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        if port not in (8080, 8791):
            return port


def rel_from_url(url, origin):
    parts = urlsplit(url)
    if f'{parts.scheme}://{parts.netloc}' != origin:
        return None
    path = unquote(parts.path)
    if path in ('', '/'):
        return './'
    if not path.startswith('/'):
        return None
    rel = path[1:]
    if not rel or rel.endswith('/') or '..' in rel.split('/'):
        return None
    return rel


def on_disk(rel):
    if rel == './':
        return os.path.isfile(os.path.join(ROOT, 'index.html'))
    path = os.path.join(ROOT, rel)
    return os.path.isfile(path)


def file_size(rel):
    path = os.path.join(ROOT, 'index.html' if rel == './' else rel)
    return os.path.getsize(path)


def other_music(rel):
    return rel.startswith('music/') and rel.endswith('.wav') and rel != 'music/title.wav'


def collect_boot_urls(origin_holder):
    """Return (paths with a successful response, non-200 notes, console errors)."""
    port = free_port()
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=ROOT, **kwargs)
    httpd = ThreadingHTTPServer(('127.0.0.1', port), handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    origin = f'http://127.0.0.1:{port}'
    origin_holder.append(origin)
    ok = {}
    bad = []
    errors = []
    try:
        with browser_lock():
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=CHROME_ARGS)
                context = browser.new_context(viewport={'width': 1280, 'height': 720})
                page = context.new_page()
                page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
                page.on('pageerror', lambda err: errors.append(str(err)))

                def on_response(res):
                    if res.request.method != 'GET':
                        return
                    rel = rel_from_url(res.url, origin)
                    if rel is None:
                        return
                    if res.status < 400:
                        ok[rel] = res.status
                    else:
                        bad.append(f'{res.status} {rel}')

                page.on('response', on_response)
                print(f'serving {origin}', flush=True)
                try:
                    page.goto(origin + '/', wait_until='domcontentloaded', timeout=120000)
                    print('page up, waiting for title', flush=True)
                    page.wait_for_function(TITLE_JS, timeout=180000)
                    print('title up, idling', flush=True)
                    time.sleep(4)
                except Exception:
                    print('boot failed', errors[-12:], flush=True)
                    raise
                finally:
                    context.close()
                    browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    return ok, bad, errors


def build_list(seen):
    chosen = []
    skipped = []

    def add(rel, reason):
        if rel in chosen:
            return
        if rel == 'precache.json':
            chosen.append(rel)
            return
        if other_music(rel):
            skipped.append(f'skip music {rel}')
            return
        if not on_disk(rel):
            skipped.append(f'missing {rel} ({reason})')
            return
        size = file_size(rel)
        if size > MAX_BYTES:
            skipped.append(f'over 12MB {rel} ({size})')
            return
        chosen.append(rel)

    for rel in SHELL:
        add(rel, 'shell')
    for rel in sorted(seen):
        add(rel, 'boot')
    sfx_dir = os.path.join(ROOT, 'sfx')
    for name in sorted(os.listdir(sfx_dir)):
        if name.endswith('.wav'):
            add(f'sfx/{name}', 'sfx')
    add('music/title.wav', 'title music')
    add('precache.json', 'manifest')
    chosen.sort(key=lambda item: (item != './', item))
    return chosen, skipped


def main():
    os.chdir(ROOT)
    origin_holder = []
    seen, bad, errors = collect_boot_urls(origin_holder)
    chosen, skipped = build_list(seen)
    payload = {
        'generated_by': 'tools/gen-precache.py',
        'urls': chosen,
    }
    with open(OUT, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, indent=2)
        fh.write('\n')
    total = sum(file_size(rel) for rel in chosen if rel != 'precache.json')
    print('loading title to record boot urls', flush=True)
    print(f'boot urls {len(seen)}')
    print(f'wrote {len(chosen)} urls ({total / (1024 * 1024):.1f} MB plus precache.json) -> precache.json')
    for line in skipped:
        print('SKIP', line)
    for line in bad:
        print('BAD', line)
    for line in errors:
        print('CONSOLE', line)
    if not seen:
        raise SystemExit('no boot urls recorded')


if __name__ == '__main__':
    main()

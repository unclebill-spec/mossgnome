#!/usr/bin/env python3
"""Fail-able check: first-visit precache plus offline Range audio.

Serves this repo over HTTPS (self-signed cert, free port, Cache-Control: no-store,
real byte ranges). A fresh headless Chromium loads the game, waits until the service
worker controls the page and the title canvas has rendered, then goes offline and
reloads. The title must render with no failed requests, no console errors and no
page errors. Range fetches for the title theme and the fizz loop must be served
from the cached full file.
"""
import contextlib
import fcntl
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCK_PATH = '/workspace/.hm-logs/browser.lock'
CHROME_ARGS = [
    '--use-angle=swiftshader',
    '--enable-unsafe-swiftshader',
    '--ignore-gpu-blocklist',
    '--ignore-certificate-errors',
]
TITLE_JS = """() => {
  if (!window.__ready) return false;
  const dbg = window.__debug && window.__debug();
  if (!dbg || dbg.mode !== 'title') return false;
  const title = document.querySelector('.mg-title');
  if (!title || title.classList.contains('hide') || !title.textContent.trim()) return false;
  const info = window.__renderer && window.__renderer.info && window.__renderer.info.render;
  return !!(info && info.frame > 0 && info.triangles > 0);
}"""
RANGE_JS = """async ({ url, size, head, mid }) => {
  const take = async (headers) => {
    const res = await fetch(url, headers ? { headers } : {});
    const buf = new Uint8Array(await res.arrayBuffer());
    return {
      status: res.status,
      cr: res.headers.get('Content-Range'),
      ar: res.headers.get('Accept-Ranges'),
      len: buf.length,
      head: Array.from(buf.slice(0, head.length)),
      mid: Array.from(buf.slice(0, mid.length)),
    };
  };
  const partial = await take({ Range: 'bytes=0-1023' });
  const tail = await take({ Range: 'bytes=100-' });
  const full = await take(null);
  const badRes = await fetch(url, { headers: { Range: 'bytes=999999999-' } });
  let badBody = 0;
  try { badBody = (await badRes.arrayBuffer()).byteLength; } catch (err) { badBody = -1; }
  return {
    partial,
    tail: { status: tail.status, cr: tail.cr, ar: tail.ar, len: tail.len, mid: tail.mid },
    full: { status: full.status, len: full.len, ar: full.ar, head: full.head },
    bad: { status: badRes.status, cr: badRes.headers.get('Content-Range'), len: badBody },
  };
}"""


class RangeHandler(SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        return

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Accept-Ranges', 'bytes')
        super().end_headers()

    def do_GET(self):
        if not self.headers.get('Range'):
            return super().do_GET()
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            return super().do_GET()
        if not os.path.isfile(path):
            self.send_error(404)
            return
        try:
            size = os.path.getsize(path)
            parsed = parse_range(self.headers.get('Range'), size)
        except OSError:
            self.send_error(404)
            return
        if parsed is None:
            body = b''
            self.send_response(416)
            self.send_header('Content-Range', f'bytes */{size}')
            self.send_header('Content-Length', '0')
            self.end_headers()
            self.wfile.write(body)
            return
        start, end = parsed
        length = end - start + 1
        ctype = self.guess_type(path)
        self.send_response(206)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.send_header('Content-Length', str(length))
        self.end_headers()
        with open(path, 'rb') as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


def parse_range(header, size):
    if header is None or size <= 0:
        return None
    text = header.strip()
    if not text.lower().startswith('bytes='):
        return None
    spec = text.split('=', 1)[1].strip()
    if ',' in spec or '-' not in spec:
        return None
    start_text, end_text = spec.split('-', 1)
    start_text = start_text.strip()
    end_text = end_text.strip()
    if start_text == '' and end_text == '':
        return None
    if start_text == '':
        suffix = int(end_text)
        if suffix <= 0:
            return None
        start = 0 if suffix >= size else size - suffix
        return start, size - 1
    start = int(start_text)
    if start < 0 or start >= size:
        return None
    end = size - 1 if end_text == '' else int(end_text)
    if end < start:
        return None
    if end > size - 1:
        end = size - 1
    return start, end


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


def make_cert(directory):
    key = os.path.join(directory, 'key.pem')
    cert = os.path.join(directory, 'cert.pem')
    conf = os.path.join(directory, 'openssl.cnf')
    with open(conf, 'w', encoding='utf-8') as fh:
        fh.write(
            '[req]\n'
            'distinguished_name=req_dn\n'
            'x509_extensions=v3\n'
            'prompt=no\n'
            '[req_dn]\n'
            'CN=127.0.0.1\n'
            '[v3]\n'
            'subjectAltName=DNS:localhost,IP:127.0.0.1\n'
            'basicConstraints=CA:FALSE\n'
            'keyUsage=digitalSignature,keyEncipherment\n'
            'extendedKeyUsage=serverAuth\n'
        )
    subprocess.check_call(
        [
            'openssl', 'req', '-x509', '-newkey', 'rsa:2048',
            '-keyout', key, '-out', cert, '-days', '1', '-nodes',
            '-config', conf,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert, key


def free_server():
    while True:
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        if port not in (8080, 8791):
            break
    handler = lambda *args, **kwargs: RangeHandler(*args, directory=ROOT, **kwargs)
    httpd = ThreadingHTTPServer(('127.0.0.1', port), handler)

    def ignore_client_drop(request, client_address):
        return

    httpd.handle_error = ignore_client_drop
    httpd.daemon_threads = True
    cert, key = make_cert(tempfile.mkdtemp(prefix='mg-sw-cert-'))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def file_head(rel, start, length):
    with open(os.path.join(ROOT, rel), 'rb') as fh:
        fh.seek(start)
        return list(fh.read(length))


def main():
    fails = []

    def check(name, cond, detail=''):
        if cond:
            print('PASS ' + name, flush=True)
        else:
            print('FAIL ' + name, flush=True)
            if detail:
                print(detail, flush=True)
            fails.append(name)
        return cond

    httpd, port = free_server()
    base = f'https://127.0.0.1:{port}/'
    # Requests are stamped with the document generation that started them.
    # offline_gen is the reload. Cancels of the previous page stay on the old generation.
    box = {
        'on': False,
        'doc': 0,
        'offline_gen': None,
        'req_gen': {},
        'failed': [],
        'bad': [],
        'console': [],
        'page': [],
    }
    try:
        with browser_lock():
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=CHROME_ARGS)
                context = browser.new_context(
                    ignore_https_errors=True,
                    viewport={'width': 1280, 'height': 720},
                )
                page = context.new_page()
                page.set_default_timeout(120000)

                def on_nav(frame):
                    if frame == page.main_frame:
                        box['doc'] += 1

                def on_request(req):
                    gen = box['doc']
                    if box['offline_gen'] is not None and req.is_navigation_request() and gen < box['offline_gen']:
                        gen = box['offline_gen']
                    box['req_gen'][id(req)] = gen

                def offline_req(req):
                    return box['on'] and box['offline_gen'] is not None and box['req_gen'].get(id(req)) == box['offline_gen']

                def on_fail(req):
                    if offline_req(req):
                        box['failed'].append(f'{req.method} {req.url} {req.failure}')

                def on_response(res):
                    if offline_req(res.request) and res.status >= 400:
                        box['bad'].append(f'{res.status} {res.url}')

                def on_console(msg):
                    if box['on'] and msg.type == 'error':
                        box['console'].append(msg.text)

                def on_page(err):
                    if box['on']:
                        box['page'].append(str(err))

                page.on('framenavigated', on_nav)
                page.on('request', on_request)
                page.on('requestfailed', on_fail)
                page.on('response', on_response)
                page.on('console', on_console)
                page.on('pageerror', on_page)

                page.goto(base, wait_until='domcontentloaded', timeout=120000)
                t0 = time.time()
                try:
                    page.wait_for_function('() => !!navigator.serviceWorker.controller', timeout=240000)
                except Exception as err:
                    state = page.evaluate(
                        """() => navigator.serviceWorker.getRegistration().then((reg) => ({
                          controller: !!navigator.serviceWorker.controller,
                          installing: reg && reg.installing && reg.installing.state,
                          waiting: reg && reg.waiting && reg.waiting.state,
                          active: reg && reg.active && reg.active.state
                        }))"""
                    )
                    check('service worker controls the page', False, f'{err} {state}')
                    raise SystemExit(1)
                print(f'controller after {time.time() - t0:.1f}s', flush=True)
                try:
                    page.wait_for_function(TITLE_JS, timeout=3000)
                    check('title canvas rendered within 3s of controlling', True)
                except Exception as err:
                    diag = ''
                    try:
                        diag = str(page.evaluate(
                            """() => ({
                              ready: !!window.__ready,
                              mode: window.__debug ? __debug().mode : null,
                              frame: window.__renderer && __renderer.info.render.frame,
                              triangles: window.__renderer && __renderer.info.render.triangles,
                              title: (document.querySelector('.mg-title') || {}).className || null
                            })"""
                        ))
                    except Exception as inner:
                        diag = str(inner)
                    check('title canvas rendered within 3s of controlling', False, f'{err} {diag}')

                cached = page.evaluate(
                    """async () => {
                      const keys = await caches.keys();
                      const cache = await caches.open('n64-app-v4');
                      const urls = (await cache.keys()).map((req) => req.url);
                      return {
                        keys,
                        n: urls.length,
                        title: urls.some((u) => u.endsWith('/music/title.m4a')),
                        fizz: urls.some((u) => u.endsWith('/sfx/fizz.wav')),
                      };
                    }"""
                )
                check(
                    'install precached title.m4a and sfx/fizz.wav',
                    cached.get('title') and cached.get('fizz') and 'n64-app-v4' in cached.get('keys', []),
                    str(cached),
                )

                context.set_offline(True)
                probe = page.evaluate(
                    """async () => {
                      try {
                        const res = await fetch('/__offline_probe_no_such_file__');
                        return { status: res.status, online: navigator.onLine };
                      } catch (err) {
                        return { error: String(err), online: navigator.onLine };
                      }
                    }"""
                )
                offline_ok = (not probe.get('status')) and probe.get('online') is False
                check('browser is offline before reload', offline_ok, str(probe))

                box['failed'].clear()
                box['bad'].clear()
                box['console'].clear()
                box['page'].clear()
                box['on'] = True
                box['offline_gen'] = box['doc'] + 1
                try:
                    page.reload(wait_until='domcontentloaded', timeout=120000)
                except Exception as err:
                    check('offline reload navigated', False, str(err))
                else:
                    try:
                        page.wait_for_function(TITLE_JS, timeout=90000)
                        check('offline reload renders the title', True)
                    except Exception as err:
                        diag = ''
                        try:
                            diag = str(page.evaluate(
                                """() => ({
                                  ready: !!window.__ready,
                                  mode: window.__debug ? __debug().mode : null,
                                  frame: window.__renderer && __renderer.info.render.frame
                                })"""
                            ))
                        except Exception as inner:
                            diag = str(inner)
                        check('offline reload renders the title', False, f'{err} {diag}')

                check('offline reload has 0 failed requests', not box['failed'] and not box['bad'],
                      'failed:\n' + '\n'.join(box['failed'][:40]) + '\nbad:\n' + '\n'.join(box['bad'][:40]))
                check('offline reload has 0 console errors', not box['console'], '\n'.join(box['console'][:20]))
                check('offline reload has 0 pageerrors', not box['page'], '\n'.join(box['page'][:20]))

                for rel in ('music/title.m4a', 'sfx/fizz.wav'):
                    size = os.path.getsize(os.path.join(ROOT, rel))
                    head = file_head(rel, 0, 1024)
                    mid = file_head(rel, 100, 32)
                    try:
                        got = page.evaluate(RANGE_JS, {'url': '/' + rel, 'size': size, 'head': head, 'mid': mid})
                    except Exception as err:
                        check(f'{rel} range reads', False, str(err))
                        continue
                    partial = got['partial']
                    tail = got['tail']
                    full = got['full']
                    bad = got['bad']
                    check(
                        f'{rel} bytes=0-1023 is 206',
                        partial['status'] == 206
                        and partial['cr'] == f'bytes 0-1023/{size}'
                        and partial['len'] == 1024
                        and partial['head'] == head,
                        str({k: partial[k] for k in ('status', 'cr', 'len', 'ar')}),
                    )
                    check(
                        f'{rel} bytes=100- is the tail',
                        tail['status'] == 206
                        and tail['cr'] == f'bytes 100-{size - 1}/{size}'
                        and tail['len'] == size - 100
                        and tail['mid'] == mid,
                        str({k: tail[k] for k in ('status', 'cr', 'len')}),
                    )
                    check(
                        f'{rel} full GET is 200',
                        full['status'] == 200 and full['len'] == size and full['head'] == head[:len(full.get('head') or [])]
                        and str(full.get('ar') or '').lower() == 'bytes',
                        str({k: full[k] for k in ('status', 'len', 'ar')}),
                    )
                    check(
                        f'{rel} bad range is 416',
                        bad['status'] == 416 and bad['cr'] == f'bytes */{size}',
                        str(bad),
                    )
                context.close()
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    if fails:
        print('FAIL ' + str(len(fails)) + ' check(s)', flush=True)
        raise SystemExit(1)
    print('PASS all checks', flush=True)


if __name__ == '__main__':
    main()

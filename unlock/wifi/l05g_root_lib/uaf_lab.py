import sys, os, json, re, time, threading, subprocess, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HOST = '127.0.0.1'
UUID_STR = None

class FastHTTP(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

class Lab:
    def __init__(self, js_body, prelude_ok_timeout=12.0, lab_port=0, tsrv_ports=None, server_ip=None, cast_uuid=None):
        self.beacons = []
        self.http_hits = []
        self.up_bodies = []
        self.reports = []
        self.prelude_ok = threading.Event()
        self.fatal = threading.Event()
        self.stop = threading.Event()
        self.beacon_init_ok = threading.Event()
        self.lock = threading.Lock()
        self.js_body = js_body
        self.prelude_ok_timeout = prelude_ok_timeout
        self.tpl_store = {}
        self.ctrl_cmd = 'IDLE'
        self.lab_port = int(lab_port or 0)
        self.tsrv_ports = list(tsrv_ports or [])
        self.server_ip = server_ip or '127.0.0.1'
        self.cast_uuid = cast_uuid or UUID_STR

    def start_servers(self):
        self.js_body = self.js_body.replace('__BULF_IDX__', str(getattr(self, 'bUlfIdx', 1)))
        lab = self
        class TH(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def _respond(self):
                out = b'ok'
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(out)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Connection', 'close')
                self.end_headers()
                try: self.wfile.write(out)
                except Exception: pass
                self.close_connection = True
            def do_GET(self):
                p = self.path
                if p.startswith('/REP/'):
                    hx = p[5:].split('?')[0]
                    try: txt = bytes.fromhex(hx).decode('utf-8', 'replace').rstrip('\x00')
                    except Exception: txt = 'HEXERR:' + hx[:20]
                    with lab.lock: lab.beacons.append((round(time.time(), 2), txt))
                    print(f"[BEACON] {txt}", flush=True)
                    if txt.startswith('init-check:'):
                        lab.beacon_init_ok.set()
                    return self._respond()
                if p.startswith('/done'):
                    lab.stop.set()
                    return self._respond()
                with lab.lock: lab.http_hits.append(('GET', p[:120], round(time.time(),2)))
                if p.startswith('/hold'):
                    time.sleep(10.0)
                self._respond()
            def do_POST(self):
                try: self.connection.settimeout(5)
                except Exception: pass
                cl = int(self.headers.get('Content-Length') or 0)
                body = b''
                try:
                    while len(body) < cl:
                        b = self.rfile.read(min(65536, cl - len(body)))
                        if not b: break
                        body += len(b) and b or b''
                        if not b: break
                        # fix: b appended above
                except Exception: pass
                # redo cleanly below (this branch replaced by do_POST2)
        # Replace do_POST cleanly by subclass with proper implementation:
        class TH2(TH):
            def do_POST(self):
                try: self.connection.settimeout(5)
                except Exception: pass
                cl = int(self.headers.get('Content-Length') or 0)
                got = 0
                chunks = []
                while got < cl:
                    try: b = self.rfile.read(min(65536, cl - got))
                    except Exception: break
                    if not b: break
                    chunks.append(b)
                    got += len(b)
                with lab.lock:
                    lab.http_hits.append(('POST', self.path[:120], cl, got, round(time.time(),2)))
                    if self.path.startswith('/up'):
                        lab.up_bodies.append((cl, got, b''.join(chunks)))
                if self.path.startswith('/never') or self.path.startswith('/hold'):
                    time.sleep(6.0 if self.path.startswith('/hold') else (1.3 if self.path.startswith('/never') else 20.0))
                self._respond()

        class HH(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                path = self.path
                if path.startswith('/cmd'):
                    out = getattr(lab, 'ctrl_cmd', 'IDLE|0').encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/plain')
                    self.send_header('Content-Length', str(len(out)))
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    try: self.wfile.write(out)
                    except Exception: pass
                    self.close_connection = True
                    return
                if path.startswith('/tplhex'):
                    try:
                        q = parse_qs(urlparse(path).query)
                        k = q.get('id', ['0'])[0]
                        body = getattr(lab, 'tpl_store', {}).get(k, '').encode('ascii')
                    except Exception:
                        body = b''
                    self.send_response(200); self.send_header('Content-Type', 'text/plain'); self.send_header('Content-Length', str(len(body))); self.send_header('Connection', 'close'); self.end_headers()
                    try: self.wfile.write(body)
                    except Exception: pass
                    self.close_connection = True
                    return
                if path.startswith('/REP/'):
                    hx = path[5:].split('?')[0]
                    try: txt = bytes.fromhex(hx).decode('utf-8', 'replace').rstrip('\x00')
                    except Exception: txt = 'HEXERR:' + hx[:20]
                    with lab.lock: lab.beacons.append((round(time.time(), 2), txt))
                    print(f"[BEACON] {txt}", flush=True)
                    if txt.startswith('init-check:'):
                        lab.beacon_init_ok.set()
                    out = b'ok'
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/plain')
                    self.send_header('Content-Length', str(len(out)))
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    try: self.wfile.write(out)
                    except Exception: pass
                    self.close_connection = True
                    return
                if path.startswith('/r'):
                    q = parse_qs(urlparse(path).query)
                    t, d = q.get('t',[''])[0], q.get('d',[''])[0]
                    print(f"[REPORT {t}] {d}", flush=True)
                    with lab.lock: lab.reports.append((t, d))
                    if t == 'PRELUDE_OK': lab.prelude_ok.set()
                    if t.startswith('FATAL'): lab.fatal.set()
                    out = b'ok'
                    self.send_response(200); self.send_header('Content-Length','2'); self.send_header('Connection','close'); self.end_headers()
                    try: self.wfile.write(out)
                    except Exception: pass
                    self.close_connection = True
                    return
                if path.endswith('.js'):
                    pre = "function report(t, d){try{var x=new XMLHttpRequest();x.open('GET','/r?t='+encodeURIComponent(t)+'&d='+encodeURIComponent(String(d)),false);x.send(null);}catch(e){}}\n"
                    body = (pre + lab.js_body).encode()
                    ct = 'application/javascript'
                else:
                    body = b'<!doctype html><html><head><meta charset="utf-8"></head><body><script src="/payload.js"></script></body></html>'
                    ct = 'text/html'
                self.send_response(200)
                self.send_header('Content-Type', ct)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try: self.wfile.write(body)
                except Exception: pass

        self.tsrvs = [FastHTTP(('0.0.0.0', int(p)), TH2) for p in self.tsrv_ports]
        for s in self.tsrvs:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.hsrv = FastHTTP(('0.0.0.0', self.lab_port), HH)
        self.lab_port = self.hsrv.server_address[1]
        threading.Thread(target=self.hsrv.serve_forever, daemon=True).start()

    def stop_servers(self):
        for s in getattr(self, 'tsrvs', []):
            try: s.shutdown()
            except Exception: pass
        try: self.hsrv.shutdown()
        except Exception: pass
        for s in getattr(self, 'tsrvs', []):
            try: s.server_close()
            except Exception: pass
        try: self.hsrv.server_close()
        except Exception: pass

    def run(self, test_seconds=20, max_attempts=5, bUlfIdx=1):
        try:
            import pychromecast
            from pychromecast.controllers.dashcast import DashCastController
        except ImportError as e:
            raise RuntimeError('pychromecast is required for Lab.run; install with: pip install -r requirements.txt (%s)' % e)
        self.bUlfIdx = bUlfIdx
        self.start_servers()
        cc = None
        try:
            for att in range(1, max_attempts + 1):
                self.prelude_ok.clear(); self.fatal.clear(); self.beacon_init_ok.clear(); self.stop.clear()
                if cc is not None:
                    try: cc.quit_app()
                    except Exception: pass
                    time.sleep(2.0)
                    try: cc.disconnect()
                    except Exception: pass
                    cc = None
                    time.sleep(1.5)
                info = (self.server_ip, 8009, self.cast_uuid, "L05G", None)
                cc = pychromecast.get_chromecast_from_host(info, tries=2, timeout=6, retry_wait=1)
                cc.wait(timeout=10)
                dc = DashCastController()
                cc.register_handler(dc)
                time.sleep(0.5)
                url = f"http://{self.server_ip}:{self.lab_port}/index.html?att={att}&cb={time.time()}"
                print(f"[lab] attempt {att} bUlfIdx={self.bUlfIdx} load_url", flush=True)
                dc.load_url(url, force=True)
                t0 = time.time()
                while time.time() - t0 < self.prelude_ok_timeout:
                    if self.prelude_ok.is_set() or self.fatal.is_set() or self.stop.is_set():
                        break
                    time.sleep(0.1)
                if self.prelude_ok.is_set():
                    print(f"[lab] PRELUDE_OK on attempt {att} after {round(time.time()-t0,2)}s", flush=True)
                    t_end = time.time() + test_seconds
                    while time.time() < t_end and not self.stop.is_set():
                        time.sleep(0.2)
                    time.sleep(0.8)
                    break
                print(f"[lab] prelude not OK on attempt {att} (fatal={self.fatal.is_set()})", flush=True)
            try: print("[lab] cc state before quit: connected=", cc.socket_client.is_connected, "app_id=", cc.app_id, flush=True)
            except Exception: pass
        finally:
            if cc is not None:
                try: cc.quit_app()
                except Exception: pass
                time.sleep(1.0)
                try: cc.disconnect()
                except Exception: pass
            self.stop_servers()
        print("[lab] LAB FINISHED", flush=True)

"""A recording HTTP proxy. Put it between the test generator and the system under test.

Every exchange is appended to a JSONL file with the fields
``t0``, ``t1`` (start and end, epoch milliseconds), ``method``, ``path``, ``req`` (request
body), ``status`` and ``resp`` (response body). TraceSeed uses the times to attribute traces
to requests, so the generator should send one request at a time.
"""
import http.client
import http.server
import json
import socketserver
import threading
import time
import urllib.parse


class Recorder:
    def __init__(self, target, path, *, body_limit=20000):
        self.target = urllib.parse.urlsplit(target)
        self.fh = open(path, "a")
        self.lock = threading.Lock()
        self.body_limit = body_limit
        self.forwarded = 0

    def handler(self):
        rec = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "connection", "content-length", "accept-encoding")}
                with rec.lock:
                    rec.forwarded += 1
                t0 = time.time() * 1000
                try:
                    conn_cls = http.client.HTTPSConnection if rec.target.scheme == "https" else http.client.HTTPConnection
                    c = conn_cls(rec.target.hostname, rec.target.port, timeout=60)
                    c.request(self.command, self.path, body=body or None, headers=headers)
                    r = c.getresponse()
                    data, status, rh = r.read(), r.status, r.getheaders()
                    c.close()
                except Exception as e:
                    data, status, rh = str(e).encode(), 599, []
                t1 = time.time() * 1000
                with rec.lock:
                    rec.fh.write(json.dumps({"t0": t0, "t1": t1, "method": self.command, "path": self.path,
                                             "req": body[:rec.body_limit].decode("utf-8", "replace"), "status": status,
                                             "resp": data[:rec.body_limit].decode("utf-8", "replace")}) + "\n")
                    rec.fh.flush()
                self.send_response(status)
                for k, v in rh:
                    if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _do
        return H


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(target, out, port):
    rec = Recorder(target, out)
    srv = Server(("127.0.0.1", port), rec.handler())
    print("recording http://127.0.0.1:%d -> %s into %s (Ctrl-C to stop)" % (port, target, out), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        print("forwarded %d requests" % rec.forwarded)

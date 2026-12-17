"""`traceseed record`: a proxy that saves every request and response.

Put it between the test generator and the system under test. Each exchange
becomes one line in a JSONL file:

    t0, t1   start and end time (epoch milliseconds)
    method   HTTP method
    path     path with query string
    req      request body
    status   HTTP status (599 if the system could not be reached)
    resp     response body

Traces are matched to requests by these times, so the generator should send
one request at a time.
"""
import http.client
import http.server
import json
import socketserver
import threading
import time
import urllib.parse

# Headers that the proxy sets itself instead of passing them on.
SKIP_REQUEST_HEADERS = ("host", "connection", "content-length", "accept-encoding")
SKIP_RESPONSE_HEADERS = ("transfer-encoding", "connection", "content-length")


class Recorder:
    def __init__(self, target, path, body_limit=20000):
        self.target = urllib.parse.urlsplit(target)
        self.file = open(path, "a")
        self.lock = threading.Lock()
        self.body_limit = body_limit   # bodies are cut to this many bytes in the file
        self.forwarded = 0

    def forward(self, method, path, body, headers):
        """Send the request to the system under test. Returns (status, headers, body)."""
        https = self.target.scheme == "https"
        connection_class = http.client.HTTPSConnection if https else http.client.HTTPConnection
        conn = None
        try:
            conn = connection_class(self.target.hostname, self.target.port, timeout=60)
            conn.request(method, path, body=body or None, headers=headers)
            response = conn.getresponse()
            return response.status, response.getheaders(), response.read()
        except Exception as e:
            return 599, [], str(e).encode()
        finally:
            if conn:
                conn.close()

    def save(self, t0, t1, method, path, body, status, data):
        line = {"t0": t0, "t1": t1, "method": method, "path": path,
                "req": body[:self.body_limit].decode("utf-8", "replace"), "status": status,
                "resp": data[:self.body_limit].decode("utf-8", "replace")}
        with self.lock:
            self.file.write(json.dumps(line) + "\n")
            self.file.flush()

    def handler(self):
        recorder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass   # no access log on the console

            def handle_any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                headers = {k: v for k, v in self.headers.items() if k.lower() not in SKIP_REQUEST_HEADERS}
                with recorder.lock:
                    recorder.forwarded += 1

                t0 = time.time() * 1000
                status, response_headers, data = recorder.forward(self.command, self.path, body, headers)
                t1 = time.time() * 1000
                recorder.save(t0, t1, self.command, self.path, body, status, data)

                self.send_response(status)
                for k, v in response_headers:
                    if k.lower() not in SKIP_RESPONSE_HEADERS:
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = handle_any

        return Handler


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(target, out, port):
    recorder = Recorder(target, out)
    server = Server(("127.0.0.1", port), recorder.handler())
    print("recording http://127.0.0.1:%d -> %s into %s (Ctrl-C to stop)" % (port, target, out), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print("forwarded %d requests" % recorder.forwarded)

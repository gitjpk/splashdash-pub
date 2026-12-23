import http.client, http.server, json, os, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import proxy_recorder as pr

# bornes attendues
assert pr.MAX_REQUEST_BODY == 32 * 1024 * 1024, pr.MAX_REQUEST_BODY
assert pr.MAX_JSON_PARSE == 8 * 1024 * 1024, pr.MAX_JSON_PARSE
assert pr.UPSTREAM_HEADER_TIMEOUT == 120.0
assert pr.UPSTREAM_CHUNK_TIMEOUT == 120.0
assert pr.MAX_CONCURRENT == 16

recorded = []
pr._record = lambda rec, error=None: recorded.append((rec.to_row(), error))

class Upstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _send(self, body, ctype="application/json", status=200):
        self.send_response(status); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n) if n else b""
        if self.path == "/v1/chat/completions" and b'"big"' in body:
            payload = json.dumps({"id": "big", "model": "m", "choices": [], "pad": "x" * (pr.MAX_JSON_PARSE + 1024)}).encode()
            return self._send(payload)
        if self.path == "/v1/chat/completions" and b'"stream"' in body:
            chunk = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(chunk); self.wfile.flush(); self.close_connection = True; return
        self._send(json.dumps({"id": "ok", "model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode())
    def do_GET(self):
        time.sleep(5)  # occupe un slot du sémaphore
        self._send(b"{}")

upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
threading.Thread(target=upstream.serve_forever, daemon=True).start()
uport = upstream.server_address[1]

# ProxyServer directement (port éphémère, sémaphore réduit pour le test 5)
server = pr.ProxyServer(("127.0.0.1", 0), pr._ProxyHandler, upstream_host="127.0.0.1", upstream_port=uport, max_concurrent=2)
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_address[1]

def req(method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse(); data = r.read(); c.close(); return r.status, data

# 1) ~1 Ko passe et est enregistré
body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * 1000}]}).encode()
st, data = req("POST", "/v1/chat/completions", body)
assert st == 200 and b'"ok"' in data, (st, data[:200])
assert recorded and recorded[-1][0]["prompt_tokens"] == 1, recorded[-1] if recorded else None
print("OK 1 Ko relayé + enregistré")

# 2) corps au-delà de MAX_REQUEST_BODY -> 413, sans relais (upstream non appelé)
#    Le proxy refuse sur Content-Length avant de lire le corps : on envoie les
#    en-têtes seuls puis on ferme l'écriture, sans pousser 32 Mo.
import socket as _socket
_s = _socket.create_connection(("127.0.0.1", port), timeout=10)
_s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (pr.MAX_REQUEST_BODY + 1))
_s.shutdown(_socket.SHUT_WR)
_resp = b""
while True:
    _b = _s.recv(65536)
    if not _b: break
    _resp += _b
_s.close()
assert _resp.startswith(b"HTTP/1.1 413"), _resp[:200]
print("OK corps > MAX_REQUEST_BODY -> 413")

# 3) réponse > MAX_JSON_PARSE : relayée intégralement, enregistrée sans usage
st, data = req("POST", "/v1/chat/completions", b'{"big": true}')
assert st == 200 and len(data) > pr.MAX_JSON_PARSE, (st, len(data))
row = recorded[-1][0]
assert row["http_status"] == 200 and row["prompt_tokens"] is None, row
print("OK réponse > MAX_JSON_PARSE relayée (%d o) sans accumulation" % len(data))

# 4) SSE intact
st, data = req("POST", "/v1/chat/completions", b'{"stream": true}')
assert st == 200 and b'"hi"' in data, (st, data[:200])
print("OK SSE")

# 5) saturation : 2 GET lents occupant les 2 slots -> 3e -> 503
results = []
def slow():
    results.append(req("GET", "/slow")[0])
ts = [threading.Thread(target=slow) for _ in range(2)]
[t.start() for t in ts]; time.sleep(0.5)
st, _ = req("GET", "/slow")
assert st == 503, st
[t.join() for t in ts]
print("OK sémaphore 2 -> 503 au-delà (slots libérés:", results, ")")

server.shutdown(); server.server_close(); upstream.shutdown(); upstream.server_close()
print("ALL PROXY BOUNDS TESTS PASSED")

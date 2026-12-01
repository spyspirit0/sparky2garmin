"""Tiny fake SparkyFitness server for offline tests."""
import json, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
sys.path.insert(0, __file__.rsplit("/", 1)[0])
from fixtures import SESSIONS, PRESETS, PLANS, CHECK_INS

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer testkey":
            self.send_response(401); self.end_headers(); return
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == "/api/v2/exercise-entries/history":
            page = int(q.get("page", ["1"])[0]); size = int(q.get("pageSize", ["20"])[0])
            chunk = SESSIONS[(page-1)*size: page*size]
            body = {"sessions": chunk, "pagination": {"page": page, "pageSize": size, "totalCount": len(SESSIONS), "hasMore": page*size < len(SESSIONS)}}
        elif u.path == "/api/workout-presets":
            body = {"presets": PRESETS, "total": len(PRESETS), "page": 1, "limit": 50}
        elif u.path.startswith("/api/measurements/check-in-measurements-range/"):
            body = CHECK_INS
        elif u.path == "/api/workout-plan-templates":
            body = PLANS
        elif u.path.startswith("/api/workout-presets/"):
            pid = int(u.path.rsplit("/", 1)[1])
            body = next(p for p in PRESETS if p["id"] == pid)
        elif u.path == "/api/identity/user":
            body = {"activeUserId": "u-1", "activeUserFullName": "Test"}
        elif u.path == "/api/user-preferences":
            body = {"timezone": "Europe/Paris", "default_weight_unit": "lbs"}
        else:
            self.send_response(404); self.end_headers(); return
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(data)

def start(port=0):
    srv = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

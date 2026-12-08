"""A stand-in for the Messages API on this machine, for rehearsing the event path before the key arrives.

It answers POST /v1/messages with the recorded answer to the same question, in the API's own response shape, so the
app's real SDK code runs end to end. Nothing leaves this machine. Three switches imitate a bad venue network:

    curl -X POST localhost:8099/_mode/drop       hang up without answering
    curl -X POST localhost:8099/_mode/stall      accept the request and never answer
    curl -X POST localhost:8099/_mode/overload   answer 529
    curl -X POST localhost:8099/_mode/up         answer normally again

Run it, then start the app against it in a second terminal:

    python tests/standin_api.py 8099
    ANTHROPIC_API_KEY=not-a-key ANTHROPIC_BASE_URL=http://127.0.0.1:8099 python app.py serve
"""
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import llm  # noqa: E402
import pipeline  # noqa: E402

ROLES = ["translator", "translator:rewrite", "reader"] + [f"saboteur:{k}" for k in pipeline.ATTACKS] \
    + [f"redteam:{k}" for k in pipeline.ATTACKS]
state = {"mode": "up", "served": 0, "missed": 0, "seen": 0}
release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.send_header("request-id", "req_standin")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._json(200, state)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        if self.path.startswith("/_mode/"):
            state["mode"] = self.path.rsplit("/", 1)[1]
            release.set() if state["mode"] != "stall" else release.clear()
            return self._json(200, state)
        state["seen"] += 1
        if state["mode"] == "drop":
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        if state["mode"] == "stall":
            release.wait(600)
            self.close_connection = True
            return
        if state["mode"] == "overload":
            return self._json(529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
        req = json.loads(body)
        cfg = req.get("output_config") or {}
        schema = (cfg.get("format") or {}).get("schema")
        user = req["messages"][0]["content"]
        if isinstance(user, list):
            user = "".join(b.get("text", "") for b in user)
        system = req.get("system")
        if isinstance(system, list):
            system = "".join(b.get("text", "") for b in system)
        rec = None
        for role in ROLES:
            rec = llm._read(llm._key(role, req["model"], system, user, schema, cfg.get("effort")))
            if rec:
                break
        if not rec:
            state["missed"] += 1
            return self._json(500, {"type": "error", "error": {"type": "api_error",
                                                               "message": "stand-in: no recording for this question"}})
        state["served"] += 1
        time.sleep(0.4)
        self._json(200, {"id": "msg_standin", "type": "message", "role": "assistant", "model": req["model"],
                         "content": [{"type": "text", "text": json.dumps(rec["data"], ensure_ascii=False)}],
                         "stop_reason": "end_turn", "stop_sequence": None,
                         "usage": {"input_tokens": rec.get("tokens_in", 0), "output_tokens": rec.get("tokens_out", 0)}})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    release.set()
    print(f"stand-in API on http://127.0.0.1:{port}  (answers come from cache/, nothing leaves this machine)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()

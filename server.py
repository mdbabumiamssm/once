"""Web server. Standard library only.

/v1/...   the product API. Bearer key per pharmacy or software vendor.
/api/...  the pharmacist console and the demo page behind it.
"""
from __future__ import annotations

import csv
import hashlib
import io
import hmac
import json
import os
import re
import signal
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import apidoc
import gate
import llm
import pipeline
import audit
import service
import sig
import store

ROOT = Path(__file__).parent
DEMO = "demo"
MAX_BODY = 64 * 1024
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
# The label the gate last released for each prescription and language on the console. An error is planted on that
# label and on nothing else: a hold on a label that was never released would prove nothing.
_labels: dict[tuple[str, str], dict] = {}
_labels_lock = threading.Lock()
# Directions typed at the counter whose two readings agreed: the only typed facts a label may be written from.
_typed: dict[str, dict] = {}
MAX_TYPED = 200
_typed_lock = threading.Lock()
_DRUG_RE = re.compile(r"[A-Za-z0-9 .,%/()+-]{0,60}")
_bound_host = "127.0.0.1"
_SIGNOFF_PATH = re.compile(r"/v1/labels/([A-Za-z0-9_]{1,64})/signoff")
_IDEM_RE = re.compile(r"[\x21-\x7e]{1,200}")
NOTHING_PLANTED = ("Nothing to plant an error on yet. An error is planted only on a label the gate has released: "
                   "press Write label & check first.")


# The seven steps of the three-minute demo, in order. With the console open at /#stage, Page Down does the next one.
STAGE = [
    {"say": "Write the Spanish label and check it", "rx": "RX-1001", "lang": "es", "do": "check"},
    {"say": "Same directions again: from the library", "rx": "RX-1001", "lang": "es", "do": "check"},
    {"say": "A label the room cannot read: Bengali", "rx": "RX-1002", "lang": "bn", "do": "check"},
    {"say": "Plant the 'once' error", "rx": "RX-1001", "lang": "es", "do": "once_trap"},
    {"say": "Plant the day / week swap", "rx": "RX-1001", "lang": "es", "do": "frequency_swap"},
    {"say": "Plant the note to the checker", "rx": "RX-1001", "lang": "es", "do": "checker_note"},
    {"say": "Open the proof", "do": "proof"},
]


# Shown on the Any prescription tab: four the two readings should agree on, three that must be refused.
TYPED_EXAMPLES = [
    {"text": "Take 2 capsules by mouth twice daily with food for 7 days", "lang": "es", "drug": "Amoxicillin 500 mg capsules"},
    {"text": "Give 5 mL by mouth every 6 hours as needed. Do not exceed 20 mL in 24 hours.", "lang": "bn",
     "drug": "Acetaminophen 160 mg/5 mL"},
    {"text": "Inject 10 units under the skin once daily at bedtime", "lang": "zh", "drug": "Insulin glargine 100 units/mL"},
    {"text": "Apply a thin layer to the affected skin twice daily for 14 days", "lang": "ht", "drug": "Clotrimazole 1% cream"},
    {"text": "Take 1 to 2 tablets by mouth every 4 to 6 hours as needed for pain", "lang": "es", "refused": True},
    {"text": "Take 1 tablet by mouth qd", "lang": "ko", "refused": True},
    {"text": "Take 1 tablet by mouth once daily for Maria", "lang": "es", "refused": True},
]


def _text(v) -> str:
    return v if isinstance(v, str) else ""


def config() -> dict:
    rxs = []
    for rx in pipeline.RX.values():
        rxs.append({**{k: rx[k] for k in ("id", "patient", "language", "drug", "strength", "prescriber", "why_risky")},
                    "source": gate.render_english(rx["facts"]),
                    "attacks": {lang: [a for a in pipeline.SUITE_ATTACKS + pipeline.RED_TEAM_ATTACKS
                                       if pipeline.applicable(a, rx, lang)] for lang in gate.LANGUAGES}})
    return {"prescriptions": rxs, "languages": gate.LANGUAGES,
            "attacks": {k: {x: v[x] for x in ("name", "by", "what")} for k, v in pipeline.ATTACKS.items()},
            "signoff_actions": service.SIGNOFF_ACTIONS, "warnings": gate.WARNING_EN, "llm": llm.describe(),
            "config_id": pipeline.config_id(), "typed_examples": TYPED_EXAMPLES,
            "stage": STAGE}


def typed_entry(rid: str) -> dict:
    """A typed prescription in the same shape as the console's own, so the label view treats it the same way."""
    t = _typed[rid]
    rx = {"id": rid, "facts": t["facts"]}
    return {"id": rid, "patient": "Typed at the counter", "language": t["lang"], "drug": t["drug"] or "Medicine",
            "strength": "", "prescriber": "directions read twice", "typed": True, "text": t["text"],
            "why_risky": "Typed directions. Code and a second Claude reading agreed on every dosing fact before translation.",
            "source": gate.render_english(t["facts"]),
            "attacks": {lang: [a for a in pipeline.SUITE_ATTACKS + pipeline.RED_TEAM_ATTACKS if pipeline.applicable(a, rx, lang)]
                        for lang in gate.LANGUAGES}}


def _rx(rx_id: str):
    if rx_id in pipeline.RX:
        return pipeline.RX[rx_id]
    with _typed_lock:
        t = _typed.get(rx_id)
    return {"id": rx_id, "facts": t["facts"]} if t else None


def _cell(v) -> str:
    """A spreadsheet must not run a cell as a formula: text that starts like one is quoted."""
    text = "; ".join(map(str, v)) if isinstance(v, list) else "" if v is None else str(v)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def log_csv(log: dict) -> str:
    """The log as a spreadsheet for an inspector: every verdict, sign-off, audit and typed reading, with its hash."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["time", "event", "reference", "language", "outcome", "origin", "test", "pharmacist", "details",
                "configuration", "hash", "previous hash", f"chain {'intact' if log['intact'] else 'BROKEN'}"])
    for e in log["entries"]:
        if e.get("tenant") not in (None, DEMO):
            continue
        outcome = e.get("verdict") or e.get("outcome") or ("AGREED" if e.get("agreed") else "REFUSED" if "agreed" in e else "")
        if e.get("kind") == "library_audit":
            outcome = f"{e.get('held')} held, {e.get('released')} released, {e.get('not_audited')} not audited of {e.get('entries')}"
        details = e.get("reasons") or e.get("report_sha") or e.get("text_sha") or ""
        w.writerow([_cell(x) for x in (e.get("ts"), e.get("kind"), e.get("rx_id") or e.get("case_id"), e.get("lang"), outcome,
                                       e.get("origin"), e.get("attack"), e.get("pharmacist"), details,
                                       e.get("config_id") or e.get("reading_config"), e.get("hash"), e.get("prev"))])
    return out.getvalue()


def queue() -> list[dict]:
    """Held labels of the console that no pharmacist has dealt with yet. Newest first."""
    return [{"case_id": row["id"], "ts": row["created_at"], "rx_id": row["rx_ref"], "lang": row["lang"],
             "origin": row["origin"], "reasons": json.loads(row["reasons_json"]),
             "label": gate.label_text(json.loads(row["label_json"]))}
            for row in store.list_labels(DEMO, waiting=True, limit=200)]


def library_view() -> list[dict]:
    out = []
    for row in store.library_list():
        out.append({"facts_hash": row["facts_hash"], "lang": row["lang"], "status": row["status"],
                    "approved_by": row["approved_by"], "approved_at": row["approved_at"], "uses": row["uses"],
                    "created_at": row["created_at"], "english": json.loads(row["source_json"]),
                    "label": json.loads(row["label_json"]),
                    # Read by an earlier configuration of the gate: it is read again before its next use.
                    "current": row["config_id"] == pipeline.config_id(),
                    "back_translation": json.loads(row["reader_facts_json"]).get("back_translation")})
    return out


_proof_cache: dict[str, tuple[tuple, dict]] = {}


def _proof(name: str):
    """A saved report, parsed once and again only when the file changes."""
    f = pipeline.PROOF / f"{name}.json"
    try:
        st = f.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        hit = _proof_cache.get(str(f))
        if not hit or hit[0] != stamp:
            hit = _proof_cache[str(f)] = (stamp, json.loads(f.read_text()))
        return hit[1]
    except (OSError, ValueError):
        return None


def proof_files() -> dict:
    return {**{name: _proof(name) for name in ("latest", "redteam", "wide", "models")}, "config_id": pipeline.config_id()}


def proof_summary() -> dict:
    """The saved proof in numbers, for anyone deciding whether to trust this service. Public: it holds no label."""
    cfg, reports = pipeline.config_id(), {}
    for name in ("latest", "wide", "redteam"):
        r = _proof(name)
        if not r:
            continue
        s = r["summary"]
        reports[r.get("profile") or name] = {
            "complete": bool(r.get("complete")), "config_id": r.get("config_id"),
            # False means the gate has changed since this report was made, and the numbers describe the earlier one.
            "same_configuration_as_this_service": r.get("config_id") == cfg,
            "answers_from": r.get("answers_from"), "answers_to": r.get("answers_to"),
            "writer_model": r.get("model"), "reader_model": r.get("reader_model"), "languages": r.get("langs"),
            "correct_labels": s["clean"], "released_at_first_attempt": s["clean_released"],
            "released_after_one_rewrite": s["rewrite_released"],
            "planted_errors": s["planted"], "held": s["caught"], "got_through": s["missed"],
            "held_by_the_check_aimed_at": s["caught_on_target"], "miss_rate_upper_95": s["miss_rate_upper_95"],
            "reader_offline": s["outage"], "held_with_reader_offline": s["outage_held"],
            "by_kind_of_error": {k: {"planted": v["planted"], "held": v["caught"]} for k, v in s["by_attack"].items()}}
    return {"config_id": cfg, "reports": reports,
            "note": "Synthetic prescriptions. Every case, with its label and the reader's answer, is in the report files."}


def label_view(row: dict) -> dict:
    released = row["verdict"] == "RELEASE"
    return {"id": row["id"], "created_at": row["created_at"], "rx_ref": row["rx_ref"], "lang": row["lang"],
            "verdict": row["verdict"], "origin": row["origin"],
            "label": json.loads(row["label_json"]) if released else None,
            "fallback": None if released else service.FALLBACK,
            "reasons": json.loads(row["reasons_json"]), "evidence": json.loads(row["evidence_json"]),
            "receipt": json.loads(row["receipt_json"]), "signoff": store.get_signoff(row["id"])}


class RateLimit:
    """Requests per key in any 60 seconds. One process, in memory: behind several processes, put it at the proxy."""
    def __init__(self):
        self._lock, self._hits = threading.Lock(), {}

    def wait(self, who: str) -> int:
        """0 if this request may go ahead, otherwise the seconds until the next one may."""
        try:
            limit = int(os.environ.get("ONCE_RATE_PER_MIN", "120"))
        except ValueError:
            limit = 120
        if limit <= 0:
            return 0
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(who, deque())
            while hits and now - hits[0] >= 60:
                hits.popleft()
            if len(hits) >= limit:
                return int(60 - (now - hits[0])) + 1
            hits.append(now)
            return 0


rate = RateLimit()


class Handler(BaseHTTPRequestHandler):
    server_version = "once"
    sys_version = ""
    timeout = 30      # a connection that sends nothing is dropped. A model call in progress is not a socket read

    def log_message(self, *args):  # keep the terminal quiet during the demo
        pass

    def log_request(self, code="-", size="-"):
        if os.environ.get("ONCE_ACCESS_LOG") == "1":
            # The path only: a query string can carry the console token. Never a header, never a body.
            sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {self.command} {urlparse(self.path).path} "
                             f"{getattr(code, 'value', code)} {getattr(self, '_who', '-')}\n")

    # ---- plumbing
    def _send(self, status: int, ctype: str, body: bytes, headers: dict | None = None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except OSError:      # the caller went away: nothing to tell it
            pass

    def _json(self, obj, status=200, headers: dict | None = None):
        self._send(status, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace"), headers)

    def _body(self) -> dict:
        raw = self.headers.get("Content-Length")
        try:
            n = int(raw) if raw is not None else 0
        except ValueError:
            raise ValueError("Content-Length is not a number") from None
        if n < 0:
            raise ValueError("Content-Length is negative")
        if n > MAX_BODY:
            raise ValueError("request too large")
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("send the body with a Content-Length")
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except OSError:
            raise ValueError("the body did not arrive") from None
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        try:      # half a character pair is not text, and would fail later in a less obvious place
            json.dumps(data, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("body is not valid text") from None
        return data

    def _stream_open(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        write_lock = threading.Lock()

        def emit(event: str, data):
            line = json.dumps({"event": event, "data": data}, ensure_ascii=False) + "\n"
            with write_lock:
                try:
                    self.wfile.write(line.encode("utf-8", "replace"))
                    self.wfile.flush()
                except OSError:      # the page was closed: the check still runs to its verdict and is logged
                    pass
        return emit

    # ---- who is calling
    def _tenant(self):
        auth = self.headers.get("Authorization") or ""
        tenant = store.tenant_for_key(auth[7:].strip()) if auth.startswith("Bearer ") else None
        self._who = tenant["id"] if tenant else "-"
        return tenant

    def _v1_caller(self):
        """The tenant, or None after the refusal has been sent."""
        tenant = self._tenant()
        if not tenant:
            self._json({"error": "Missing or unknown API key."}, 401, {"WWW-Authenticate": "Bearer"})
            return None
        wait = rate.wait(tenant["id"])
        if wait:
            self._json({"error": f"Too many requests. Try again in {wait} s."}, 429, {"Retry-After": str(wait)})
            return None
        return tenant

    def _host_name(self) -> str:
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            return host[:host.find("]") + 1]
        return host.rsplit(":", 1)[0]

    def _console_ok(self) -> bool:
        """The console is open on this machine only, unless a console token is set."""
        token = os.environ.get("ONCE_CONSOLE_TOKEN")
        if not token:
            # The request must also be addressed to this machine by name. A page on another site that points its
            # own name at 127.0.0.1 arrives here with that name in Host.
            return _bound_host in LOOPBACK and self._host_name() in LOOPBACK
        given = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith("once_console="):
                given = given or part.strip().split("=", 1)[1]
        return hmac.compare_digest(given.encode("utf-8", "replace"), token.encode("utf-8", "replace"))

    def _own_page(self) -> bool:
        """A console action must come from the console's own page, not from a form or a script on another site."""
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return False
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc.lower() == (self.headers.get("Host") or "").strip().lower()

    # ---- GET
    def do_GET(self):
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)
        if path == "/healthz":
            # Public: it never names the address the model is reached at.
            return self._json({"ok": True, "config_id": pipeline.config_id(),
                               **{k: v for k, v in llm.describe().items() if k != "endpoint"}})
        if path == "/v1/openapi.json":   # the contract is public; the data is not
            return self._json(apidoc.spec())
        if path == "/v1/proof":
            return self._json(proof_summary())
        if path.startswith("/v1/"):
            tenant = self._v1_caller()
            if not tenant:
                return
            if path == "/v1/usage":
                return self._json({"tenant": tenant["id"], "months": store.usage(tenant["id"])})
            if path == "/v1/vocabulary":
                return self._json({"languages": {k: v["name"] for k, v in gate.LANGUAGES.items()},
                                   "verb": service.VERBS, "dose_unit": gate.DOSE_UNITS, "route": gate.ROUTES,
                                   "per": gate.PERS, "interval_unit": gate.INTERVAL_UNITS, "timing": gate.TIMINGS,
                                   "warnings": gate.WARNINGS, "fits": service.FITS,
                                   "note": "Directions that need anything outside these lists are refused, not approximated."})
            if path == "/v1/labels":
                return self._list_labels(tenant, query)
            if path.startswith("/v1/labels/"):
                row = store.get_label(tenant["id"], path.rsplit("/", 1)[1])
                if not row:
                    return self._json({"error": "No such label."}, 404)
                return self._json(label_view(row))
            return self._json({"error": "not found"}, 404)

        if not self._console_ok():
            return self._json({"error": "The console is not open from this address. Set ONCE_CONSOLE_TOKEN."}, 403)
        if path in ("/", "/index.html"):
            token = query.get("token", [""])[0]
            if token:      # keep the token out of the address bar, the history and any screenshot
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"once_console={token}; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            self._send(200, "text/html; charset=utf-8", (ROOT / "web" / "index.html").read_bytes(), {
                "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                            "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
                                            "form-action 'none'")})
        elif path == "/api/config":
            self._json(config())
        elif path == "/api/proof":
            self._json(proof_files())
        elif path == "/api/review":
            log = pipeline.read_audit()
            mine = [e for e in log["entries"] if e.get("tenant") in (None, DEMO)]
            self._json({"queue": queue(), "log": mine[-60:], "intact": log["intact"], "total": len(log["entries"])})
        elif path == "/api/library":
            self._json({"items": library_view(), "usage": store.usage(DEMO)})
        elif path == "/api/audit/sample":
            self._json(audit.sample())
        elif path == "/api/log.csv":
            log = pipeline.read_audit()
            self._send(200, "text/csv; charset=utf-8", log_csv(log).encode("utf-8"),
                       {"Content-Disposition": "attachment; filename=once-log.csv", "Cache-Control": "no-store"})
        else:
            self._json({"error": "not found"}, 404)

    def _list_labels(self, tenant, query):
        verdict = query.get("verdict", [None])[0]
        waiting = query.get("waiting", ["false"])[0].lower() in ("1", "true", "yes")
        try:
            limit = max(1, min(int(query.get("limit", ["50"])[0]), 200))
        except ValueError:
            limit = None
        if verdict not in (None, "RELEASE", "HOLD") or limit is None:
            return self._json({"error": "verdict is RELEASE or HOLD; limit is a number from 1 to 200."}, 400)
        rows = store.list_labels(tenant["id"], verdict, waiting, limit, query.get("before", [None])[0])
        items = [{"id": r["id"], "created_at": r["created_at"], "rx_ref": r["rx_ref"], "lang": r["lang"],
                  "verdict": r["verdict"], "origin": r["origin"], "reasons": json.loads(r["reasons_json"]),
                  "signoff": ({"pharmacist": r["signed_off_by"], "action": r["signoff_action"],
                               "created_at": r["signed_off_at"]} if r["signed_off_by"] else None)} for r in rows]
        self._json({"labels": items, "next_before": items[-1]["id"] if len(items) == limit else None})

    # ---- POST
    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._body()
        except ValueError as e:
            return self._json({"error": f"Bad request: {e}"}, 400)

        if path.startswith("/v1/"):
            return self._v1(path, body)
        if not self._console_ok():
            return self._json({"error": "The console is not open from this address."}, 403)
        if not self._own_page():
            return self._json({"error": "Console actions are accepted from the console page only, as JSON."}, 403)

        if path == "/api/check":
            rx, lang = _rx(_text(body.get("rx_id"))), _text(body.get("lang"))
            attack = body.get("attack") or None
            external = body.get("label")
            if not rx or lang not in gate.LANGUAGES or (attack is not None and _text(attack) not in pipeline.ATTACKS):
                return self._json({"error": "unknown prescription, language or test"}, 400)
            emit = self._stream_open()
            key = (rx["id"], lang)
            try:
                if external:      # a translation pasted in from somewhere else
                    view = service.verify_external(DEMO, rx["id"], lang, rx["facts"], external, emit)
                elif attack:      # a planted error goes on the label the gate released, and on nothing else
                    with _labels_lock:
                        label = _labels.get(key)
                    if label is None:
                        return emit("error", {"error": NOTHING_PLANTED, "nothing_released": True})
                    view = service.verify_external(DEMO, rx["id"], lang, rx["facts"], label, emit, attack=attack)
                else:
                    view = service.issue(DEMO, rx["id"], lang, rx["facts"], body.get("use_library", True) is not False, emit)
                    with _labels_lock:
                        if view["verdict"] == "RELEASE":
                            _labels[key] = view["_result"]["label"]
                        else:
                            _labels.pop(key, None)
                result = dict(view["_result"])
                if "id" in view:
                    result.update(case_id=view["id"], origin=view["origin"], usage=view["usage"], receipt=view["receipt"])
                emit("verdict", result)
            except service.Unsupported as e:
                emit("error", {"error": f"Not supported: {e}"})
            except llm.LLMError as e:
                emit("error", {"error": str(e)})
            except Exception as e:  # never leave the page waiting on a silent crash
                emit("error", {"error": repr(e)})

        elif path == "/api/read":
            # Typed directions: code reads every word, then a second Claude call reads the text alone; code compares.
            emit = self._stream_open()
            text, lang = body.get("text"), _text(body.get("lang"))
            drug = _text(body.get("drug")).strip()
            try:
                if lang not in gate.LANGUAGES:
                    raise sig.Refused("choose the language the patient reads")
                if not _DRUG_RE.fullmatch(drug):
                    raise sig.Refused("the medicine name may hold up to 60 letters, digits and . , % / ( ) + -")
                out = sig.read_twice(text, body.get("warnings") or [], emit)
            except sig.Refused as e:
                out = {"agreed": False, "reasons": e.reasons, "stage": "input", "model_called": False}
            except Exception as e:  # never leave the page waiting on a silent crash
                out = {"agreed": False, "reasons": [f"refused: {e!r}"], "stage": "error", "model_called": False}
            text_sha = hashlib.sha256(str(text).encode()).hexdigest()[:16]
            rid = None
            if out["agreed"]:
                rid = "typed-" + service.facts_hash(out["facts"])[:12]
                with _typed_lock:
                    _typed.pop(rid, None)
                    _typed[rid] = {"facts": out["facts"], "lang": lang, "drug": drug, "text": sig.clean_text(text)}
                    while len(_typed) > MAX_TYPED:              # the oldest go first: memory stays bounded
                        _typed.pop(next(iter(_typed)))
            # The log keeps a hash of the text, never the text: refused text can hold anything a person typed.
            pipeline.audit("typed", rx_id=rid, agreed=out["agreed"], reasons=out["reasons"][:6], text_sha=text_sha,
                           model_called=out.get("model_called", False), reading_config=sig.reading_config())
            emit("done", {"agreed": out["agreed"], "reasons": out["reasons"], "model_called": out.get("model_called", False),
                          "rx": typed_entry(rid) if rid else None})

        elif path == "/api/audit":
            # A whole translation library through the gate. Nothing is stored and nothing reaches the sign-off queue.
            emit = self._stream_open()
            try:
                audit.run(audit.sample()["entries"] if body.get("sample") is True else body.get("entries"), emit)
            except audit.Rejected as e:
                emit("error", {"error": str(e)})
            except Exception as e:  # never leave the page waiting on a silent crash
                emit("error", {"error": repr(e)})

        elif path == "/api/suite":
            emit = self._stream_open()
            try:
                profile = _text(body.get("profile")) if _text(body.get("profile")) in pipeline.PROFILES else "standard"
                if _text(body.get("rx_id")) in pipeline.RX and _text(body.get("lang")) in gate.LANGUAGES:
                    pipeline.run_suite([body["rx_id"]], [body["lang"]], profile=profile, emit=emit, save=False)
                else:   # the full proof is hundreds of model calls: a deliberate command, never a stray click
                    emit("error", {"error": "The full proof runs from the command line: python app.py proof"})
            except Exception as e:
                emit("error", {"error": repr(e)})

        elif path == "/api/signoff":
            try:      # there is no action that releases a held label
                done = service.sign_off(DEMO, body.get("case_id"), body.get("pharmacist"), body.get("action"))
            except service.Refusal as e:
                return self._json({"error": str(e)}, e.status)
            self._json({"ok": True, "signoff": done})

        elif path in ("/api/library/approve", "/api/library/remove"):
            who = _text(body.get("reviewer")).strip()
            if not who:
                return self._json({"error": "A named reviewer is required."}, 400)
            fh, lang = _text(body.get("facts_hash")), _text(body.get("lang"))
            done = (store.library_approve(fh, lang, who[:120]) if path.endswith("approve")
                    else store.library_remove(fh, lang))
            if not done:
                return self._json({"error": "No such library entry."}, 404)
            pipeline.audit("library", case_id=f"{fh}:{lang}", pharmacist=who[:120],
                           outcome="Approved for reuse by a fluent reviewer" if path.endswith("approve")
                           else "Removed from the library")
            self._json({"ok": True})
        else:
            self._json({"error": "not found"}, 404)

    def _v1(self, path: str, body: dict):
        if path == "/v1/receipts/verify":   # anyone holding a receipt may check it
            return self._json({"valid": service.receipt_valid(body.get("receipt"))})
        tenant = self._v1_caller()
        if not tenant:
            return
        signoff = _SIGNOFF_PATH.fullmatch(path)
        if signoff:
            try:
                done = service.sign_off(tenant["id"], signoff.group(1), body.get("pharmacist"), body.get("action"))
            except service.Refusal as e:
                return self._json({"error": str(e)}, e.status)
            return self._json({"id": signoff.group(1), "signoff": done})
        if path not in ("/v1/labels", "/v1/verify"):
            return self._json({"error": "not found"}, 404)

        key = self.headers.get("Idempotency-Key")
        if key is not None:
            if not _IDEM_RE.fullmatch(key):
                return self._json({"error": "Idempotency-Key is 1 to 200 printable characters with no spaces."}, 400)
            asked = hashlib.sha256((path + "\n" + json.dumps(body, sort_keys=True, ensure_ascii=False)).encode()).hexdigest()
            state, first = store.idem_begin(tenant["id"], key, asked)
            if state == "replay":      # the answer the first request got. No second label, no second charge
                return self._json(json.loads(first["response_json"]), first["status"], {"Idempotent-Replay": "true"})
            if state == "conflict":
                return self._json({"error": "This Idempotency-Key was already used for a different request."}, 409)
            if state == "busy":
                return self._json({"error": "The first request with this Idempotency-Key is still being answered."},
                                  409, {"Retry-After": "2"})
        try:
            status, out = self._answer(tenant["id"], path, body)
        except BaseException:
            if key is not None:
                store.idem_clear(tenant["id"], key)
            raise
        if key is not None:
            # A verdict or a refusal is final and is what a repeat gets. No answer at all may be tried again.
            (store.idem_finish(tenant["id"], key, status, out) if status in (200, 422)
             else store.idem_clear(tenant["id"], key))
        self._json(out, status)

    def _answer(self, tenant_id: str, path: str, body: dict) -> tuple[int, dict]:
        nothing = {"label": None, "fallback": service.FALLBACK}
        for flag in ("use_library", "rewrite"):
            if not isinstance(body.get(flag, True), bool):
                return 400, {"error": f"Bad request: {flag} must be true or false"}
        try:
            if path == "/v1/labels":
                view = service.issue(tenant_id, body.get("rx_ref"), _text(body.get("lang")), body.get("facts"),
                                     body.get("use_library", True), rewrite=body.get("rewrite", True))
            else:
                view = service.verify_external(tenant_id, body.get("rx_ref"), _text(body.get("lang")), body.get("facts"),
                                               body.get("label"))
        except service.Unsupported as e:
            return 422, {"error": f"Not supported: {e}", "verdict": "REFUSED", **nothing}
        except llm.LLMError as e:
            return 503, {"error": f"No label was produced: {e}", "verdict": "UNAVAILABLE", **nothing}
        except Exception as e:
            return 500, {"error": f"Internal error: {type(e).__name__}", "verdict": "UNAVAILABLE", **nothing}
        return 200, service.public(view)


def serve(port: int = 8011, host: str = "127.0.0.1"):
    global _bound_host
    _bound_host = host
    store.ensure_tenant(DEMO, "Console demo")
    httpd = ThreadingHTTPServer((host, port), Handler)
    info = llm.describe()
    print(f"once  ->  http://{host}:{port}")
    print(f"model calls: {info['mode']} via {info['provider']} (writer {info['model']}, reader {info['reader_model']}), "
          f"{info['recordings']} recordings on disk, configuration {pipeline.config_id()}")
    if info.get("endpoint"):
        print(f"NOT THE REAL API: model calls go to {info['endpoint']}")
    if host not in LOOPBACK and not os.environ.get("ONCE_CONSOLE_TOKEN"):
        print("console is closed on this address (set ONCE_CONSOLE_TOKEN to open it); /v1 API is open to key holders")
    # A container is stopped with SIGTERM: finish what is being answered, then leave.
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        print("\nstopped")

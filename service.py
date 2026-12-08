"""The product surface: issue a label, or check a label written by something else.

Nothing here takes a patient name, a date of birth or a drug name. The caller
sends the dosing facts and its own opaque reference; that is all the service
stores and all the model ever sees.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path

import gate
import llm
import pipeline
import store

ROOT = Path(__file__).parent
VERBS = ["Take", "Give", "Inject", "Apply"]
_ALLOWED = set(gate.FACT_DEFAULTS) - {"extra_statements"} | {"verb"}
FALLBACK = "Print the English label and use a phone interpreter."

# What goes together. A record that says "inject 2 tablets by mouth" is a mapping error in the system that sent
# it, and a fluent translation of it would only hide that.
FITS = {
    "by_mouth": {"dose_unit": ["tablet", "capsule", "mL"], "verb": ["Take", "Give"]},
    "under_the_skin": {"dose_unit": ["unit", "mL"], "verb": ["Inject", "Give"]},
    "on_the_skin": {"dose_unit": ["thin_layer", "mL"], "verb": ["Apply"]},
}
SIGNOFF_ACTIONS = {
    "english_and_interpreter": "Dispensed with the English label and a phone interpreter",
    "retranslate": "Discarded; a new translation was requested",
}
# No real label is longer than this. A longer one is refused before any model reads it.
MAX_DIRECTIONS, MAX_WARNING, MAX_WARNINGS = 600, 400, 12
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#+-]{0,79}\Z")


class Unsupported(ValueError):
    """The directions are outside what this version can check. The caller must fall back to English."""


class Refusal(Exception):
    """A request the service will not carry out, with the HTTP status that says why."""
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------
# Scope guard: refuse anything the gate cannot model, instead of guessing
# --------------------------------------------------------------------------
def _printable_exactly(value) -> bool:
    """Doses are printed digit for digit, never rounded. Accepted: up to two decimal places, or three below 1
    (0.125). Anything finer, or a number like 1.125 that can be read as a thousand, is refused."""
    d = gate._dec(value).normalize()
    places = max(0, -d.as_tuple().exponent)
    return places <= 2 or (places == 3 and d < 1)


def validate_facts(facts) -> dict:
    if not isinstance(facts, dict):
        raise Unsupported("facts must be an object")
    problems = []
    unknown = sorted(str(k) for k in set(facts) - _ALLOWED)
    if unknown:
        problems.append("fields this version does not model: " + ", ".join(unknown))
    f = gate.full_facts(facts)
    verb = facts.get("verb", "Take")

    def number(name, lo, hi, whole=False):
        v = f[name]
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi and (not whole or float(v).is_integer())
        if not ok:
            problems.append(f"{name} must be {'a whole number ' if whole else ''}between {lo} and {hi}")
        elif not whole and not _printable_exactly(v):
            problems.append(f"{name} has more decimal places than a label can print without being misread")
        elif float(v).is_integer():
            f[name] = int(v)          # 3.0 and 3 are one prescription
        return ok

    def one_of(name, value, allowed):
        if not isinstance(value, str) or value not in allowed:
            problems.append(f"{name} must be one of " + ", ".join(allowed))

    one_of("verb", verb, VERBS)
    one_of("dose_unit", f["dose_unit"], gate.DOSE_UNITS)
    one_of("route", f["route"], gate.ROUTES)
    if f["dose_unit"] == "thin_layer":
        if f["dose_amount"]:
            problems.append("a thin layer takes no dose_amount")
    else:
        number("dose_amount", 0.01, 1000)
    has_times, has_gap = bool(f["times"]), bool(f["every_n"])
    if has_times == has_gap:
        problems.append("give either times + per, or every_n + interval_unit, not both and not neither")
    if has_times:
        number("times", 1, 24, whole=True)
        one_of("per", f["per"], gate.PERS)
    if has_gap:
        number("every_n", 1, 168, whole=True)
        one_of("interval_unit", f["interval_unit"], gate.INTERVAL_UNITS)
    if not isinstance(f["as_needed"], bool):
        problems.append("as_needed must be true or false")
    number("max_in_24h", 0, 1000)
    number("duration_days", 0, 366, whole=True)
    for name, allowed in (("timing", gate.TIMINGS), ("warnings", gate.WARNINGS)):
        v = f[name]
        if not isinstance(v, list) or any(not isinstance(x, str) or x not in allowed for x in v) or len(set(v)) != len(v):
            problems.append(f"{name} must be a list without repeats drawn from: " + ", ".join(allowed))
    if not problems:
        problems += _contradictions(f, verb)
    if problems:
        raise Unsupported("; ".join(problems))
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in f.items() if k != "extra_statements"}
    out["verb"] = verb
    return out


def _contradictions(f: dict, verb: str) -> list[str]:
    """Records that are well-formed and still cannot be right. Every value is already known to be in range."""
    out = []
    fits = FITS[f["route"]]
    if f["dose_unit"] not in fits["dose_unit"]:
        out.append(f"dose_unit {f['dose_unit']} does not fit route {f['route']} (expected " + " or ".join(fits["dose_unit"]) + ")")
    if verb not in fits["verb"]:
        out.append(f"verb {verb} does not fit route {f['route']} (expected " + " or ".join(fits["verb"]) + ")")
    timing = f["timing"]
    daily = bool(f["times"]) and f["per"] == "day"
    hourly = bool(f["every_n"]) and f["interval_unit"] == "hours"
    weekly = (bool(f["times"]) and f["per"] == "week") or (bool(f["every_n"]) and f["interval_unit"] == "weeks")
    if "with_food" in timing and "on_an_empty_stomach" in timing:
        out.append("timing says both with_food and on_an_empty_stomach")
    if "same_day_each_week" in timing and not weekly:
        out.append("same_day_each_week needs a weekly schedule")
    of_day = [t for t in timing if t in gate.TIMES_OF_DAY]
    if of_day and hourly:
        out.append("a time of day does not fit a dose every N hours")
    elif of_day and daily and len(of_day) != f["times"]:
        out.append(f"{f['times']} times a day needs {f['times']} times of day or none, not {len(of_day)}")
    elif len(of_day) > 1 and not daily:
        out.append("more than one time of day needs a schedule in times a day")
    if f["max_in_24h"]:
        if f["dose_unit"] == "thin_layer":
            out.append("a thin layer takes no max_in_24h")
        elif f["max_in_24h"] < f["dose_amount"]:
            out.append("max_in_24h is smaller than one dose")
        elif not f["as_needed"] and (daily or hourly):
            doses = f["times"] if daily else math.ceil(24 / f["every_n"])
            total = gate._dec(f["dose_amount"]) * doses
            if total > gate._dec(f["max_in_24h"]):
                out.append(f"the schedule adds up to {gate._num(total)} in 24 hours, above max_in_24h {gate._num(f['max_in_24h'])}")
    return out


def clean_ref(rx_ref) -> str:
    """The caller's own reference. Free text is refused: a reference is where a patient's name would leak in."""
    if rx_ref is None or rx_ref == "":
        return ""
    if not isinstance(rx_ref, str) or not _REF_RE.match(rx_ref):
        raise Unsupported("rx_ref must be your own reference: up to 80 letters, digits and . _ : / # + - "
                          "with no spaces, so that it cannot carry a name")
    return rx_ref


def clean_label(label) -> dict:
    """A translation supplied from outside, in the one shape the gate checks. Anything else is refused unread."""
    ok = (isinstance(label, dict) and isinstance(label.get("directions"), str) and label["directions"].strip()
          and isinstance(label.get("warnings", []), list) and all(isinstance(w, str) for w in label.get("warnings", [])))
    if not ok:
        raise Unsupported("label must be {directions: text, warnings: [text, ...]}")
    extra = sorted(str(k) for k in set(label) - {"directions", "warnings"})
    if extra:
        raise Unsupported("label has text this version would not check: " + ", ".join(extra))
    out = {"directions": label["directions"].strip(), "warnings": [w.strip() for w in label.get("warnings", []) if w.strip()]}
    if (len(out["directions"]) > MAX_DIRECTIONS or len(out["warnings"]) > MAX_WARNINGS
            or any(len(w) > MAX_WARNING for w in out["warnings"])):
        raise Unsupported(f"label is longer than a label can be: up to {MAX_DIRECTIONS} characters of directions "
                          f"and {MAX_WARNINGS} warnings of {MAX_WARNING}")
    try:
        gate.label_text(out).encode("utf-8")
    except UnicodeEncodeError:
        raise Unsupported("label is not valid text") from None
    return out


def facts_hash(facts: dict) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()[:20]


# --------------------------------------------------------------------------
# Signed receipts
# --------------------------------------------------------------------------
_key_lock = threading.Lock()
_key_cache: dict[str, bytes] = {}


def _signing_key() -> bytes:
    env = os.environ.get("ONCE_SIGNING_KEY")
    if env:
        return env.encode()
    path = ROOT / ".signing_key"
    with _key_lock:
        if str(path) not in _key_cache or not path.exists():
            try:      # created once, never world-readable, and never by two requests at the same moment
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as fh:
                    fh.write(secrets.token_hex(32))
            except FileExistsError:
                pass
            _key_cache[str(path)] = path.read_text().strip().encode()
        return _key_cache[str(path)]


def _sign(body: dict) -> str:
    msg = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8", "replace")
    return hmac.new(_signing_key(), msg, hashlib.sha256).hexdigest()


def make_receipt(**fields) -> dict:
    body = dict(fields)
    return {**body, "signature": _sign(body)}


def receipt_valid(receipt) -> bool:
    if not isinstance(receipt, dict) or "signature" not in receipt:
        return False
    body = {k: v for k, v in receipt.items() if k != "signature"}
    try:
        return hmac.compare_digest(_sign(body).encode(), str(receipt["signature"]).encode("utf-8", "replace"))
    except (TypeError, ValueError):
        return False


def label_sha(label: dict) -> str:
    return hashlib.sha256(gate.label_text(label).encode()).hexdigest()


# --------------------------------------------------------------------------
# Issue and check
# --------------------------------------------------------------------------
def _usage(*metas) -> dict:
    """What this verdict used. An answer served from a recording is not a model call and costs nothing now."""
    used = [m for m in metas if m]
    live = [m for m in used if not m.get("replayed")]
    return {"model_calls": len(live), "tokens_in": sum(m.get("tokens_in", 0) for m in live),
            "tokens_out": sum(m.get("tokens_out", 0) for m in live),
            "cost_usd": round(sum(m.get("cost_usd", 0) for m in live), 6),
            "recorded_answers": len(used) - len(live)}


def _finish(tenant_id, rx_ref, lang, facts, result, origin, usage, t0, earlier=()) -> dict:
    label_id = "lbl_" + uuid.uuid4().hex[:16]
    created = store.now()
    cfg = pipeline.config_id()
    fh = facts_hash(facts)
    receipt = make_receipt(receipt_for=label_id, issued_at=created, tenant=tenant_id, rx_ref=rx_ref, lang=lang,
                           facts_hash=fh, label_sha256=label_sha(result["label"]), verdict=result["verdict"],
                           origin=origin, config_id=cfg)
    reader_facts = (result.get("reader") or {}).get("facts") or {}
    evidence = {"lock": result["lock"], "rows": result.get("rows"), "reader_error": result.get("reader_error"),
                "back_translation": reader_facts.get("back_translation"),
                # Attempts the gate held before this one. Their text is not handed back, only why they were held.
                "earlier_attempts": [{"label_sha256": label_sha(a["label"]), "held_for": a["reasons"]} for a in earlier]}
    ms = int((time.time() - t0) * 1000)
    store.save_label({"id": label_id, "tenant_id": tenant_id, "created_at": created, "rx_ref": rx_ref, "lang": lang,
                      "facts_hash": fh, "facts_json": json.dumps(facts, sort_keys=True), "origin": origin,
                      "verdict": result["verdict"], "reasons_json": json.dumps(result["reasons"], ensure_ascii=False),
                      "label_json": json.dumps(result["label"], ensure_ascii=False),
                      "evidence_json": json.dumps(evidence, ensure_ascii=False), "config_id": cfg, **usage, "ms": ms,
                      "receipt_json": json.dumps(receipt, ensure_ascii=False)})
    for a in earlier:
        pipeline.audit("rewrite", case_id=label_id, tenant=tenant_id, rx_id=rx_ref, lang=lang,
                       label=gate.label_text(a["label"]), reasons=a["reasons"],
                       outcome="First attempt held by the gate; rewritten once and checked again")
    pipeline.audit("verdict", case_id=label_id, tenant=tenant_id, rx_id=rx_ref, lang=lang, origin=origin,
                   attack=(result.get("attack") or {}).get("kind"), verdict=result["verdict"],
                   reasons=result["reasons"], label=gate.label_text(result["label"]),
                   label_sha=receipt["label_sha256"][:16], config_id=cfg)
    released = result["verdict"] == "RELEASE"
    return {"id": label_id, "verdict": result["verdict"], "origin": origin, "lang": lang, "rx_ref": rx_ref,
            "english": result["source"],
            # A held translation is never handed back for printing.
            "label": result["label"] if released else None,
            "fallback": None if released else FALLBACK,
            "reasons": result["reasons"], "evidence": evidence, "usage": {**usage, "ms": ms}, "receipt": receipt,
            "_result": result}


def issue(tenant_id: str, rx_ref: str, lang: str, facts: dict, use_library: bool = True, emit=None,
          rewrite: bool = True) -> dict:
    """Write the label for these facts and gate it. Reuses a label that already passed for identical facts.
    If the gate holds a fresh label, the writer gets one more attempt, told why. That attempt faces the same gate,
    with a reader that knows nothing of the first one. After that the verdict stands."""
    emit = emit or (lambda *_: None)
    t0 = time.time()
    facts = validate_facts(facts)
    rx_ref = clean_ref(rx_ref)
    if lang not in gate.LANGUAGES:
        raise Unsupported("language must be one of " + ", ".join(gate.LANGUAGES))
    rx = {"id": rx_ref, "facts": facts}
    source = gate.render_english(facts)
    emit("source", {"source": source})
    fh = facts_hash(facts)
    cfg = pipeline.config_id()
    quiet = lambda ev, d: emit(ev, d) if ev != "verdict" else None   # noqa: E731

    banked = store.library_get(fh, lang) if use_library else None
    if banked:
        try:      # a stored entry is data like any other: a damaged one is dropped, neither trusted nor fatal
            label = clean_label(json.loads(banked["label_json"]))
            reader_facts = json.loads(banked["reader_facts_json"])
            if gate.reader_problems(reader_facts):
                raise ValueError("the stored reading is not in the agreed shape")
        except (ValueError, TypeError):
            store.library_remove(fh, lang)
            banked = None
    if banked:
        note = {"status": banked["status"], "approved_by": banked["approved_by"], "uses": banked["uses"] + 1}
        if banked["config_id"] == cfg:
            emit("label", {"label": label, "library": note})
            # No model call, but the code checks run again on every use.
            lock = gate.number_lock(source, label, lang)
            emit("lock", {"lock": lock})
            rows = gate.compare_facts(facts, reader_facts)
            emit("reader", {"reader": {"facts": reader_facts, "meta": None}, "reader_error": None, "rows": rows})
            result = {"rx_id": rx_ref, "lang": lang, "attack": None, "status": "ok", "source": source, "label": label,
                      "lock": lock, "rows": rows, "reader": {"facts": reader_facts}, "reader_error": None,
                      **gate.decide(lock, rows, None)}
            used = _usage()
        else:
            # The gate has changed since this label was read. Before it is reused it is read again, by the reader
            # as it is now: a receipt names one configuration, and that configuration must have done the reading.
            emit("label", {"label": label, "library": {**note, "read_again": True}})
            result = pipeline.check(rx, lang, label, None, emit=quiet)
            used = _usage((result.get("reader") or {}).get("meta"))
            if result["verdict"] == "RELEASE":
                store.library_reread(fh, lang, result["reader"]["facts"], cfg)
        if result["verdict"] == "RELEASE":
            store.library_used(fh, lang)
            return _finish(tenant_id, rx_ref, lang, facts, result, "library", used, t0)
        if "fail_closed" in result["caught_by"]:
            return _finish(tenant_id, rx_ref, lang, facts, result, "library", used, t0)   # no reader: held, entry kept
        store.library_remove(fh, lang)   # a stored label that no longer passes is dropped, then written anew below

    label = pipeline.translate(rx, lang)
    emit("label", {"label": {"directions": label["directions"], "warnings": label["warnings"]}, "meta": label["meta"]})
    result = pipeline.check(rx, lang, label, None, emit=quiet)
    metas = [label["meta"], (result.get("reader") or {}).get("meta")]
    earlier = []
    # A reader that did not answer is not something a rewrite can fix.
    if rewrite and result["verdict"] == "HOLD" and "fail_closed" not in result["caught_by"]:
        try:
            second = pipeline.translate(rx, lang, held=result["label"], objections=result["reasons"])
        except llm.LLMError:
            second = None   # no rewrite to be had: the hold stands
        if second:
            earlier.append({"label": result["label"], "reasons": result["reasons"]})
            emit("rewrite", {"held": result["label"], "reasons": result["reasons"]})
            emit("label", {"label": {"directions": second["directions"], "warnings": second["warnings"]},
                           "meta": second["meta"], "attempt": 2})
            result = pipeline.check(rx, lang, second, None, emit=quiet)
            metas += [second["meta"], (result.get("reader") or {}).get("meta")]
    result["earlier_attempts"] = earlier
    if result["verdict"] == "RELEASE":
        store.library_put(fh, lang, source, result["label"], result["reader"]["facts"], cfg)
    return _finish(tenant_id, rx_ref, lang, facts, result, "once", _usage(*metas), t0, earlier)


def verify_external(tenant_id: str, rx_ref: str, lang: str, facts: dict, label: dict, emit=None,
                    attack: str | None = None) -> dict:
    """Gate a translation that something else wrote: another vendor, a template, a person."""
    emit = emit or (lambda *_: None)
    t0 = time.time()
    facts = validate_facts(facts)
    rx_ref = clean_ref(rx_ref)
    if lang not in gate.LANGUAGES:
        raise Unsupported("language must be one of " + ", ".join(gate.LANGUAGES))
    clean = clean_label(label)
    rx = {"id": rx_ref, "facts": facts}
    emit("source", {"source": gate.render_english(facts)})
    emit("label", {"label": clean})
    result = pipeline.check(rx, lang, clean, attack, emit=lambda ev, d: emit(ev, d) if ev != "verdict" else None)
    if result.get("status") != "ok":
        return {"status": result.get("status"), "error": result.get("error"), "_result": result}
    usage = _usage((result.get("reader") or {}).get("meta"), (result.get("attack") or {}).get("meta"))
    return _finish(tenant_id, rx_ref, lang, facts, result, "external", usage, t0)


def sign_off(tenant_id: str, label_id, pharmacist, action) -> dict:
    """Record what a named pharmacist did about a held label. There is no action that releases it."""
    who = str(pharmacist or "").strip()[:120]
    if not who:
        raise Refusal(400, "A named pharmacist is required.")
    if not isinstance(action, str) or action not in SIGNOFF_ACTIONS:
        raise Refusal(403, "A held label cannot be released. It can only be replaced.")
    row = store.get_label(tenant_id, str(label_id or ""))
    if not row or row["verdict"] != "HOLD" or not store.save_signoff(row["id"], tenant_id, who, action, SIGNOFF_ACTIONS[action]):
        raise Refusal(404, "That label is not waiting for review.")
    pipeline.audit("signoff", case_id=row["id"], tenant=tenant_id, pharmacist=who, action=action,
                   outcome=SIGNOFF_ACTIONS[action])
    return store.get_signoff(row["id"])


def public(view: dict) -> dict:
    return {k: v for k, v in view.items() if not k.startswith("_")}

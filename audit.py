"""Audit a translation library: every entry through the gate, before a patient ever sees one of them.

Pharmacies and their software vendors already own libraries of translated directions. Nothing checks an entry once
it is in the library. An audit takes each entry (the English directions as the pharmacy system stores them, and the
translation it prints), reads the English with the code reading of sig.py, and puts the translation through the same
gate as a new label: the number lock, the blind reader, the facts match. Nothing is written to the label store and
nothing goes to the pharmacist's queue: the result is a report, and one line in the log says the audit ran.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import re
import time
from pathlib import Path

import gate
import pipeline
import service
import sig

ROOT = Path(__file__).parent
SAMPLE = ROOT / "data" / "sample_library.json"
MAX_ENTRIES = 100
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#+-]{0,39}\Z")
_WARNING_CODE = {sentence: code for code, sentence in gate.WARNING_EN.items()}


class Rejected(ValueError):
    """The library itself is not in a shape that can be audited. Nothing was read."""


def sample() -> dict:
    return json.loads(SAMPLE.read_text())


def clean(entries) -> list[dict]:
    """The one shape an audit reads. Anything else is refused before any entry is checked."""
    if not isinstance(entries, list) or not entries:
        raise Rejected("send a list of entries")
    if len(entries) > MAX_ENTRIES:
        raise Rejected(f"up to {MAX_ENTRIES} entries per audit")
    out, seen = [], set()
    for n, e in enumerate(entries, 1):
        if not isinstance(e, dict):
            raise Rejected(f"entry {n} is not an object")
        eid = e.get("id") if isinstance(e.get("id"), str) and e.get("id") else f"row-{n}"
        if not _ID_RE.match(eid) or eid in seen:
            raise Rejected(f"entry {n}: the id must be unique, up to 40 letters, digits and . _ : / # + -, no spaces")
        seen.add(eid)
        if e.get("lang") not in gate.LANGUAGES:
            raise Rejected(f"{eid}: lang must be one of " + ", ".join(gate.LANGUAGES))
        if not isinstance(e.get("english"), str):
            raise Rejected(f"{eid}: english must be the English directions as text")
        warnings = e.get("english_warnings", [])
        if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
            raise Rejected(f"{eid}: english_warnings must be a list of text")
        out.append({"id": eid, "lang": e["lang"], "english": e["english"], "english_warnings": [w.strip() for w in warnings],
                    "translation": e.get("translation")})
    return out


def one(entry: dict) -> dict:
    """Audit one entry. A held entry says why; an entry the gate cannot read is NOT AUDITED, never passed."""
    row = {"id": entry["id"], "lang": entry["lang"], "english": entry["english"], "english_warnings": entry["english_warnings"],
           "translation": entry["translation"], "caught_by": [], "reasons": []}
    unknown = [w for w in entry["english_warnings"] if w not in _WARNING_CODE]
    if unknown:
        return {**row, "verdict": "NOT_AUDITED", "reasons": [f"a warning this version does not model: '{unknown[0]}'"]}
    try:
        facts = sig.parse(entry["english"], [_WARNING_CODE[w] for w in entry["english_warnings"]])["facts"]
        label = service.clean_label(entry["translation"])
    except sig.Refused as e:
        return {**row, "verdict": "NOT_AUDITED", "reasons": ["English directions: " + r for r in e.reasons]}
    except service.Unsupported as e:
        return {**row, "verdict": "NOT_AUDITED", "reasons": ["translation: " + str(e)]}
    r = pipeline.check({"id": entry["id"], "facts": facts}, entry["lang"], label)
    reader = r.get("reader") or {}
    meta = reader.get("meta") or {}
    return {**row, "verdict": r["verdict"], "reasons": r.get("reasons", []), "caught_by": r.get("caught_by") or [],
            "reader_error": r.get("reader_error"), "back_translation": (reader.get("facts") or {}).get("back_translation"),
            "replayed": bool(meta.get("replayed")), "cost_usd": 0.0 if meta.get("replayed") else meta.get("cost_usd") or 0.0}


def run(entries, emit=None, workers: int = 6) -> dict:
    """Audit every entry, emitting each result as it is ready. Returns the summary."""
    emit = emit or (lambda event, data: None)
    entries = clean(entries)
    t0, rows = time.time(), []
    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(one, e): e for e in entries}
        for f in cf.as_completed(futures):
            try:
                row = f.result()
            except Exception as e:     # an error inside the check holds the entry, as the gate does
                e0 = futures[f]
                row = {"id": e0["id"], "lang": e0["lang"], "english": e0["english"], "translation": e0["translation"],
                       "verdict": "HOLD", "reasons": [f"the check itself failed ({e!r}); held by default"], "caught_by": []}
            rows.append(row)
            emit("entry", row)
    order = {e["id"]: i for i, e in enumerate(entries)}
    rows.sort(key=lambda r: order[r["id"]])
    summary = summarize(rows, time.time() - t0)
    report_sha = hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    pipeline.audit("library_audit", entries=summary["entries"], released=summary["released"], held=summary["held"],
                   not_audited=summary["not_audited"], report_sha=report_sha[:16], config_id=pipeline.config_id())
    summary["report_sha"] = report_sha[:16]
    emit("done", summary)
    return {"summary": summary, "rows": rows}


def summarize(rows: list[dict], seconds: float = 0.0) -> dict:
    held = [r for r in rows if r["verdict"] == "HOLD"]
    layers = {"code only": 0, "reader only": 0, "both": 0, "no answer": 0}
    for r in held:
        by = set(r.get("caught_by") or [])
        if r.get("reader_error"):
            layers["no answer"] += 1
        elif by == {"lock"}:
            layers["code only"] += 1
        elif by == {"reader"}:
            layers["reader only"] += 1
        else:
            layers["both"] += 1
    return {"entries": len(rows), "released": sum(r["verdict"] == "RELEASE" for r in rows), "held": len(held),
            "not_audited": sum(r["verdict"] == "NOT_AUDITED" for r in rows), "by_layer": layers,
            "recorded_answers": sum(1 for r in rows if r.get("replayed")),
            "model_cost_usd": round(sum(r.get("cost_usd") or 0.0 for r in rows), 4), "seconds": round(seconds, 1),
            "config_id": pipeline.config_id()}

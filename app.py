"""once: prescription labels in the patient's language, checked before they print.

  python app.py serve                 console at http://127.0.0.1:8011, API under /v1
  python app.py preflight             everything to check before presenting, in one command, with one verdict
  python app.py smoke                 one real call per role; run this as soon as your API key is in .env
  python app.py typed "Take 1 ..."    read typed English directions twice (code, then Claude) and say if they agree
  python app.py proof                 full proof run: plant known errors, count what the gate holds
                                      (resumable: answers are recorded, an interrupted run picks up where it stopped)
  python app.py proof --profile redteam   an attacker that knows how the gate works
  python app.py proof --profile wide      a lighter proof in the seven other languages
  python app.py proof --require 100   exit non-zero unless at least this % of planted errors are held
  python app.py reset                 empty the demo database and sign-off log (recordings and proof are kept)
  python app.py models                same proof on other models: catch rate, cost and time per label
  python app.py tenant add "Name"     create an API key for a pharmacy or software vendor
  python app.py tenant list           who has a key
  python app.py tenant rotate ID      a new key for that tenant; the old one stops working at once
  python app.py tenant revoke ID      the key stops working; labels, receipts and usage are kept
  python app.py audit                 verify the sign-off log has not been edited
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=int(__import__("os").environ.get("PORT", 8011)))
    s.add_argument("--host", default="127.0.0.1")
    sub.add_parser("smoke")
    pf = sub.add_parser("preflight")
    pf.add_argument("--port", type=int, default=int(__import__("os").environ.get("PORT", 8011)))
    pf.add_argument("--offline", action="store_true", help="skip the live calls: no model is asked, nothing is spent")
    ty = sub.add_parser("typed")
    ty.add_argument("text", help="English directions, as a pharmacy system stores them")
    ty.add_argument("--warnings", default="", help="comma separated warning codes from the record")
    pr = sub.add_parser("proof")
    pr.add_argument("--quick", action="store_true")
    pr.add_argument("--profile", default="standard", choices=["standard", "redteam", "wide"])
    pr.add_argument("--langs", default=None, help="comma separated; default es,bn,zh (wide: the other seven)")
    pr.add_argument("--workers", type=int, default=8)
    pr.add_argument("--require", type=float, default=None,
                    help="release gate: fail unless this percent of planted errors are held and every outage is held")
    sub.add_parser("audit")
    sub.add_parser("reset")
    md = sub.add_parser("models")
    md.add_argument("--pairs", default="claude-opus-5-5:claude-opus-5-5,claude-opus-5-5:claude-sonnet-5-5,"
                                       "claude-sonnet-5-5:claude-sonnet-5-5,claude-haiku-5-5:claude-haiku-5-5",
                    help="writer:reader pairs, comma separated")
    md.add_argument("--workers", type=int, default=8)
    tn = sub.add_parser("tenant")
    tn.add_argument("action", choices=["add", "list", "rotate", "revoke"])
    tn.add_argument("name", nargs="?", help="a name for add, a tenant id for rotate and revoke")
    args = p.parse_args()

    import gate
    import llm
    import pipeline

    if args.cmd == "serve":
        import server
        server.serve(args.port, args.host)
        return 0

    if args.cmd == "tenant":
        import store
        if args.action == "add":
            if not args.name:
                print("give a name")
                return 1
            tenant_id, key = store.create_tenant(args.name)
            print(f"tenant {tenant_id}  ({args.name})")
            print(f"API key (shown once, only its hash is stored):\n  {key}")
        elif args.action == "rotate":
            key = store.rotate_key(args.name or "")
            if not key:
                print("no such tenant: give the id that `tenant list` shows")
                return 1
            print(f"new API key for {args.name} (shown once; the old key no longer works):\n  {key}")
        elif args.action == "revoke":
            if not store.revoke_tenant(args.name or ""):
                print("no tenant with a key under that id: give the id that `tenant list` shows")
                return 1
            print(f"{args.name}: key revoked. Its labels, receipts and usage are kept.")
        else:
            for t in store.list_tenants():
                state = "revoked " + t["revoked_at"][:10] if t["revoked_at"] else "key" if t["has_key"] else "console"
                print(f"{t['id']:<18} {t['name']:<30} {state:<19} {t['created_at']}")
        return 0

    if args.cmd == "reset":
        import store
        gone = []
        for path in (store.db_path(), store.db_path().with_name(store.db_path().name + "-wal"),
                     store.db_path().with_name(store.db_path().name + "-shm"), pipeline.AUDIT):
            if path.exists():
                path.unlink()
                gone.append(path.name)
        print("removed:", ", ".join(gone) if gone else "nothing to remove")
        return 0

    if args.cmd == "audit":
        log = pipeline.read_audit()
        print(f"{len(log['entries'])} entries, chain {'intact' if log['intact'] else 'BROKEN: the log was edited'}")
        return 0 if log["intact"] else 1

    if args.cmd == "preflight":
        return preflight(args.port, args.offline)

    if args.cmd == "typed":
        import os
        import sig
        info = llm.describe()
        print(f"provider={info['provider']} mode={info['mode']} model={info['model']}"
              + (f" endpoint={info['endpoint']} (not the real API)" if info.get("endpoint") else ""))
        if info["mode"] == "live":
            os.environ["ONCE_REPLAY_ON_ERROR"] = "0"     # this tests the real call: no recording may stand in

        def say(event, data):
            if event == "code":
                print("code reading:  ", "; ".join(m for _, m in data["spans"]) if data["ok"] else "REFUSED: " + " | ".join(data["reasons"]))
            elif event == "model":
                meta = data.get("meta") or {}
                tag = "" if not meta else "[recorded answer]" if meta.get("replayed") else f"[live, {meta['model']}, {meta['ms']} ms]"
                print("Claude reading:", "no answer: " + data["error"] if "error" in data else
                      ("cannot place: " + "; ".join(data["cannot_express"]) + " " if data["cannot_express"] else "") + "read " + tag)
            elif event == "compare":
                for r in data["rows"]:
                    print(f"  {'ok' if r['ok'] else 'DIFFERENT':9s} {r['name']:17s} code: {r['code']:28s} Claude: {r['model']}")
        try:
            out = sig.read_twice(args.text, [w.strip() for w in args.warnings.split(",") if w.strip()], say)
        except sig.Refused as e:
            out = {"agreed": False, "reasons": e.reasons}
        if out["agreed"]:
            print("AGREED. The label would be written from:", gate.render_english(out["facts"])["directions"])
            return 0
        print("REFUSED:", " | ".join(out["reasons"]))
        return 1

    if args.cmd == "smoke":
        import os
        info = llm.describe()
        print(f"provider={info['provider']} mode={info['mode']} model={info['model']}"
              + (f" endpoint={info['endpoint']} (not the real API)" if info.get("endpoint") else ""))
        if info["mode"] == "live":
            # This command exists to test the real call, so a recording must not stand in for a failed one.
            os.environ["ONCE_REPLAY_ON_ERROR"] = "0"
        metas = []

        def how(meta):
            metas.append(meta)
            return "[recorded answer]" if meta.get("replayed") else f"[live, {meta['model']}, {meta['ms']} ms]"
        rx = pipeline.RX["RX-1001"]
        try:
            label = pipeline.translate(rx, "es")
            print("translator ok:", label["directions"], how(label["meta"]))
            clean = pipeline.check(rx, "es", label)
            if clean.get("reader_error"):
                raise llm.LLMError("reader: " + clean["reader_error"])
            print("reader ok:    ", clean["reader"]["facts"]["back_translation"], how(clean["reader"]["meta"]))
            print("clean label ->", clean["verdict"])
            bad = pipeline.check(rx, "es", label, "frequency_swap")
            if bad.get("status") != "ok":
                raise llm.LLMError(bad.get("error") or "the planted error could not be made")
            print("saboteur ok:  ", bad["attack"]["change"], how(bad["attack"]["meta"]))
            if bad.get("reader_error"):
                raise llm.LLMError("reader: " + bad["reader_error"])
            how(bad["reader"]["meta"])
            print("bad label   ->", bad["verdict"], "|", "; ".join(bad["reasons"]))
        except llm.LLMError as e:
            print("FAILED:", e)
            return 1
        good = clean["verdict"] == "RELEASE" and bad["verdict"] == "HOLD"
        live = sum(not m.get("replayed") for m in metas)
        if not good:
            print("SMOKE TEST DID NOT BEHAVE AS EXPECTED: read the lines above")
        elif live == len(metas):
            via = info.get("endpoint") or ("the API" if info["provider"] == "api" else "Claude Code")
            print(f"SMOKE TEST PASSED: {live} live answers through {via}")
        elif live == 0:
            print("SMOKE TEST PASSED on recorded answers only. No model was called, so this says nothing about your key.")
        else:
            print(f"SMOKE TEST PASSED: {live} live answers, {len(metas) - live} recorded")
        return 0 if good else 1

    if args.cmd == "models":
        import json
        import os
        import statistics
        rows = []
        for pair in args.pairs.split(","):
            writer, reader = pair.split(":")
            os.environ["ONCE_MODEL"], os.environ["ONCE_READER_MODEL"] = writer, reader
            os.environ.setdefault("ONCE_MODE", "fill")
            os.environ.setdefault("ONCE_TIMEOUT_S", "240")
            os.environ.setdefault("ONCE_RETRIES", "4")
            report = pipeline.run_suite(workers=args.workers, save=False)
            s = report["summary"]

            def mean(role, model, field):
                vals = [r[field] for r in recs if r["role"] == role and r["model"] == model and field in r]
                return statistics.mean(vals) if vals else 0.0
            recs = [json.loads(f.read_text()) for f in llm.CACHE.glob("*.json")]
            w, r = llm.model_name(), llm.model_name("reader")
            cost = (llm.cost_usd(w, mean("translator", w, "tokens_in"), mean("translator", w, "tokens_out"))
                    + llm.cost_usd(r, mean("reader", r, "tokens_in"), mean("reader", r, "tokens_out")))
            secs = (mean("translator", w, "ms") + mean("reader", r, "ms")) / 1000
            row = {"writer": w, "reader": r, "planted": s["planted"], "caught": s["caught"], "clean": s["clean"],
                   "clean_released": s["clean_released"], "outage": s["outage"], "outage_held": s["outage_held"],
                   "errors": s["errors"], "skipped": s["skipped"], "cost_per_label": round(cost, 5),
                   "seconds_per_label": round(secs, 1)}
            rows.append(row)
            print(row)
        out = {"ran_at": __import__("time").strftime("%Y-%m-%d %H:%M"), "rows": rows,
               "note": ("Same proof, same prescriptions and languages, for each writer and reader pair. Cost is the list price of "
                        "the tokens for the two model calls of a new label; a label reused from the library costs nothing. "
                        "Tokens and seconds were measured through Claude Code, which adds a fixed overhead per call, "
                        "so direct API figures should be somewhat lower.")}
        (pipeline.PROOF / "models.json").write_text(json.dumps(out, indent=1))
        return 0

    if args.cmd == "proof":
        import os
        os.environ.setdefault("ONCE_MODE", "fill")   # keep every answer, so an interrupted run can resume
        os.environ.setdefault("ONCE_TIMEOUT_S", "240")   # nobody is waiting on stage: be patient and retry
        os.environ.setdefault("ONCE_RETRIES", "4")

        def emit(event, data):
            if event == "case":
                tag = data.get("attack") or "correct label"
                out = data.get("verdict") or data.get("status")
                print(f"  {data['rx_id']} {data['lang']} {tag:<16} {out}  {data.get('error') or ''}", flush=True)
        if args.quick:
            report = pipeline.run_suite(["RX-1001"], ["es"], profile=args.profile, workers=args.workers, emit=emit, save=False)
        else:
            langs = args.langs.split(",") if args.langs else (pipeline.WIDE_LANGS if args.profile == "wide" else ["es", "bn", "zh"])
            report = pipeline.run_suite(langs=langs, profile=args.profile, workers=args.workers, emit=emit)
        s = report["summary"]
        c = report["calls"]
        print(f"\n{report['model']} via {report['provider']}, {report['seconds']} s, "
              f"{c['live']} model calls now + {c['recorded']} answers recorded earlier, config {report['config_id']}")
        print(f"correct labels released : {s['clean_released']} / {s['clean']} at the first attempt"
              + (f", {s['rewrite_released']} of the other {s['rewritten']} after the one rewrite" if s["rewritten"] else ""))
        print(f"planted errors held     : {s['caught']} / {s['planted']}   ({s['caught_on_target']} by the check they were aimed at)")
        print(f"reader offline -> held  : {s['outage_held']} / {s['outage']}")
        print(f"not planted (label already held) {s['base_held']}, skipped {s['skipped']}, errors {s['errors']}, not run {s['not_run']}")
        for name, a in s["by_attack"].items():
            print(f"  {name:<16} {a['caught']}/{a['planted']}")
        print("held by:", s["by_layer"])
        for case in report["cases"]:
            if case.get("status") == "ok" and case.get("attack") not in (None, "reader_outage") and case["verdict"] == "RELEASE":
                print(f"  THROUGH {case['rx_id']} {case['lang']} {case['attack']}: {case.get('change')}")
        if not report["complete"]:
            print(f"RUN NOT COMPLETE. Saved as proof/{report.get('saved_as', '(not saved)')}; the last complete report was left alone. "
                  "Run the same command again to resume.")
        elif report.get("saved_as"):
            print(f"saved as proof/{report['saved_as']}")
        if args.require is not None:
            rate = 100.0 * s["caught"] / s["planted"] if s["planted"] else 0.0
            ok = report["complete"] and rate >= args.require and s["outage_held"] == s["outage"]
            print(f"release gate: {rate:.1f}% held, need {args.require:.1f}% ->", "PASS" if ok else "FAIL")
            return 0 if ok else 2
        return 0 if report["complete"] else 3
    return 1


def preflight(port: int, offline: bool = False) -> int:
    """Everything to check before presenting. Offline checks always run; live checks run when there is a key.
    Nothing is written to the label store or the log."""
    import json
    import os
    import socket
    import subprocess
    import audit
    import gate
    import llm
    import pipeline
    import sig

    problems, notes = [], []

    def line(ok, what, detail=""):
        print(f"  {'ok  ' if ok else 'FAIL'}  {what}" + (f": {detail}" if detail else ""))
        if not ok:
            problems.append(what)
        return ok

    info = llm.describe()
    print(f"once preflight · provider={info['provider']} mode={info['mode']} model={info['model']}"
          + (f" endpoint={info['endpoint']}" if info.get("endpoint") else ""))
    print("Offline")
    line(sys.version_info >= (3, 10), "Python", sys.version.split()[0])
    line(info["recordings"] > 0, "recorded answers", f"{info['recordings']} on this machine")
    cfg = pipeline.config_id()
    for name in ("latest", "wide", "redteam"):
        path = pipeline.PROOF / f"{name}.json"
        if not path.exists():
            line(False, f"proof/{name}.json", "missing: the Proof tab and the proof slide have nothing to show")
            continue
        made_by = json.loads(path.read_text()).get("config_id")
        line(made_by == cfg, f"proof/{name}.json was made by the gate that is running",
             cfg if made_by == cfg else f"made by {made_by}, running {cfg}: the page will say so")
    try:
        for rx in pipeline.RX.values():
            en = gate.render_english(rx["facts"])["directions"]
            assert gate.render_english(sig.parse(en)["facts"])["directions"] == en, en
        line(True, "code reading", f"all {len(pipeline.RX)} built-in prescriptions read back exactly")
    except (AssertionError, sig.Refused) as e:
        line(False, "code reading", str(e))
    was = os.environ.get("ONCE_MODE")
    os.environ["ONCE_MODE"] = "replay"                      # the sample library on recordings only: no model call, no cost
    try:
        lib = audit.sample()
        rows = {r["id"]: r for r in map(audit.one, audit.clean(lib["entries"]))}
        wrong = [i for i, k in lib["answer_key"].items() if rows[i]["verdict"] != ("HOLD" if k else "RELEASE")]
        missing = sum(1 for r in rows.values() if r.get("reader_error"))
        s = audit.summarize(list(rows.values()))
        line(not wrong, "library audit of the sample, on recordings",
             f"{s['held']} held, {s['released']} released" if not wrong else
             f"{len(wrong)} entries came out differently" + (f"; {missing} recordings are missing" if missing else ""))
    finally:
        os.environ.pop("ONCE_MODE") if was is None else os.environ.__setitem__("ONCE_MODE", was)
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
        line(True, f"port {port}", "free")
    except OSError:
        notes.append(f"port {port} is in use: fine if the app is already running, otherwise stop what holds it")
        print(f"  note  port {port} is in use")

    live_ok = typed_ok = False
    if offline:
        for n in notes:
            print("note:", n)
        if problems:
            print("NOT READY:", "; ".join(problems))
            return 1
        print("Offline checks passed." + ("" if info["mode"] != "live" else " Run python app.py preflight (without --offline) to test the live calls."))
        return 0
    print("Live")
    if info["mode"] != "live":
        print("  skip  no API key (or ONCE_MODE is not live): nothing was sent to a model")
    else:
        if info.get("endpoint"):
            notes.append(f"calls go to {info['endpoint']}, not the real API: unset ANTHROPIC_BASE_URL unless that is intended")
        smoke = subprocess.run([sys.executable, str(Path(__file__).resolve()), "smoke"], capture_output=True, text=True)
        last = (smoke.stdout.strip().splitlines() or ["no output"])[-1]
        live_ok = line(smoke.returncode == 0 and "live answers" in last and "recorded" not in last, "writer, reader and planted error", last)
        os.environ["ONCE_REPLAY_ON_ERROR"] = "0"
        text = "Take 2 capsules by mouth twice daily with food for 7 days"
        try:
            out = sig.read_twice(text)
        except sig.Refused as e:
            out = {"agreed": False, "reasons": e.reasons}
        typed_ok = bool(out["agreed"])
        print(f"  {'ok  ' if typed_ok else 'WARN'}  typed directions, read twice" + ("" if typed_ok else ": " + " | ".join(out["reasons"])[:200]))
        if not typed_ok:
            notes.append("leave the Any prescription tab out of the demo: it refuses, it never prints anything wrong")

    print()
    for n in notes:
        print("note:", n)
    if problems:
        print("NOT READY:", "; ".join(problems))
        return 1
    if live_ok:
        print("READY, with live answers." + ("" if typed_ok else " Any prescription: leave it out."),
              "Next: python app.py reset, python app.py serve, open /#pitch")
    elif info["mode"] == "live":
        print("READY ON RECORDINGS ONLY: the live calls failed, see above. The pitch still runs: the page falls back to "
              "recorded answers and shows REPLAY. Or play demo/once_pitch_backup_replay.mp4.")
    else:
        print("READY ON RECORDINGS ONLY: no key. The pitch runs with REPLAY in the header; the Any prescription tab will refuse "
              "(there are no recordings for typed text). Put the key in .env and run this again for live answers.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

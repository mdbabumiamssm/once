"""Library audit: every entry of a translation library through the gate, nothing stored but a log line."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
_tmp = tempfile.mkdtemp(prefix="once-audit-")
os.environ.setdefault("ONCE_MODE", "replay")
os.environ.setdefault("ONCE_DB", str(Path(_tmp) / "test.db"))
os.environ.setdefault("ONCE_SIGNING_KEY", "test-signing-key")

import audit  # noqa: E402
import gate  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402
import sig  # noqa: E402
import store  # noqa: E402

LIB = audit.sample()
KEY = LIB["answer_key"]
META = {"model": "fake", "provider": "fake", "replayed": False, "ms": 1, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
_WARN = {v: k for k, v in gate.WARNING_EN.items()}


def fooled_reader():
    """A stand-in reader that reports what each entry was meant to say, whatever the label says. Only code can catch
    an error against it, so it shows what code alone holds."""
    meant = {}
    for e in LIB["entries"]:
        f = sig.parse(e["english"], [_WARN[w] for w in e["english_warnings"]])["facts"]
        meant[gate.label_text(e["translation"])] = {**{k: f[k] for k in sig._FIELDS if k != "verb"}, "warnings": f["warnings"],
                                                    "back_translation": e["english"], "extra_statements": []}

    def read_back(lang, label):
        return {"facts": dict(meant[gate.label_text(label)]), "meta": dict(META)}
    return read_back


class LibraryAudit(unittest.TestCase):
    def setUp(self):
        self._real = pipeline.read_back
        self._audit, pipeline.AUDIT = pipeline.AUDIT, Path(tempfile.mkdtemp(prefix="once-audit-log-")) / "audit.jsonl"

    def tearDown(self):
        pipeline.read_back = self._real
        pipeline.AUDIT = self._audit

    def test_the_sample_is_what_it_says(self):
        self.assertEqual(len(LIB["entries"]), 27)
        self.assertEqual(sum(1 for v in KEY.values() if v), 7)
        self.assertEqual({e["lang"] for e in LIB["entries"]}, {"es", "bn", "zh"})
        for e in LIB["entries"]:                                   # every English entry reads back exactly
            facts = sig.parse(e["english"], [_WARN[w] for w in e["english_warnings"]])["facts"]
            self.assertEqual(gate.render_english(facts)["directions"], e["english"])

    def test_code_alone_holds_the_errors_it_can_see_and_releases_every_correct_entry(self):
        pipeline.read_back = fooled_reader()
        rows = {r["id"]: r for r in audit.run(LIB["entries"])["rows"]}
        for eid, planted in KEY.items():
            with self.subTest(eid=eid, planted=planted and planted["attack"]):
                if planted is None:
                    self.assertEqual(rows[eid]["verdict"], "RELEASE", rows[eid]["reasons"])
                elif planted["attack"] in ("once_trap", "dose_x10", "mixed_language", "drop_warning", "wrong_language"):
                    self.assertEqual(rows[eid]["verdict"], "HOLD")
                    self.assertIn("lock", rows[eid]["caught_by"])
                else:                                               # a day/week swap or a reversed instruction: no number moves
                    self.assertEqual(rows[eid]["verdict"], "RELEASE")

    def test_with_the_recorded_reader_every_planted_error_is_held(self):
        if not any(Path(llm.CACHE).glob("*.json")):
            self.skipTest("no recordings here")
        out = audit.run(LIB["entries"])
        rows = {r["id"]: r for r in out["rows"]}
        if any(r.get("reader_error") for r in rows.values()):
            self.skipTest("this machine does not hold every recording of the proof run")
        for eid, planted in KEY.items():
            self.assertEqual(rows[eid]["verdict"], "HOLD" if planted else "RELEASE", (eid, planted, rows[eid]["reasons"]))
        self.assertEqual(out["summary"]["by_layer"], {"code only": 1, "reader only": 2, "both": 4, "no answer": 0})

    def test_no_answer_from_the_reader_holds_every_entry(self):
        def down(lang, label):
            raise llm.LLMError("no answer")
        pipeline.read_back = down
        out = audit.run(LIB["entries"][:5])
        self.assertTrue(all(r["verdict"] == "HOLD" for r in out["rows"]))
        self.assertEqual(out["summary"]["by_layer"]["no answer"], 5)

    def test_an_audit_stores_nothing_and_logs_one_line(self):
        pipeline.read_back = fooled_reader()
        before = len(store.list_labels("demo", limit=200))
        out = audit.run(LIB["entries"])
        self.assertEqual(len(store.list_labels("demo", limit=200)), before)
        log = pipeline.read_audit()
        lines = [e for e in log["entries"] if e["kind"] == "library_audit"]
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["entries"], lines[0]["held"]), (27, out["summary"]["held"]))
        self.assertEqual(lines[0]["report_sha"], out["summary"]["report_sha"])
        self.assertTrue(log["intact"])

    def test_entries_the_gate_cannot_read_are_not_audited_never_passed(self):
        pipeline.read_back = fooled_reader()
        good = LIB["entries"][0]
        cases = [{**good, "id": "a", "english": "Take 1 tablet by mouth daily for pain"},
                 {**good, "id": "b", "english_warnings": ["Take with a big glass of water."]},
                 {**good, "id": "c", "translation": {"directions": ""}},
                 {**good, "id": "d", "translation": "not an object"}]
        rows = audit.run(cases)["rows"]
        self.assertEqual([r["verdict"] for r in rows], ["NOT_AUDITED"] * 4)
        self.assertTrue(all(r["reasons"] for r in rows))

    def test_a_library_that_is_not_in_shape_is_refused_before_any_entry_is_read(self):
        good = LIB["entries"][0]
        for bad in ([], "entries", [good] * 2, [{**good, "lang": "xx"}], [{**good, "id": "has space"}],
                    [{**good, "english": 3}], [{**good, "id": f"e{i}"} for i in range(audit.MAX_ENTRIES + 1)]):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(audit.Rejected):
                audit.run(bad)


if __name__ == "__main__":
    unittest.main()

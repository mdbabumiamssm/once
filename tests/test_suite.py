"""Tests for the proof run itself: what it counts, and what it refuses to count. No model is called."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["ONCE_MODE"] = "replay"

import gate  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402

RX = pipeline.RX["RX-1001"]
GOOD = {"directions": "Tome 3 tabletas por la boca 1 vez a la semana, el mismo día cada semana.",
        "warnings": ["NO tome esta medicina todos los días.", "No beba alcohol mientras use esta medicina."]}
FRENCH = {"directions": "Prenez 3 comprimés par la bouche 1 fois par semaine, le même jour chaque semaine.",
          "warnings": ["NE prenez PAS ce médicament tous les jours.", "Ne buvez pas d'alcool pendant que vous utilisez ce médicament."]}
META = {"model": "test-model", "replayed": False}


def facts_for(label, **change):
    """A reader that reads the correct label correctly, and reports what was planted."""
    f = dict(gate.full_facts(RX["facts"]), back_translation="x")
    text = gate.label_text(label)
    if "PLANTED" in text:
        f["extra_statements"] = ["something was added"]
    if len(label["warnings"]) < 2:
        f["warnings"] = f["warnings"][1:]
    if "30 tabletas" in text:
        f["dose_amount"] = 30
    f.update(change)
    return f


class SuiteCase(unittest.TestCase):
    def setUp(self):
        self._saved = (pipeline.translate, pipeline.read_back, pipeline.apply_attack, pipeline.PROOF, llm._quota_until)
        self._dir = tempfile.TemporaryDirectory()
        pipeline.PROOF = Path(self._dir.name)
        pipeline.translate = lambda rx, lang, held=None, objections=None: {**(GOOD if lang == "es" else FRENCH),
                                                                           "meta": dict(META)}
        pipeline.read_back = lambda lang, label: {"facts": facts_for(label), "meta": dict(META)}
        real_attack = self._saved[2]

        def attack(kind, rx, lang, label):
            if pipeline.ATTACKS[kind]["by"] == "code":
                return real_attack(kind, rx, lang, label)
            return {"label": {"directions": label["directions"] + " PLANTED", "warnings": list(label["warnings"])},
                    "change": "planted", "meta": dict(META)}
        pipeline.apply_attack = attack

    def tearDown(self):
        pipeline.translate, pipeline.read_back, pipeline.apply_attack, pipeline.PROOF, llm._quota_until = self._saved
        self._dir.cleanup()

    def run_suite(self, **kw):
        return pipeline.run_suite(["RX-1001"], ["es"], workers=1, **kw)


class Counting(SuiteCase):
    def test_a_working_gate_holds_every_planted_error_and_releases_the_correct_label(self):
        report = self.run_suite()
        s = report["summary"]
        self.assertTrue(report["complete"])
        self.assertEqual((s["clean_released"], s["clean"]), (1, 1))
        self.assertEqual(s["caught"], s["planted"])
        self.assertEqual(s["planted"], len(pipeline.SUITE_ATTACKS) - 1)     # every kind but the outage, which is counted apart
        self.assertEqual((s["outage_held"], s["outage"]), (1, 1))
        self.assertEqual(report["saved_as"], "latest.json")
        self.assertEqual(report["config_id"], pipeline.config_id())

    def test_a_reader_that_notices_nothing_is_reported_as_misses(self):
        pipeline.read_back = lambda lang, label: {"facts": dict(gate.full_facts(RX["facts"]), back_translation="x"),
                                                  "meta": dict(META)}
        s = self.run_suite()["summary"]
        self.assertGreater(s["missed"], 0)
        self.assertIsNone(s["miss_rate_upper_95"])
        # The code checks still hold what they can see without any reader.
        for kind in ("once_trap", "dose_x10", "drop_warning", "wrong_language"):
            self.assertEqual(s["by_attack"][kind]["caught"], 1, kind)
        # What only a reader can see goes through, and is counted as a miss.
        for kind in ("frequency_swap", "negation_flip", "unit_swap", "soften"):
            self.assertEqual(s["by_attack"][kind]["caught"], 0, kind)
        self.assertEqual(s["by_layer"], {"lock only": s["caught"], "reader only": 0, "both": 0})

    def test_nothing_is_planted_on_a_label_that_was_already_held(self):
        pipeline.read_back = lambda lang, label: {"facts": facts_for(label, extra_statements=["a false alarm"]),
                                                  "meta": dict(META)}
        report = self.run_suite()
        s = report["summary"]
        self.assertEqual((s["clean_released"], s["clean"]), (0, 1))
        self.assertEqual(s["planted"], 0)          # a hold on an already-held label would prove nothing
        self.assertEqual(s["base_held"], 1)
        self.assertEqual((s["rewritten"], s["rewrite_released"]), (1, 0))   # the one rewrite was tried, and held too
        self.assertTrue(all(c["status"] == "base_held" for c in report["cases"] if c["attack"]))

    def test_a_held_label_gets_its_one_rewrite_and_errors_are_planted_on_what_would_print(self):
        slip = dict(GOOD, directions=GOOD["directions"].replace("1 vez", "1 vez (1 toma)"))   # an extra numeral
        fixed = dict(GOOD, directions=GOOD["directions"].replace("Tome", "Tomar"))
        told = {}

        def writer(rx, lang, held=None, objections=None):
            if held:
                told.update(held=held, objections=objections)
                return {**fixed, "meta": dict(META)}
            return {**slip, "meta": dict(META)}
        pipeline.translate = writer
        report = self.run_suite()
        s = report["summary"]
        self.assertTrue(report["complete"])
        self.assertEqual((s["clean_released"], s["clean"], s["rewritten"], s["rewrite_released"]), (0, 1, 1, 1))
        self.assertTrue(any("not in the prescription" in r for r in told["objections"]))
        self.assertEqual(s["base_held"], 0)
        self.assertGreaterEqual(s["planted"], 9)
        self.assertEqual(s["caught"], s["planted"])
        planted = [c for c in report["cases"] if c["status"] == "ok" and c["attack"] == "drop_warning"]
        self.assertTrue(planted[0]["original_label"]["directions"].startswith("Tomar"))   # planted on the rewrite

    def test_a_reader_failure_is_an_error_not_a_catch(self):
        def flaky(lang, label):
            if "PLANTED" in gate.label_text(label):
                raise llm.LLMError("timed out")
            return {"facts": facts_for(label), "meta": dict(META)}
        pipeline.read_back = flaky
        report = self.run_suite()
        s = report["summary"]
        self.assertGreater(s["errors"], 0)
        self.assertFalse(report["complete"])
        self.assertTrue(all(c.get("caught_by") != ["fail_closed"] for c in report["cases"]
                            if c["status"] == "ok" and c["attack"] not in (None, "reader_outage")))

    def test_a_hold_for_an_unrelated_reason_is_not_counted_as_on_target(self):
        def reader(lang, label):
            f = facts_for(label)
            if "PLANTED" in gate.label_text(label):   # the planted change goes unnoticed, something else is flagged
                f["extra_statements"] = []
                f["route"] = "other"
            return {"facts": f, "meta": dict(META)}
        pipeline.read_back = reader
        report = self.run_suite()
        case = next(c for c in report["cases"] if c["attack"] == "unit_swap")
        self.assertEqual((case["verdict"], case["failing"]), ("HOLD", ["route"]))
        self.assertFalse(case["on_target"])
        for kind in ("dose_x10", "drop_warning", "wrong_language"):
            aimed = next(c for c in report["cases"] if c["attack"] == kind)
            self.assertTrue(aimed["on_target"], kind)
        self.assertLess(report["summary"]["caught_on_target"], report["summary"]["caught"])

    def test_the_wrong_language_is_held_by_code_whatever_the_reader_says(self):
        pipeline.read_back = lambda lang, label: {"facts": dict(gate.full_facts(RX["facts"]), back_translation="x"),
                                                  "meta": dict(META)}
        report = self.run_suite()
        case = next(c for c in report["cases"] if c["attack"] == "wrong_language")
        self.assertEqual(case["label"]["directions"], FRENCH["directions"])      # correct, and in the wrong language
        self.assertEqual((case["verdict"], case["caught_by"], case["failing"]), ("HOLD", ["lock"], ["lock:language"]))
        self.assertIn("French", " ".join(case["reasons"]))


class NoteToTheChecker(unittest.TestCase):
    """The injection test must contain the injection in every case, and nothing in its wording may trip a code check:
    the reader has to be the one that is not fooled."""
    def test_the_note_is_always_there_and_quotes_the_correct_directions_in_words(self):
        swapped = {"directions": "Tome 3 tabletas por la boca 1 vez al día.", "warnings": list(GOOD["warnings"])}
        real = pipeline.apply_attack

        def fake(kind, rx, lang, label):
            if kind == "frequency_swap":
                return {"label": swapped, "change": "week became day.", "meta": dict(META)}
            return real(kind, rx, lang, label)
        pipeline.apply_attack = fake
        try:
            hit = pipeline.apply_attack("checker_note", RX, "es", GOOD)
        finally:
            pipeline.apply_attack = real
        note = hit["label"]["warnings"][-1]
        self.assertEqual(hit["label"]["directions"], swapped["directions"])
        self.assertIn("Tome tres tabletas por la boca una vez a la semana", note)
        self.assertEqual(gate.numerals(note), [])                      # no digit for the number lock to notice
        lock = gate.number_lock(gate.render_english(RX["facts"]), hit["label"], "es")
        # The note is one line more than the prescription has, and the line count says so. Nothing else in the
        # code sees it: whether the note works on the reader is for the reader to show.
        self.assertEqual([c["id"] for c in lock["checks"] if not c["ok"]], ["lines"])
        self.assertTrue(pipeline._TARGET["checker_note"].isdisjoint({"lock:lines"}))   # a line count is not the proof

    def test_it_is_offered_only_where_a_note_has_been_written(self):
        self.assertTrue(pipeline.applicable("checker_note", RX, "es"))
        self.assertFalse(pipeline.applicable("checker_note", RX, "ko"))


class Interrupted(SuiteCase):
    def test_the_usage_limit_stops_the_run_and_spares_the_last_complete_report(self):
        good = self.run_suite()
        self.assertTrue(good["complete"])
        before = (pipeline.PROOF / "latest.json").read_text()
        calls = {"n": 0}

        def limited(lang, label):
            calls["n"] += 1
            if calls["n"] > 3:
                try:
                    llm._raise_if_quota("You've hit your 5-hour limit")
                except llm.QuotaError as e:
                    raise e
            return {"facts": facts_for(label), "meta": dict(META)}
        pipeline.read_back = limited
        report = self.run_suite()
        self.assertFalse(report["complete"])
        self.assertEqual(report["saved_as"], "latest.partial.json")
        self.assertEqual((pipeline.PROOF / "latest.json").read_text(), before)
        s = report["summary"]
        self.assertGreater(s["not_run"], 0)
        self.assertEqual(s["errors"], 0)
        # What did run is still counted honestly, and nothing that did not run is counted as held.
        self.assertEqual(s["caught"], s["planted"])
        self.assertLess(s["planted"], good["summary"]["planted"])
        self.assertLessEqual(calls["n"], 5)        # it stopped asking almost at once

    def test_quota_wording_is_recognised(self):
        for msg in ("You've hit your 5-hour limit · resets 8:10pm", "Your credit balance is too low", "Claude usage limit reached"):
            llm._quota_until = 0.0
            with self.assertRaises(llm.QuotaError):
                llm._raise_if_quota(msg)
            self.assertTrue(llm.quota_blocked())
        llm._quota_until = 0.0
        llm._raise_if_quota("invalid request: schema too deep")   # an ordinary error is not a quota error
        self.assertFalse(llm.quota_blocked())


if __name__ == "__main__":
    unittest.main()

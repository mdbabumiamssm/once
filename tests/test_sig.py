"""Typed directions, read twice: the code reading, the comparison with a second reading, and the console path.
The second reading is a stand-in here: no network."""
import http.client
import itertools
import json
import os
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
_tmp = tempfile.mkdtemp(prefix="once-sig-")
os.environ.setdefault("ONCE_MODE", "replay")
os.environ.setdefault("ONCE_DB", str(Path(_tmp) / "test.db"))
os.environ.setdefault("ONCE_SIGNING_KEY", "test-signing-key")

import gate  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402
import service  # noqa: E402
import sig  # noqa: E402

ACCEPTED = {
    "Take 2 capsules by mouth twice daily with food for 7 days": "Take 2 capsules by mouth 2 times a day with food for 7 days.",
    "Give 5 mL by mouth every 6 hours as needed. Do not exceed 20 mL in 24 hours.":
        "Give 5 mL by mouth only when needed. Wait at least 6 hours between doses. Do not give more than 20 mL in 24 hours.",
    "Inject 10 units under the skin once daily at bedtime": "Inject 10 units under the skin 1 time a day at bedtime.",
    "Apply a thin layer to the affected skin twice daily for 14 days":
        "Apply a thin layer on the affected skin 2 times a day for 14 days.",
    "Take 3 tablets by mouth once a week on the same day each week":
        "Take 3 tablets by mouth 1 time a week on the same day each week.",
    "Take 1 tablet by mouth every morning": "Take 1 tablet by mouth 1 time a day in the morning.",
    "Take one tablet by mouth twice a day": "Take 1 tablet by mouth 2 times a day.",
    "Take 1/2 tablet by mouth daily": "Take 0.5 tablets by mouth 1 time a day.",
    "Take 1 tablet PO BID for 1 week": "Take 1 tablet by mouth 2 times a day for 7 days.",
    "TAKE 1 TAB PO QID PRN": "Take 1 tablet by mouth only when needed, up to 4 times a day.",
    "Take 1 tablet by mouth as needed, up to 3 times a day": "Take 1 tablet by mouth only when needed, up to 3 times a day.",
    "Take 1 tablet by mouth every other day": "Take 1 tablet by mouth every 2 days.",
    "Give 1 capsule by mouth only when needed, up to 6 times a month.": "Give 1 capsule by mouth only when needed, up to 6 times a month.",
    "Take 1 tablet by mouth only when needed. Wait at least 4 weeks between doses.":
        "Take 1 tablet by mouth only when needed. Wait at least 4 weeks between doses.",
    "Take 1 tablet by mouth once a week with food in the morning": "Take 1 tablet by mouth 1 time a week with food in the morning.",
    "Take 1 tablet by mouth twice daily in the morning and at bedtime.":
        "Take 1 tablet by mouth 2 times a day in the morning and at bedtime.",
}
REFUSED = {
    "Take 1 to 2 tablets by mouth every 4 to 6 hours as needed": "range",
    "Take 1 tablet by mouth qd": "QD is misread as QID",
    "Take 1 tablet by mouth qod": "every other day",
    "Inject 10 units sc once daily": "SC is misread as SL",
    "Take 1 tablet per os daily": "left eye",
    "Give 5 cc by mouth daily": "write 'mL'",
    "Inject 10u under the skin daily": "write 'units'",
    "Take 1 tablet PO BID x 7 days": "number of doses",
    "Take 1.0 tablet by mouth daily": "trailing zero",
    "Take .5 tablet by mouth daily": "leading zero",
    "Take 1 1/2 tablets by mouth daily": "mixed fraction",
    "Take 1 teaspoon by mouth twice daily": "spoon",
    "Take 5 mg by mouth daily": "strength",
    "Take 2 pills by mouth daily": "'pill'",
    "Apply to the affected area twice daily": "'affected area'",
    "Instill 1 drop in each eye twice daily": "dose form",
    "Use 1 tablet by mouth daily": "start with Take",
    "Take 1 tablet by mouth at night": "'at night'",
    "Take 1 tablet by mouth daily before meals": "'with food'",
    "Take 1 tablet by mouth daily until gone": "'until'",
    "Take 2 tablets daily for 3 days then 1 tablet daily for 3 days": "second step",
    "Take as directed": "'as directed'",
    "Take 1 tablet by mouth daily for 3 months": "month",
    "Take 1 tablet by mouth daily for pain": "a reason or a person",
    "Take 1 tablet by mouth once daily for Maria": "a reason or a person",
    "Take 1 tablet by mouth once daily. Call Maria": "these words",
    "Take 1 tablet by mouth": "say how often",
    "Take 1 tablet daily": "say how it is used",
    "Take by mouth daily": "give the dose",
    "Take 1 tablet by mouth up to 3 times a day": "needs 'as needed'",
    "Take 1 tablet by mouth twice daily every morning": "2 times a day needs 2 times of day",
    "Inject 2 tablets under the skin daily": "does not fit",
    "Take 1 tablet by mouth daily with food on an empty stomach": "both with_food and on_an_empty_stomach",
    "Tome 1 tableta por la boca": "start with Take",
    "": "type the directions",
    "Take 1 tablet by mouth daily — señora": "plain English",
}
# What a faithful second reading of "Take 2 capsules by mouth twice daily with food for 7 days" says.
AGREEING = {"verb": "Take", "dose_amount": 2, "dose_unit": "capsule", "route": "by_mouth", "times": 2, "per": "day",
            "every_n": 0, "interval_unit": "not_stated", "as_needed": False, "max_in_24h": 0, "duration_days": 7,
            "timing": ["with_food"], "cannot_express": []}
TEXT = "Take 2 capsules by mouth twice daily with food for 7 days"
META = {"model": "fake", "provider": "fake", "replayed": False, "ms": 5, "tokens_in": 10, "tokens_out": 10, "cost_usd": 0.0}


class SecondReading:
    """Stand-in for the Claude reading, with a counter, so a test can show no model was asked."""
    def __init__(self, answer=AGREEING):
        self.answer, self.calls, self.seen = answer, 0, []

    def __call__(self, text):
        self.calls += 1
        self.seen.append(text)
        if isinstance(self.answer, Exception):
            raise self.answer
        return dict(self.answer), dict(META)

    def __enter__(self):
        self._real, sig.model_reading = sig.model_reading, self
        return self

    def __exit__(self, *exc):
        sig.model_reading = self._real


class CodeReading(unittest.TestCase):
    def test_directions_in_ordinary_pharmacy_english_are_read_exactly(self):
        for text, english in ACCEPTED.items():
            with self.subTest(text=text):
                self.assertEqual(gate.render_english(sig.parse(text)["facts"])["directions"], english)

    def test_what_cannot_be_read_exactly_is_refused_with_the_reason(self):
        for text, why in REFUSED.items():
            with self.subTest(text=text):
                with self.assertRaises(sig.Refused) as ctx:
                    sig.parse(text)
                self.assertTrue(any(why in r for r in ctx.exception.reasons), (why, ctx.exception.reasons))

    def test_every_word_is_placed_or_the_directions_are_refused(self):
        for extra in ("now", "please", "carefully", "John", "x", "and also"):
            with self.subTest(extra=extra), self.assertRaises(sig.Refused):
                sig.parse(TEXT + " " + extra)

    def test_each_reading_is_shown_with_the_words_it_came_from(self):
        spans = dict(sig.parse(TEXT)["spans"])
        self.assertEqual(spans["twice daily"], "how often: 2 times a day")
        self.assertEqual(spans["2 capsules"], "dose: 2 capsule")
        self.assertEqual(spans["for 7 days"], "for how long: 7 days")

    def test_warnings_come_from_the_record_and_are_kept(self):
        facts = sig.parse(TEXT, ["avoid_alcohol"])["facts"]
        self.assertEqual(facts["warnings"], ["avoid_alcohol"])

    def test_the_label_numbers_are_the_typed_numbers(self):
        facts = sig.parse("Give 7.5 mL by mouth twice daily for 10 days")["facts"]
        self.assertEqual((facts["dose_amount"], facts["dose_unit"], facts["times"], facts["duration_days"]), (7.5, "mL", 2, 10))


class Measured(unittest.TestCase):
    """The code reading against text whose meaning is known beforehand. Seeded, so every run checks the same text."""

    def test_the_english_the_gate_itself_writes_reads_back_to_the_same_facts(self):
        rnd, checked = random.Random(7), 0
        for _ in range(6000):
            unit = rnd.choice(gate.DOSE_UNITS)
            f = {"verb": rnd.choice(service.VERBS), "route": rnd.choice(gate.ROUTES), "dose_unit": unit, "warnings": [],
                 "timing": rnd.sample(gate.TIMINGS, rnd.choice([0, 0, 1, 1, 2, 3])), "as_needed": rnd.random() < 0.25}
            if unit != "thin_layer":
                f["dose_amount"] = rnd.choice([0.25, 0.5, 1, 1.5, 2, 2.5, 3, 5, 7.5, 10, 18, 100])
            if rnd.random() < 0.7:
                f.update(times=rnd.choice([1, 2, 3, 4, 6]), per=rnd.choice(gate.PERS))
            else:
                f.update(every_n=rnd.choice([1, 2, 3, 4, 6, 8, 12, 48, 72]), interval_unit=rnd.choice(gate.INTERVAL_UNITS))
            if rnd.random() < 0.3:
                f["max_in_24h"] = rnd.choice([2, 4, 6, 8, 20, 40])
            if rnd.random() < 0.4:
                f["duration_days"] = rnd.choice([1, 3, 5, 7, 10, 14, 28, 90])
            try:
                facts = service.validate_facts(f)
            except service.Unsupported:
                continue
            english = gate.render_english(facts)["directions"]
            self.assertEqual(sig.canonical(sig.parse(english)["facts"]), sig.canonical(facts), english)
            checked += 1
        self.assertGreater(checked, 400)

    def test_ordinary_phrasings_are_read_as_exactly_what_they_mean(self):
        dose = [("1 tablet", "1 tablet"), ("2 tablets", "2 tablet"), ("one capsule", "1 capsule"), ("half a tablet", "0.5 tablet"),
                ("7.5 mL", "7.5 mL"), ("2 caps", "2 capsule"), ("1 tab", "1 tablet"), ("10 ml", "10 mL")]
        how = [("once daily", "1 time a day"), ("daily", "1 time a day"), ("every day", "1 time a day"), ("each day", "1 time a day"),
               ("twice daily", "2 times a day"), ("twice a day", "2 times a day"), ("BID", "2 times a day"), ("b.i.d.", "2 times a day"),
               ("three times a day", "3 times a day"), ("TID", "3 times a day"), ("four times a day", "4 times a day"),
               ("QID", "4 times a day"), ("every 6 hours", "every 6 hours"), ("q6h", "every 6 hours"), ("every 8 hrs", "every 8 hours"),
               ("q 12 h", "every 12 hours"), ("every other day", "every 2 days"), ("once a week", "1 time a week"),
               ("weekly", "1 time a week"), ("twice a week", "2 times a week"), ("every 2 weeks", "every 2 weeks"),
               ("every 3 days", "every 3 days"), ("once a month", "1 time a month"), ("monthly", "1 time a month")]
        long = [("", "not limited"), ("for 7 days", "7 days"), ("for 2 weeks", "14 days"), ("for a week", "7 days"), ("for one week", "7 days")]
        when = [("", "none"), ("with food", "with food"), ("with meals", "with food"), ("on an empty stomach", "on an empty stomach")]
        n = 0
        for (d, dose_is), route, (h, how_is), (lo, long_is), (w, when_is) in itertools.product(dose, ["by mouth", "orally", "PO"], how, long, when):
            text = " ".join(x for x in ("Take", d, route, h, w, lo) if x)
            want = {"verb": "Take", "dose": dose_is, "route": "by mouth", "schedule": how_is, "as_needed": "no",
                    "max_in_24h": "none", "duration_days": long_is, "timing": when_is}
            self.assertEqual(sig.canonical(sig.parse(text)["facts"]), want, text)
            n += 1
        self.assertEqual(n, 8 * 3 * 24 * 5 * 4)

    def test_the_reading_asks_the_api_for_nothing_the_proven_reader_does_not(self):
        def keywords(schema, found):
            if isinstance(schema, dict):
                for k, v in schema.items():
                    if k == "properties":
                        for inner in v.values():
                            keywords(inner, found)
                    else:
                        found.add(k)
                        keywords(v, found)
            elif isinstance(schema, list):
                for v in schema:
                    keywords(v, found)
            return found
        self.assertLessEqual(keywords(sig.READING_SCHEMA, set()), keywords(pipeline.READER_SCHEMA, set()))


class TwoReadings(unittest.TestCase):
    def test_two_readings_that_agree_lock_the_facts(self):
        with SecondReading() as second:
            out = sig.read_twice(TEXT, ["finish_all_medicine"])
        self.assertTrue(out["agreed"], out["reasons"])
        self.assertEqual(out["facts"], sig.parse(TEXT, ["finish_all_medicine"])["facts"])
        self.assertEqual(second.seen, [TEXT])                      # the second reading saw the text and nothing else
        self.assertTrue(all(r["ok"] for r in out["rows"]))

    def test_one_field_that_differs_stops_the_label(self):
        for field, value, row in (("times", 3, "How often"), ("dose_amount", 1, "Dose"), ("duration_days", 10, "For how long"),
                                  ("timing", [], "When / with what"), ("as_needed", True, "Only as needed"),
                                  ("route", "under_the_skin", "Route")):
            with self.subTest(field=field), SecondReading({**AGREEING, field: value}):
                out = sig.read_twice(TEXT)
                self.assertFalse(out["agreed"])
                self.assertNotIn("facts", out)
                self.assertTrue(any(r.startswith(row) or row in r for r in out["reasons"]), out["reasons"])

    def test_a_phrase_the_second_reading_cannot_place_stops_the_label(self):
        with SecondReading({**AGREEING, "cannot_express": ["with food"]}):
            out = sig.read_twice(TEXT)
        self.assertFalse(out["agreed"])
        self.assertIn("could not place", out["reasons"][0])

    def test_no_answer_from_the_second_reading_stops_the_label(self):
        with SecondReading(llm.LLMError("no recording for this step (replay mode)")):
            out = sig.read_twice(TEXT)
        self.assertFalse(out["agreed"])
        self.assertIn("no answer", out["reasons"][0])

    def test_text_code_cannot_place_never_reaches_a_model(self):
        for text in ("Take 1 tablet by mouth once daily for Maria", "Take 1 tablet by mouth daily. Rosa Delgado, 12 Main St",
                     "Take 1 tablet by mouth qd"):
            with self.subTest(text=text), SecondReading() as second:
                out = sig.read_twice(text)
                self.assertFalse(out["agreed"])
                self.assertEqual(second.calls, 0)
                self.assertFalse(out["model_called"])

    def test_the_same_schedule_written_two_ways_compares_equal(self):
        a = sig.parse("Take 1 tablet by mouth every day")["facts"]
        b = {**a, "times": 0, "per": "not_stated", "every_n": 1, "interval_unit": "days"}
        self.assertTrue(all(r["ok"] for r in sig.compare(a, b)))

    def test_a_second_reading_with_two_schedules_cannot_pass_as_either(self):
        code = "Take 1 tablet by mouth every 12 hours"
        with SecondReading({**AGREEING, "dose_amount": 1, "dose_unit": "tablet", "duration_days": 0, "timing": [],
                            "times": 2, "per": "day", "every_n": 12, "interval_unit": "hours"}):
            self.assertFalse(sig.read_twice(code)["agreed"])

    def test_warnings_must_come_from_the_list(self):
        with self.assertRaises(sig.Refused):
            sig.read_twice(TEXT, ["take_with_whisky"])

    def test_the_reading_configuration_has_a_fingerprint(self):
        self.assertRegex(sig.reading_config(), r"^[0-9a-f]{12}$")


class ConsolePath(unittest.TestCase):
    """The real server: typed directions become a prescription the ordinary gate checks."""
    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self._audit, pipeline.AUDIT = pipeline.AUDIT, Path(tempfile.mkdtemp(prefix="once-sig-audit-")) / "audit.jsonl"
        self._roles = (pipeline.translate, pipeline.read_back)

    def tearDown(self):
        pipeline.AUDIT = self._audit
        pipeline.translate, pipeline.read_back = self._roles

    def stream(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            data = json.dumps(body).encode()
            conn.request("POST", path, data, {"Content-Type": "application/json", "Host": f"127.0.0.1:{self.port}"})
            r = conn.getresponse()
            text = r.read().decode()
            if r.status != 200:
                return r.status, json.loads(text)
            return 200, [json.loads(line) for line in text.splitlines() if line.strip()]
        finally:
            conn.close()

    def test_typed_directions_that_both_readings_agree_on_are_written_and_gated(self):
        label = {"directions": "Tome 2 cápsulas por la boca 2 veces al día con comida durante 7 días.", "warnings": []}
        read = {"back_translation": "Take 2 capsules by mouth 2 times a day with food for 7 days.", "dose_amount": 2,
                "dose_unit": "capsule", "route": "by_mouth", "times": 2, "per": "day", "every_n": 0, "interval_unit": "not_stated",
                "as_needed": False, "max_in_24h": 0, "duration_days": 7, "timing": ["with_food"], "warnings": [], "extra_statements": []}
        pipeline.translate = lambda rx, lang, held=None, objections=None: {**label, "meta": dict(META)}
        pipeline.read_back = lambda lang, lab: {"facts": dict(read), "meta": dict(META)}
        with SecondReading():
            status, events = self.stream("/api/read", {"text": TEXT, "lang": "es", "drug": "Amoxicillin 500 mg capsules"})
        self.assertEqual(status, 200)
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds[:3], ["code", "model", "compare"])
        done = events[-1]["data"]
        self.assertTrue(done["agreed"], done)
        rx = done["rx"]
        self.assertTrue(rx["id"].startswith("typed-"))
        self.assertEqual(rx["source"]["directions"], "Take 2 capsules by mouth 2 times a day with food for 7 days.")
        self.assertEqual(rx["drug"], "Amoxicillin 500 mg capsules")
        self.assertIn("dose_x10", rx["attacks"]["es"])
        status, events = self.stream("/api/check", {"rx_id": rx["id"], "lang": "es"})
        verdict = [e["data"] for e in events if e["event"] == "verdict"][-1]
        self.assertEqual(verdict["verdict"], "RELEASE", verdict.get("reasons"))
        log = pipeline.read_audit()
        typed = [e for e in log["entries"] if e["kind"] == "typed"]
        self.assertEqual(len(typed), 1)
        self.assertTrue(typed[0]["agreed"])
        self.assertNotIn(TEXT, json.dumps(log))                     # the log keeps a hash of the text, never the text
        self.assertTrue(log["intact"])

    def test_refused_directions_leave_nothing_to_write_from(self):
        with SecondReading() as second:
            status, events = self.stream("/api/read", {"text": "Take 1 tablet by mouth daily for Maria", "lang": "es"})
        done = events[-1]["data"]
        self.assertFalse(done["agreed"])
        self.assertIsNone(done["rx"])
        self.assertFalse(done["model_called"])
        self.assertEqual(second.calls, 0)
        self.assertEqual(self.stream("/api/check", {"rx_id": "typed-000000000000", "lang": "es"})[0], 400)

    def test_the_medicine_name_and_language_are_checked_before_anything_is_read(self):
        with SecondReading() as second:
            for body in ({"text": TEXT, "lang": "xx"}, {"text": TEXT, "lang": "es", "drug": "<script>"},
                         {"text": TEXT, "lang": "es", "drug": "x" * 61}):
                with self.subTest(body=body):
                    done = self.stream("/api/read", body)[1][-1]["data"]
                    self.assertFalse(done["agreed"])
        self.assertEqual(second.calls, 0)


if __name__ == "__main__":
    unittest.main()

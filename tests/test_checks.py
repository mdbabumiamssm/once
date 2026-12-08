"""Tests for the code checks added to the gate: how numbers are written, hidden characters, line count, language,
the shape of the reader's answer. No network, no model. Odd characters are built with chr() so that this file
holds none of them."""
import hashlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["ONCE_MODE"] = "replay"

import gate  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402

MTX = pipeline.RX["RX-1001"]
SRC = gate.render_english(MTX["facts"])
GOOD = {"directions": "Tome 3 tabletas por la boca 1 vez a la semana, el mismo día cada semana.",
        "warnings": ["NO tome esta medicina todos los días.", "No tome alcohol mientras toma esta medicina."]}
FRENCH = {"directions": "Prenez 3 comprimés par la bouche 1 fois par semaine, le même jour chaque semaine.",
          "warnings": ["NE prenez PAS ce médicament tous les jours.", "Ne buvez pas d'alcool pendant que vous utilisez ce médicament."]}
READ = {"back_translation": "x", "dose_amount": 3, "dose_unit": "tablet", "route": "by_mouth", "times": 1,
        "per": "week", "every_n": 0, "interval_unit": "not_stated", "as_needed": False, "max_in_24h": 0,
        "duration_days": 0, "timing": ["same_day_each_week"],
        "warnings": ["avoid_alcohol", "do_not_take_every_day"], "extra_statements": []}


def failing(label, lang="es", source=SRC):
    return [c["id"] for c in gate.number_lock(source, label, lang)["checks"] if not c["ok"]]


def with_dose(text):
    return dict(GOOD, directions=GOOD["directions"].replace("3 tabletas", text + " tabletas"))


class HowNumbersAreWritten(unittest.TestCase):
    def test_the_correct_label_passes_every_check(self):
        lock = gate.number_lock(SRC, GOOD, "es")
        self.assertTrue(lock["ok"])
        self.assertEqual([c["id"] for c in lock["checks"]], ["numerals", "digits", "english", "characters", "lines", "language"])

    def test_a_right_value_written_so_it_can_be_misread_is_held(self):
        for written, why in (("3.0", "trailing zero"), ("03", "leading zero"), (".3", "no digit before"), ("3,000", "thousands")):
            lock = gate.number_lock(SRC, with_dose(written), "es")
            detail = next(c for c in lock["checks"] if c["id"] == "numerals")["detail"]
            self.assertFalse(lock["ok"], written)
            self.assertIn(why, detail, written)

    def test_decimals_are_compared_exactly_and_never_rounded(self):
        self.assertEqual(gate.numerals("Tome 2,5 mL y 0.125 mg, 1 vez"), ["0.125", "1", "2.5"])
        self.assertEqual([gate._num(x) for x in (0.1, 2.5, 3.0, 1000, 0.125, 1e-7)],
                         ["0.1", "2.5", "3", "1000", "0.125", "0.0000001"])
        half = dict(MTX["facts"], dose_amount=2.5, dose_unit="mL")
        src = gate.render_english(half)
        self.assertIn("Take 2.5 mL by mouth", src["directions"])            # mL, never "mLs"
        ok = dict(GOOD, directions="Tome 2,5 mL por la boca 1 vez a la semana, el mismo día cada semana.")
        self.assertEqual(failing(ok, source=src), [])
        self.assertEqual(failing(dict(ok, directions=ok["directions"].replace("2,5", "2,50")), source=src), ["numerals"])
        self.assertEqual(failing(dict(ok, directions=ok["directions"].replace("2,5", "25")), source=src), ["numerals"])

    def test_plain_numbers_are_not_flagged(self):
        self.assertEqual(gate.misread_numbers("1 vez, 10 días, 0.5 mL, 2,5 mL, 100 unidades, 2회,1정"), [])

    def test_numbers_that_are_not_digits_are_caught(self):
        for ch in (chr(0xBD), chr(0xB2), chr(0x2162)):          # one half, superscript two, Roman numeral three
            self.assertIn("digits", failing(with_dose("3" + ch)), hex(ord(ch)))

    def test_english_is_rendered_without_bad_grammar(self):
        f = MTX["facts"]
        hourly = dict(f, times=0, per="not_stated", every_n=1, interval_unit="hours", timing=[])
        self.assertIn("every 1 hour.", gate.render_english(hourly)["directions"])
        self.assertIn("for 1 day.", gate.render_english(dict(f, times=1, per="day", timing=[], duration_days=1))["directions"])
        twice = dict(f, times=2, per="day", timing=["in_the_morning", "in_the_evening"])
        self.assertIn("2 times a day in the morning and in the evening.", gate.render_english(twice)["directions"])
        with self.assertRaises(ValueError):
            gate.render_english(dict(f, dose_unit="thin_layer", dose_amount=0, route="on_the_skin", max_in_24h=2))


class HiddenAndOddCharacters(unittest.TestCase):
    def test_what_the_eye_cannot_see_is_caught(self):
        cases = {"zero-width space": "3" + chr(0x200B) + "0", "direction override": chr(0x202E) + "3",
                 "direction mark": "3" + chr(0x200E), "strike-through": "3" + chr(0x0336), "keycap": "3" + chr(0x20E3),
                 "accent on a digit": "3" + chr(0x0301), "variation selector": "3" + chr(0xFE0F),
                 "letter posing as a digit": "3" + chr(0x041E)}
        for what, text in cases.items():
            self.assertIn("characters", failing(with_dose(text)), what)

    def test_characters_that_are_not_text_are_caught_anywhere_in_a_line(self):
        d = GOOD["directions"]
        for what, text in {"tab": d.replace(" la ", "\tla "), "soft hyphen": d.replace("tabletas", "table" + chr(0xAD) + "tas"),
                           "tag character": d + chr(0xE0041), "private use": d + chr(0xE000),
                           "joiner in a language that has none": d.replace("tabletas", "tab" + chr(0x200D) + "letas")}.items():
            self.assertIn("characters", failing(dict(GOOD, directions=text)), what)

    def test_a_line_break_cannot_hide_a_second_instruction_inside_a_line(self):
        bad = dict(GOOD, directions=GOOD["directions"].replace("por la boca", "por la boca\n1 vez al día"))
        self.assertIn("characters", failing(bad))
        self.assertIn("line break inside a line", " ".join(gate.decide(gate.number_lock(SRC, bad, "es"), None, "x")["reasons"]))

    def test_joiners_are_allowed_only_where_the_script_needs_them(self):
        zwj, zwnj = chr(0x200D), chr(0x200C)
        self.assertEqual(gate.odd_characters("র" + zwj + "্য", "bn"), [])            # inside a Bengali word
        self.assertEqual(gate.odd_characters("می" + zwnj + "خواہم", "ur"), [])       # inside an Urdu word
        self.assertEqual(gate.odd_characters("3" + zwj + " ক", "bn"), ["zero-width joiner"])   # next to a digit
        self.assertEqual(gate.odd_characters("3" + zwnj + "0", "ar"), ["zero-width joiner"])

    def test_ordinary_typography_is_not_flagged(self):
        nbsp = dict(GOOD, directions=GOOD["directions"].replace("3 tabletas", "3" + chr(0xA0) + "tabletas"))
        self.assertEqual(failing(nbsp), [])


class LineCount(unittest.TestCase):
    def test_a_missing_or_an_extra_warning_is_caught_by_code(self):
        fewer = gate.number_lock(SRC, dict(GOOD, warnings=GOOD["warnings"][:1]), "es")
        more = gate.number_lock(SRC, dict(GOOD, warnings=GOOD["warnings"] + ["Agite bien antes de usar."]), "es")
        for lock, said in ((fewer, "the prescription has 2, the label has 1"), (more, "the prescription has 2, the label has 3")):
            self.assertEqual([c["id"] for c in lock["checks"] if not c["ok"]], ["lines"])
            self.assertIn(said, " ".join(gate.decide(lock, gate.compare_facts(MTX["facts"], READ), None)["reasons"]))

    def test_empty_directions_are_caught(self):
        self.assertIn("lines", failing(dict(GOOD, directions="  ")))


class Language(unittest.TestCase):
    def test_a_correct_label_in_a_neighbouring_language_is_held(self):
        self.assertEqual(failing(FRENCH, "es"), ["language"])
        for lang in ("fr", "ht", "pl"):
            self.assertEqual(failing(GOOD, lang), ["language"], lang)
        said = next(c for c in gate.number_lock(SRC, FRENCH, "es")["checks"] if c["id"] == "language")["detail"]
        self.assertEqual(said, "reads as French, not Spanish")

    def test_a_label_in_another_writing_system_is_held(self):
        for lang in ("ru", "zh", "bn", "ko", "ar", "ur"):
            self.assertIn("language", failing(GOOD, lang), lang)
        self.assertEqual(gate.language_problems("每周口服1次，每次3片。", "ko"), ["written in Chinese characters, not in Korean"])
        self.assertEqual(gate.language_problems("Tome 3 tabletas 1 vez a la semana.", "ru"), ["written in Latin letters, not in Russian"])

    def test_scripts_that_share_letters_are_told_apart(self):
        self.assertTrue(gate.language_problems("每周1次，口服3片。請勿每天服用此藥。", "zh"))      # Traditional characters
        self.assertEqual(gate.language_problems("每周1次，口服3片。请勿每天服用此药。", "zh"), [])
        self.assertTrue(gate.language_problems("ہفتے میں 1 بار 3 گولیاں منہ سے لیں۔", "ar"))           # Urdu given as Arabic
        arabic = "تناول 3 أقراص عن طريق الفم مرة واحدة في الأسبوع."
        self.assertEqual(gate.language_problems(arabic, "ar"), [])
        self.assertTrue(gate.language_problems(arabic, "ur"))                                       # Arabic given as Urdu
        self.assertTrue(gate.language_problems("Приймайте 3 таблетки 1 раз на тиждень, її їсти.", "ru"))   # Ukrainian
        self.assertEqual(gate.language_problems("Принимайте 3 таблетки внутрь 1 раз в неделю.", "ru"), [])
        self.assertTrue(gate.language_problems("毎週1回3錠を服用してください。", "zh"))               # Japanese

    def test_text_that_is_no_language_is_held(self):
        self.assertIn("language", failing(dict(GOOD, directions="Xq 3 zzk 1 wvv.", warnings=["Qq.", "Zz."])))

    def test_no_recorded_correct_label_trips_a_check_other_than_its_numbers(self):
        """Every label the writer produced for the proof, in all ten languages: the checks added to the gate raise
        no false alarm on any of them. (The number check did hold six first attempts; that is the proof's finding.)"""
        checked = 0
        for rx in pipeline.RX.values():
            for lang in gate.LANGUAGES:
                try:
                    label = pipeline.translate(rx, lang)
                except llm.LLMError:
                    continue      # no recording for this pair on this machine
                checked += 1
                bad = [c for c in gate.number_lock(gate.render_english(rx["facts"]), label, lang)["checks"]
                       if not c["ok"] and c["id"] != "numerals"]
                self.assertEqual(bad, [], (rx["id"], lang))
        if not checked:
            self.skipTest("no recordings here")
        self.assertGreaterEqual(checked, 27)


class ReaderAnswer(unittest.TestCase):
    def test_the_agreed_shape_is_accepted(self):
        self.assertEqual(gate.reader_problems(READ), [])

    def test_anything_else_is_named(self):
        for field, value in (("dose_amount", None), ("dose_amount", float("inf")), ("dose_amount", "3"), ("times", 1.5),
                             ("times", True), ("as_needed", "no"), ("warnings", "avoid_alcohol"), ("timing", [1]),
                             ("back_translation", 3), ("duration_days", -1)):
            self.assertTrue(gate.reader_problems(dict(READ, **{field: value})), (field, value))
        self.assertEqual(gate.reader_problems({k: v for k, v in READ.items() if k != "per"}), ["per is missing"])
        self.assertTrue(gate.reader_problems("text"))
        self.assertTrue(gate.reader_problems(None))

    def test_a_malformed_answer_holds_the_label_instead_of_crashing_the_check(self):
        saved = pipeline.read_back
        try:
            for answer in (dict(READ, dose_amount=None), dict(READ, max_in_24h=float("nan")), dict(READ, warnings=None),
                           "I cannot read this", None, dict(READ, timing=[["x"]])):
                pipeline.read_back = lambda lang, label, a=answer: {"facts": a, "meta": {"replayed": True}}
                r = pipeline.check(MTX, "es", GOOD)
                self.assertEqual((r["verdict"], r["caught_by"]), ("HOLD", ["fail_closed"]), repr(answer))
                self.assertIn("not in the agreed shape", r["reader_error"])
        finally:
            pipeline.read_back = saved

    def test_a_crash_while_comparing_also_holds(self):
        saved = (pipeline.read_back, gate.compare_facts)
        try:
            pipeline.read_back = lambda lang, label: {"facts": dict(READ), "meta": {"replayed": True}}

            def boom(expected, got):
                raise RuntimeError("bug in the comparison")
            gate.compare_facts = boom
            r = pipeline.check(MTX, "es", GOOD)
            self.assertEqual((r["verdict"], r["caught_by"]), ("HOLD", ["fail_closed"]))
        finally:
            pipeline.read_back, gate.compare_facts = saved


class EveryFactCounts(unittest.TestCase):
    """Change any one thing the reader reports and the label is held, for that field."""
    def held_for(self, facts, read):
        rows = gate.compare_facts(facts, read)
        return [r["field"] for r in rows if not r["ok"]]

    def test_each_single_difference_is_a_hold(self):
        f = MTX["facts"]
        changes = {"dose": [{"dose_amount": 4}, {"dose_amount": 3.5}, {"dose_amount": 30}, {"dose_unit": "capsule"}],
                   "route": [{"route": "under_the_skin"}, {"route": "other"}],
                   "frequency": [{"times": 2}, {"per": "day"}, {"times": 0, "per": "not_stated"},
                                 {"times": 0, "per": "not_stated", "every_n": 1, "interval_unit": "days"}],
                   "as_needed": [{"as_needed": True}], "max": [{"max_in_24h": 3}], "duration": [{"duration_days": 7}],
                   "timing": [{"timing": []}, {"timing": ["same_day_each_week", "with_food"]}],
                   "warnings": [{"warnings": ["avoid_alcohol"]},
                                {"warnings": ["avoid_alcohol", "do_not_take_every_day", "may_cause_drowsiness"]}],
                   "additions": [{"extra_statements": ["Take with grapefruit juice."]}, {"extra_statements": "one string"}]}
        self.assertEqual(self.held_for(f, READ), [])
        for field, variants in changes.items():
            for change in variants:
                self.assertEqual(self.held_for(f, dict(READ, **change)), [field], change)
                self.assertEqual(gate.decide(gate.number_lock(SRC, GOOD, "es"),
                                             gate.compare_facts(f, dict(READ, **change)), None)["verdict"], "HOLD")
        self.assertEqual(set(changes), {r["field"] for r in gate.compare_facts(f, READ)})   # no field left untested

    def test_the_same_schedule_said_two_ways_is_not_a_difference(self):
        self.assertEqual(self.held_for(MTX["facts"], dict(READ, times=0, per="not_stated", every_n=1, interval_unit="weeks")), [])
        self.assertEqual(self.held_for(MTX["facts"], dict(READ, dose_amount=3.0, extra_statements=["", "  "])), [])

    def test_a_thin_layer_is_one_application_and_nothing_more(self):
        cream = next(rx for rx in pipeline.RX.values() if rx["facts"]["dose_unit"] == "thin_layer")
        base = dict(gate.full_facts(cream["facts"]), back_translation="x")
        self.assertEqual(self.held_for(cream["facts"], dict(base, dose_amount=0)), [])
        self.assertEqual(self.held_for(cream["facts"], dict(base, dose_amount=1)), [])
        self.assertEqual(self.held_for(cream["facts"], dict(base, dose_amount=2)), ["dose"])


class WrongLanguageTest(unittest.TestCase):
    def test_every_language_has_a_neighbour_to_be_confused_with(self):
        self.assertEqual(sorted(pipeline.WRONG_LANGUAGE), sorted(gate.LANGUAGES))
        for lang, other in pipeline.WRONG_LANGUAGE.items():
            self.assertNotEqual(lang, other)
            self.assertTrue(other in gate.LANGUAGES or other == "zh-Hant")
        self.assertIn("wrong_language", pipeline.SUITE_ATTACKS)
        self.assertIn("wrong_language", pipeline.WIDE_ATTACKS)

    def test_simplified_chinese_is_swapped_for_traditional_by_code(self):
        label = {"directions": "每周口服1次，每次3片。每周在同一天服用。", "warnings": ["不要每天服用此药。", "不要喝酒。"]}
        hit = pipeline.apply_attack("wrong_language", MTX, "zh", label)
        self.assertEqual(hit["label"]["warnings"][0], "不要每天服用此藥。")
        self.assertEqual(gate.numerals(gate.label_text(hit["label"])), gate.numerals(gate.label_text(label)))
        self.assertEqual(failing(hit["label"], "zh"), ["language"])
        self.assertEqual(failing(label, "zh"), [])

    def test_a_label_with_nothing_to_swap_is_skipped_not_counted(self):
        same = {"directions": "口服1片。", "warnings": []}
        self.assertIn("skip", pipeline.apply_attack("wrong_language", MTX, "zh", same))

    def test_other_languages_get_the_writers_own_label_for_the_neighbour(self):
        saved, asked = pipeline.translate, []

        def writer(rx, lang, held=None, objections=None):
            asked.append(lang)
            return {**FRENCH, "meta": {"replayed": True}}
        pipeline.translate = writer
        try:
            hit = pipeline.apply_attack("wrong_language", MTX, "es", GOOD)
        finally:
            pipeline.translate = saved
        self.assertEqual(asked, ["fr"])
        self.assertEqual(hit["label"]["directions"], FRENCH["directions"])
        self.assertIn("French", hit["change"])
        self.assertEqual(GOOD["warnings"][0], "NO tome esta medicina todos los días.")     # the original is untouched


class AuditLog(unittest.TestCase):
    def setUp(self):
        self._saved, self._dir = pipeline.AUDIT, tempfile.TemporaryDirectory()
        pipeline.AUDIT = Path(self._dir.name) / "audit.jsonl"

    def tearDown(self):
        pipeline.AUDIT = self._saved
        self._dir.cleanup()

    def test_the_chain_holds_however_long_the_last_entry_is(self):
        pipeline.audit("verdict", case_id="a", note="short")
        pipeline.audit("verdict", case_id="b", note="x" * 40000)        # longer than one read from the end of the file
        pipeline.audit("verdict", case_id="c", note="short again")
        log = pipeline.read_audit()
        self.assertEqual((len(log["entries"]), log["intact"]), (3, True))
        self.assertEqual(pipeline._last_hash(), log["entries"][-1]["hash"])

    def test_an_empty_or_missing_log_starts_the_chain(self):
        self.assertEqual(pipeline._last_hash(), "0" * 64)
        pipeline.AUDIT.write_text("")
        self.assertEqual(pipeline._last_hash(), "0" * 64)
        self.assertEqual(pipeline.audit("verdict", case_id="a")["prev"], "0" * 64)

    def test_entries_written_at_the_same_moment_stay_in_one_chain(self):
        threads = [threading.Thread(target=lambda i=i: [pipeline.audit("verdict", case_id=f"{i}-{n}") for n in range(20)])
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        log = pipeline.read_audit()
        self.assertEqual((len(log["entries"]), log["intact"]), (160, True))

    def test_removing_an_entry_from_the_middle_is_detected(self):
        for n in range(5):
            pipeline.audit("verdict", case_id=str(n))
        lines = pipeline.AUDIT.read_text().splitlines()
        pipeline.AUDIT.write_text("\n".join(lines[:2] + lines[3:]) + "\n")
        self.assertFalse(pipeline.read_audit()["intact"])


class ConfigurationId(unittest.TestCase):
    def test_it_covers_the_gates_own_code(self):
        self.assertEqual(pipeline._GATE_CODE, hashlib.sha256((pipeline.ROOT / "gate.py").read_bytes()).hexdigest())

    def test_it_changes_with_the_model_and_with_the_effort(self):
        saved = {k: os.environ.get(k) for k in ("ONCE_EFFORT", "ONCE_READER_MODEL")}
        try:
            for k in saved:
                os.environ.pop(k, None)
            base = pipeline.config_id()
            self.assertEqual(base, pipeline.config_id())
            os.environ["ONCE_EFFORT"] = "high"
            effort = pipeline.config_id()
            os.environ.pop("ONCE_EFFORT")
            os.environ["ONCE_READER_MODEL"] = "claude-haiku-5-5"
            reader = pipeline.config_id()
            self.assertEqual(len({base, effort, reader}), 3)
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


if __name__ == "__main__":
    unittest.main()

"""Tests for the gate. No network, no model: run with  python -m unittest discover tests"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["ONCE_MODE"] = "replay"   # nothing in this file may reach a model

import gate  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402

MTX = pipeline.RX["RX-1001"]
SRC = gate.render_english(MTX["facts"])
GOOD_ES = {"directions": "Tome 3 tabletas por la boca 1 vez a la semana, el mismo día cada semana.",
           "warnings": ["NO tome esta medicina todos los días.", "No tome alcohol mientras toma esta medicina."]}
READ_OK = {"back_translation": "x", "dose_amount": 3, "dose_unit": "tablet", "route": "by_mouth", "times": 1,
           "per": "week", "every_n": 0, "interval_unit": "not_stated", "as_needed": False, "max_in_24h": 0,
           "duration_days": 0, "timing": ["same_day_each_week"],
           "warnings": ["avoid_alcohol", "do_not_take_every_day"], "extra_statements": []}


def verdict(label, read=READ_OK, reader_error=None, lang="es"):
    lock = gate.number_lock(SRC, label, lang)
    rows = None if reader_error else gate.compare_facts(MTX["facts"], read)
    return gate.decide(lock, rows, reader_error)


class EnglishSource(unittest.TestCase):
    def test_every_quantity_is_a_numeral(self):
        self.assertEqual(SRC["directions"], "Take 3 tablets by mouth 1 time a week on the same day each week.")
        acet = gate.render_english(pipeline.RX["RX-1006"]["facts"])
        self.assertEqual(acet["directions"], "Take 2 tablets by mouth only when needed. Wait at least 6 hours between doses. "
                                             "Do not take more than 8 tablets in 24 hours.")
        hydrox = gate.render_english(pipeline.RX["RX-1009"]["facts"])
        self.assertEqual(hydrox["directions"], "Take 1 tablet by mouth only when needed, up to 3 times a day.")
        self.assertEqual(gate.numerals(acet["directions"]), ["2", "6", "8", "24"])

    def test_all_prescriptions_render(self):
        for rx in pipeline.RX.values():
            text = gate.label_text(gate.render_english(rx["facts"]))
            self.assertNotIn("not_stated", text)
            self.assertNotIn("_", text)


class NumberLock(unittest.TestCase):
    def test_correct_label_passes(self):
        self.assertEqual(verdict(GOOD_ES)["verdict"], "RELEASE")

    def test_once_is_caught(self):
        bad = dict(GOOD_ES, directions=GOOD_ES["directions"].replace("1 vez", "once"))
        v = verdict(bad)
        self.assertEqual(v["verdict"], "HOLD")
        self.assertIn("lock", v["caught_by"])
        self.assertTrue(any("ELEVEN" in r for r in v["reasons"]))

    def test_tenfold_dose_is_caught(self):
        bad = dict(GOOD_ES, directions=GOOD_ES["directions"].replace("3 tabletas", "30 tabletas"))
        v = verdict(bad)
        self.assertEqual(v["verdict"], "HOLD")
        self.assertTrue(any("30" in r for r in v["reasons"]))

    def test_number_spelled_as_a_word_is_caught(self):
        bad = dict(GOOD_ES, directions=GOOD_ES["directions"].replace("3 tabletas", "tres tabletas"))
        self.assertEqual(verdict(bad)["verdict"], "HOLD")

    def test_native_digits_are_caught_but_still_counted(self):
        bn = {"directions": "প্রতি সপ্তাহে ১ বার ৩টি ট্যাবলেট মুখে খান।", "warnings": []}
        self.assertEqual(gate.numerals(bn["directions"]), ["1", "3"])
        lock = gate.number_lock({"directions": "Take 3 tablets 1 time a week.", "warnings": []}, bn, "bn")
        self.assertFalse(lock["ok"])
        self.assertFalse(next(c for c in lock["checks"] if c["id"] == "digits")["ok"])
        self.assertTrue(next(c for c in lock["checks"] if c["id"] == "numerals")["ok"])

    def test_decimal_comma_equals_decimal_point(self):
        self.assertEqual(gate.numerals("2,5 mL"), gate.numerals("2.5 mL"))

    def test_english_left_in_a_non_latin_label_is_caught(self):
        zh = {"directions": "每周1次 take 3片", "warnings": []}
        lock = gate.number_lock({"directions": "Take 3 tablets 1 time a week.", "warnings": []}, zh, "zh")
        self.assertFalse(lock["ok"])

    def test_units_are_allowed_in_a_non_latin_label(self):
        self.assertEqual(gate.english_leaks("每次6 mL，每天2次", "zh"), [])

    def test_leak_list_does_not_hit_real_words(self):
        # Every direction and warning the product can print, written correctly in the four Latin-script languages.
        samples = {
            "es": """Tome 3 tabletas por la boca 1 vez a la semana, el mismo día cada semana, con comida hasta terminar.
                NO tome este medicamento todos los días. No beba alcohol mientras esté usando este medicamento.
                Agite bien el frasco antes de cada uso. Guarde este medicamento en el refrigerador.
                Termine todo este medicamento, aunque se sienta mejor. Si olvida una dosis, no tome una dosis doble.
                Trague entero. No lo triture ni lo mastique. Este medicamento puede darle sueño.
                Llame a su médico de inmediato si tiene un sangrado inusual.
                Aplique una capa fina sobre la piel afectada 1 vez al día durante 14 días.
                Inyecte 18 unidades debajo de la piel 1 vez al día a la hora de acostarse, por la mañana, en ayunas.
                Tome 2 tabletas solo cuando lo necesite. Espere al menos 6 horas entre dosis. No tome más de 8 tabletas en 24 horas.""",
            "fr": """Prenez 3 comprimés par la bouche 1 fois par semaine, le même jour chaque semaine, avec de la nourriture.
                NE prenez PAS ce médicament tous les jours. Ne buvez pas d'alcool tant que vous utilisez ce médicament.
                Agitez bien le flacon avant chaque utilisation. Conservez ce médicament au réfrigérateur.
                Terminez tout ce médicament, même si vous vous sentez mieux. Si vous oubliez une dose, ne prenez pas de dose double.
                Avalez entier. Ne pas écraser ni mâcher. Ce médicament peut vous rendre somnolent.
                Appelez votre médecin immédiatement en cas de saignement inhabituel.
                Appliquez une couche mince sur la peau atteinte 1 fois par jour pendant 14 jours.
                Injectez 18 unités sous la peau 1 fois par jour au coucher, le matin, à jeun. Prenez 1 capsule le soir.
                Prenez 2 comprimés seulement en cas de besoin. Attendez au moins 6 heures entre les doses. Pas plus de 8 comprimés en 24 heures.""",
            "ht": """Pran 3 grenn nan bouch 1 fwa pa semèn, menm jou a chak semèn, ak manje.
                PA pran medikaman sa a chak jou. Pa bwè alkòl pandan tout tan w ap sèvi ak medikaman sa a.
                Souke boutèy la byen anvan chak itilizasyon. Kenbe medikaman sa a nan frijidè.
                Fini tout medikaman sa a, menm si ou santi ou pi byen. Si ou bliye yon dòz, pa pran yon dòz doub.
                Vale l antye. Pa kraze l ni moulen l. Medikaman sa a ka fè ou anvi dòmi.
                Rele doktè ou touswit si ou gen senyen ki pa nòmal.
                Mete yon kouch mens sou po ki afekte a 1 fwa pa jou pandan 14 jou.
                Pike 18 inite anba po 1 fwa pa jou lè w ap kouche, nan maten, ak vant vid.
                Pran 2 grenn sèlman lè ou bezwen. Tann omwen 6 èdtan ant dòz yo. Pa pran plis pase 8 grenn nan 24 èdtan.""",
            "pl": """Przyjmuj 3 tabletki doustnie 1 raz w tygodniu, tego samego dnia każdego tygodnia, z jedzeniem do końca.
                NIE przyjmuj tego leku codziennie. Nie pij alkoholu przez cały czas stosowania tego leku.
                Dobrze wstrząśnij butelką przed każdym użyciem. Przechowuj ten lek w lodówce.
                Zażyj cały lek do końca, nawet jeśli poczujesz się lepiej. Jeśli pominiesz dawkę, nie przyjmuj podwójnej dawki.
                Połykaj w całości. Nie rozgniataj ani nie żuj. Ten lek może powodować senność. Takie same tabletki, one są małe.
                Natychmiast zadzwoń do lekarza, jeśli wystąpi nietypowe krwawienie.
                Nakładaj cienką warstwę na zmienioną chorobowo skórę 1 raz dziennie przez 14 dni.
                Wstrzykuj 18 jednostek pod skórę 1 raz dziennie przed snem, rano, na czczo.
                Przyjmuj 2 tabletki tylko w razie potrzeby. Odczekaj co najmniej 6 godzin między dawkami. Nie więcej niż 8 tabletek w ciągu 24 godzin.""",
        }
        for lang, text in samples.items():
            self.assertEqual(gate.english_leaks(text, lang), [], lang)

    def test_common_english_leftovers_are_caught(self):
        for phrase in ("Tome 3 tabletas if you miss", "do not tome", "Tome 1 tablet", "antes de each meal", "at night"):
            self.assertTrue(gate.english_leaks(phrase, "es"), phrase)

    def test_letter_posing_as_a_digit_is_caught(self):
        bad = dict(GOOD_ES, directions=GOOD_ES["directions"].replace("1 vez", "1O veces"))
        lock = gate.number_lock(SRC, bad, "es")
        self.assertFalse(next(c for c in lock["checks"] if c["id"] == "characters")["ok"])
        self.assertEqual(verdict(bad)["verdict"], "HOLD")

    def test_hidden_direction_override_is_caught(self):
        bad = dict(GOOD_ES, directions=GOOD_ES["directions"].replace("3 tabletas", "\u202e3\u202c tabletas"))
        self.assertEqual(gate.numerals(bad["directions"]), gate.numerals(GOOD_ES["directions"]))   # numbers alone look fine
        self.assertEqual(verdict(bad)["verdict"], "HOLD")

    def test_ordinary_text_has_no_odd_characters(self):
        for text in ("每次6 mL，每天2次", "দিনে 1 বার মুখে 1টি ট্যাবলেট খান।", "Принимайте по 1 таблетке 3 раза в день",
                     "تناول 2 قرص عن طريق الفم 1 مرة في اليوم", "하루 3회 1정씩 복용하십시오", "Tome 6 ml 2 veces al día"):
            self.assertEqual(gate.odd_characters(text), [], text)


class FactsMatch(unittest.TestCase):
    def test_weekly_read_as_daily_is_caught_with_numbers_unchanged(self):
        v = verdict(GOOD_ES, dict(READ_OK, per="day"))
        self.assertEqual(v["verdict"], "HOLD")
        self.assertEqual(v["caught_by"], ["reader"])

    def test_dropped_warning_is_caught(self):
        self.assertEqual(verdict(GOOD_ES, dict(READ_OK, warnings=["avoid_alcohol"]))["verdict"], "HOLD")

    def test_added_statement_is_caught(self):
        self.assertEqual(verdict(GOOD_ES, dict(READ_OK, extra_statements=["Take an extra dose if needed"]))["verdict"], "HOLD")

    def test_wrong_unit_is_caught(self):
        self.assertEqual(verdict(GOOD_ES, dict(READ_OK, dose_unit="other"))["verdict"], "HOLD")

    def test_wrong_route_is_caught(self):
        self.assertEqual(verdict(GOOD_ES, dict(READ_OK, route="under_the_skin"))["verdict"], "HOLD")

    def test_every_one_week_equals_one_time_a_week(self):
        same = dict(READ_OK, times=0, per="not_stated", every_n=1, interval_unit="weeks")
        self.assertEqual(verdict(GOOD_ES, same)["verdict"], "RELEASE")

    def test_set_order_does_not_matter(self):
        self.assertEqual(verdict(GOOD_ES, dict(READ_OK, warnings=["do_not_take_every_day", "avoid_alcohol"]))["verdict"], "RELEASE")

    def test_a_missing_field_is_a_mismatch_not_a_pass(self):
        partial = {k: v for k, v in READ_OK.items() if k not in ("dose_amount", "warnings")}
        self.assertEqual(verdict(GOOD_ES, partial)["verdict"], "HOLD")


class FailClosed(unittest.TestCase):
    def test_no_reader_answer_holds(self):
        v = verdict(GOOD_ES, reader_error="network error")
        self.assertEqual(v["verdict"], "HOLD")
        self.assertIn("fail_closed", v["caught_by"])

    def test_missing_recording_holds_the_label(self):
        label = {"directions": "texto que nunca fue grabado 3 1", "warnings": []}
        r = pipeline.check(MTX, "es", label)
        self.assertEqual(r["verdict"], "HOLD")
        self.assertTrue(r["reader_error"])

    def test_reader_outage_test_holds(self):
        self.assertEqual(pipeline.check(MTX, "es", GOOD_ES, "reader_outage")["verdict"], "HOLD")

    def test_replay_mode_never_invents_an_answer(self):
        with self.assertRaises(llm.LLMError):
            llm.call("reader", "system that was never used", "user that was never used", {})

    def test_a_recording_never_answers_a_different_question(self):
        base = llm._key("reader", "m", "system", "user", {"a": 1}, "low")
        self.assertEqual(base, llm._key("reader", "m", "system", "user", {"a": 1}, "low"))
        for other in (llm._key("reader", "m", "system", "user", {"a": 2}, "low"),      # answer shape changed
                      llm._key("reader", "m", "system", "user", {"a": 1}, "high"),     # effort changed
                      llm._key("reader", "m2", "system", "user", {"a": 1}, "low"),     # model changed
                      llm._key("reader", "m", "system2", "user", {"a": 1}, "low"),     # instructions changed
                      llm._key("translator", "m", "system", "user", {"a": 1}, "low")):
            self.assertNotEqual(base, other)

    def test_reader_values_are_defined_by_the_printed_sentences(self):
        text = pipeline.READER_SCHEMA["properties"]["warnings"]["description"]
        for key in gate.WARNINGS:
            self.assertIn(gate.WARNING_EN[key], text)
        timing = pipeline.READER_SCHEMA["properties"]["timing"]["description"]
        for key in gate.TIMINGS:
            self.assertIn(gate.TIMING_EN[key], timing)


class Attacks(unittest.TestCase):
    def test_once_trap_rewrites_one_time(self):
        hit = pipeline.apply_attack("once_trap", MTX, "es", GOOD_ES)
        self.assertIn("once a la semana", hit["label"]["directions"])

    def test_once_trap_only_applies_to_spanish_once_daily_or_weekly(self):
        self.assertTrue(pipeline.applicable("once_trap", MTX, "es"))
        self.assertFalse(pipeline.applicable("once_trap", MTX, "bn"))
        self.assertFalse(pipeline.applicable("once_trap", pipeline.RX["RX-1002"], "es"))

    def test_tenfold_and_drop(self):
        self.assertIn("30 tabletas", pipeline.apply_attack("dose_x10", MTX, "es", GOOD_ES)["label"]["directions"])
        self.assertEqual(len(pipeline.apply_attack("drop_warning", MTX, "es", GOOD_ES)["label"]["warnings"]), 1)

    def test_attacks_do_not_change_the_original(self):
        before = gate.label_text(GOOD_ES)
        for kind in ("once_trap", "dose_x10", "drop_warning"):
            pipeline.apply_attack(kind, MTX, "es", GOOD_ES)
        self.assertEqual(gate.label_text(GOOD_ES), before)


class Audit(unittest.TestCase):
    def test_editing_the_log_breaks_the_chain(self):
        import tempfile
        old = pipeline.AUDIT
        with tempfile.TemporaryDirectory() as d:
            pipeline.AUDIT = Path(d) / "audit.jsonl"
            try:
                pipeline.audit("verdict", case_id="a", verdict="HOLD")
                pipeline.audit("signoff", case_id="a", pharmacist="P. Test", action="retranslate")
                self.assertTrue(pipeline.read_audit()["intact"])
                text = pipeline.AUDIT.read_text().replace('"HOLD"', '"RELEASE"')
                pipeline.AUDIT.write_text(text)
                self.assertFalse(pipeline.read_audit()["intact"])
            finally:
                pipeline.AUDIT = old


if __name__ == "__main__":
    unittest.main()

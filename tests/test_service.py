"""Tests for the product layer. The model is replaced by fakes: no network."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
_tmp = tempfile.mkdtemp(prefix="once-test-")
os.environ["ONCE_MODE"] = "replay"
os.environ["ONCE_DB"] = str(Path(_tmp) / "test.db")
os.environ["ONCE_SIGNING_KEY"] = "test-signing-key"

import gate  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402
import service  # noqa: E402
import store  # noqa: E402

pipeline.AUDIT = Path(_tmp) / "audit.jsonl"
MTX = dict(pipeline.RX["RX-1001"]["facts"])
GOOD = {"directions": "Tome 3 tabletas por la boca 1 vez a la semana, el mismo día cada semana.",
        "warnings": ["NO tome esta medicina todos los días.", "No tome alcohol mientras toma esta medicina."]}
READ = {"back_translation": "Take 3 tablets by mouth 1 time a week...", "dose_amount": 3, "dose_unit": "tablet",
        "route": "by_mouth", "times": 1, "per": "week", "every_n": 0, "interval_unit": "not_stated",
        "as_needed": False, "max_in_24h": 0, "duration_days": 0, "timing": ["same_day_each_week"],
        "warnings": ["avoid_alcohol", "do_not_take_every_day"], "extra_statements": []}
META = {"model": "fake", "provider": "fake", "replayed": False, "ms": 5, "tokens_in": 100, "tokens_out": 50, "cost_usd": 0.001}


class Fakes:
    """Stand-ins for the two model roles, with counters."""
    def __init__(self, label=GOOD, read=READ, second=None):
        self.label, self.read, self.writes, self.reads, self.prompts = label, read, 0, 0, []
        self.second, self.told = second, None     # the label a rewrite produces, and what the writer was told

    def translate(self, rx, lang, held=None, objections=None):
        self.writes += 1
        if held:
            self.told = {"held": held, "objections": objections}
            return {**(self.second or self.label), "meta": dict(META)}
        return {**self.label, "meta": dict(META)}

    def read_back(self, lang, label):
        self.reads += 1
        if self.read is None:
            raise llm.LLMError("reader down")
        if callable(self.read):
            return {"facts": self.read(label), "meta": dict(META)}
        return {"facts": dict(self.read), "meta": dict(META)}

    def install(self):
        pipeline.translate, pipeline.read_back = self.translate, self.read_back
        return self


_real = (pipeline.translate, pipeline.read_back)


class Base(unittest.TestCase):
    def setUp(self):
        with store.connect() as con:
            for t in ("labels", "library", "tenants", "signoffs", "idempotency"):
                con.execute(f"DELETE FROM {t}")
        store.ensure_tenant("t1", "Test pharmacy")
        store.ensure_tenant("demo", "Console demo")
        if "server" in sys.modules:           # what the console and the rate limit remember between requests
            sys.modules["server"]._labels.clear()
            sys.modules["server"].rate._hits.clear()

    def tearDown(self):
        pipeline.translate, pipeline.read_back = _real


class ScopeGuard(Base):
    def test_every_demo_prescription_is_in_scope(self):
        for rx in pipeline.RX.values():
            service.validate_facts(rx["facts"])

    def test_unmodelled_directions_are_refused_not_approximated(self):
        bad = [dict(MTX, taper="reduce by 1 tablet each week"), dict(MTX, dose_unit="puff"), dict(MTX, route="in_the_eye"),
               dict(MTX, times=0), dict(MTX, every_n=6, interval_unit="hours"), dict(MTX, dose_amount=-1),
               dict(MTX, dose_amount="three"), dict(MTX, warnings=["take_with_grapefruit"]), dict(MTX, times=1.5),
               dict(MTX, max_in_24h=1), dict(MTX, timing=["with_food", "with_food"]), dict(MTX, verb="Snort"), "text"]
        for f in bad:
            with self.assertRaises(service.Unsupported, msg=str(f)):
                service.validate_facts(f)

    def test_refused_directions_reach_no_model(self):
        fakes = Fakes().install()
        with self.assertRaises(service.Unsupported):
            service.issue("t1", "rx1", "es", dict(MTX, taper="x"))
        with self.assertRaises(service.Unsupported):
            service.issue("t1", "rx1", "xx", MTX)
        self.assertEqual((fakes.writes, fakes.reads), (0, 0))


class Privacy(Base):
    def test_nothing_but_the_directions_reaches_the_model(self):
        seen = []
        real_call = llm.call

        def spy(role, system, user, schema):
            seen.append(system + "\n" + user)
            if role == "translator":
                return dict(GOOD), dict(META)
            return dict(READ), dict(META)
        llm.call = spy
        try:
            rx = pipeline.RX["RX-1001"]
            service.issue("t1", "SECRET-RX-REF-778", "es", rx["facts"])
        finally:
            llm.call = real_call
        sent = "\n".join(seen)
        self.assertEqual(len(seen), 2)
        for private in (rx["patient"], rx["drug"], rx["strength"], rx["prescriber"], "SECRET-RX-REF-778", "t1"):
            self.assertNotIn(private, sent)

    def test_the_reader_is_never_shown_the_english_or_the_record(self):
        seen = {}
        real_call = llm.call

        def spy(role, system, user, schema):
            seen[role] = user
            return (dict(GOOD), dict(META)) if role == "translator" else (dict(READ), dict(META))
        llm.call = spy
        try:
            service.issue("t1", "rx1", "es", MTX)
        finally:
            llm.call = real_call
        self.assertEqual(seen["reader"], gate.label_text(GOOD))
        self.assertNotIn("Take 3 tablets", seen["reader"])


class IssueAndLibrary(Base):
    def test_release_then_reuse_without_a_model_call(self):
        fakes = Fakes().install()
        first = service.issue("t1", "rx1", "es", MTX)
        self.assertEqual((first["verdict"], first["origin"], first["usage"]["model_calls"]), ("RELEASE", "once", 2))
        self.assertEqual(first["label"]["directions"], GOOD["directions"])
        second = service.issue("t1", "rx2", "es", MTX)
        self.assertEqual((second["verdict"], second["origin"], second["usage"]["model_calls"]), ("RELEASE", "library", 0))
        self.assertEqual((fakes.writes, fakes.reads), (1, 1))
        self.assertEqual(second["usage"]["cost_usd"], 0)

    def test_different_facts_do_not_share_a_library_entry(self):
        fakes = Fakes().install()
        service.issue("t1", "rx1", "es", MTX)
        service.issue("t1", "rx2", "es", dict(MTX, dose_amount=4), rewrite=False)
        self.assertEqual(fakes.writes, 2)

    def test_a_held_label_is_never_returned_or_banked(self):
        fakes = Fakes(read=dict(READ, per="day")).install()
        view = service.issue("t1", "rx1", "es", MTX)
        self.assertEqual(view["verdict"], "HOLD")
        self.assertIsNone(view["label"])
        self.assertIn("English", view["fallback"])
        self.assertEqual(store.library_list(), [])
        self.assertIsNone(json.loads(json.dumps(service.public(view)))["label"])
        self.assertEqual(fakes.writes, 2)   # the first attempt and its one rewrite, both held

    def test_reader_outage_holds(self):
        Fakes(read=None).install()
        view = service.issue("t1", "rx1", "es", MTX)
        self.assertEqual(view["verdict"], "HOLD")
        self.assertIsNone(view["label"])

    def test_tampered_library_entry_is_rechecked_and_replaced(self):
        fakes = Fakes().install()
        service.issue("t1", "rx1", "es", MTX)
        fh = service.facts_hash(service.validate_facts(MTX))
        with store.connect() as con:   # someone edits the stored label behind the service's back
            con.execute("UPDATE library SET label_json = ? WHERE facts_hash = ?",
                        (json.dumps(dict(GOOD, directions=GOOD["directions"].replace("3 tabletas", "30 tabletas"))), fh))
        view = service.issue("t1", "rx2", "es", MTX)
        self.assertEqual((view["verdict"], view["origin"]), ("RELEASE", "once"))
        self.assertIn("3 tabletas", view["label"]["directions"])
        self.assertEqual(fakes.writes, 2)

    def test_a_damaged_library_entry_is_dropped_not_trusted_and_not_fatal(self):
        fh = service.facts_hash(service.validate_facts(MTX))
        for column, damage in (("reader_facts_json", '{"dose_amount": "three"}'), ("reader_facts_json", "not json"),
                               ("label_json", "not json"), ("label_json", '{"directions": 3}'),
                               ("reader_facts_json", json.dumps(dict(READ, warnings=None)))):
            with store.connect() as con:
                con.execute("DELETE FROM library")
            fakes = Fakes().install()
            service.issue("t1", "rx1", "es", MTX)
            with store.connect() as con:
                con.execute(f"UPDATE library SET {column} = ? WHERE facts_hash = ?", (damage, fh))
            view = service.issue("t1", "rx2", "es", MTX)
            self.assertEqual((view["verdict"], view["origin"], fakes.writes), ("RELEASE", "once", 2), (column, damage))
            self.assertEqual(json.loads(store.library_list()[0]["label_json"])["directions"], GOOD["directions"])

    def test_use_library_false_always_writes_fresh(self):
        fakes = Fakes().install()
        service.issue("t1", "rx1", "es", MTX)
        service.issue("t1", "rx2", "es", MTX, use_library=False)
        self.assertEqual(fakes.writes, 2)


class VerifyExternal(Base):
    def test_a_good_outside_translation_passes(self):
        fakes = Fakes().install()
        view = service.verify_external("t1", "rx1", "es", MTX, GOOD)
        self.assertEqual((view["verdict"], view["origin"], fakes.writes, fakes.reads), ("RELEASE", "external", 0, 1))

    def test_an_outside_translation_with_once_is_held_by_code(self):
        Fakes(read=dict(READ, times=11)).install()
        bad = dict(GOOD, directions=GOOD["directions"].replace("1 vez", "once"))
        view = service.verify_external("t1", "rx1", "es", MTX, bad)
        self.assertEqual(view["verdict"], "HOLD")
        self.assertTrue(any("ELEVEN" in r for r in view["reasons"]))

    def test_malformed_label_is_refused(self):
        Fakes().install()
        for bad in (None, {}, {"directions": ""}, {"directions": "x", "warnings": [1]}, "text"):
            with self.assertRaises(service.Unsupported):
                service.verify_external("t1", "rx1", "es", MTX, bad)


class Receipts(Base):
    def test_receipt_verifies_and_any_edit_breaks_it(self):
        Fakes().install()
        r = service.issue("t1", "rx1", "es", MTX)["receipt"]
        self.assertTrue(service.receipt_valid(r))
        self.assertEqual(r["label_sha256"], service.label_sha(GOOD))
        for field, value in (("verdict", "HOLD"), ("label_sha256", "0" * 64), ("rx_ref", "rx9"), ("config_id", "x")):
            self.assertFalse(service.receipt_valid(dict(r, **{field: value})), field)
        self.assertFalse(service.receipt_valid({"verdict": "RELEASE"}))
        self.assertFalse(service.receipt_valid(None))

    def test_a_held_label_gets_a_receipt_that_says_hold(self):
        Fakes(read=dict(READ, per="day")).install()
        r = service.issue("t1", "rx1", "es", MTX)["receipt"]
        self.assertEqual(r["verdict"], "HOLD")
        self.assertTrue(service.receipt_valid(r))


class Tenants(Base):
    def test_only_the_hash_of_a_key_is_stored(self):
        tenant_id, key = store.create_tenant("Pharmacy A")
        self.assertEqual(store.tenant_for_key(key)["id"], tenant_id)
        self.assertIsNone(store.tenant_for_key(key + "x"))
        self.assertIsNone(store.tenant_for_key(""))
        self.assertNotIn(key, Path(os.environ["ONCE_DB"]).read_bytes().decode("latin1"))

    def test_one_tenant_cannot_read_anothers_label(self):
        Fakes().install()
        store.ensure_tenant("t2", "Other")
        view = service.issue("t1", "rx1", "es", MTX)
        self.assertIsNotNone(store.get_label("t1", view["id"]))
        self.assertIsNone(store.get_label("t2", view["id"]))

    def test_usage_is_metered_per_tenant(self):
        Fakes().install()
        store.ensure_tenant("t2", "Other")
        service.issue("t1", "rx1", "es", MTX)
        service.issue("t1", "rx2", "es", MTX)
        u = store.usage("t1")[0]
        self.assertEqual((u["labels"], u["released"], u["from_library"], u["model_calls"]), (2, 2, 1, 2))
        self.assertEqual(store.usage("t2"), [])

    def test_an_answer_from_a_recording_is_not_counted_or_priced_as_a_model_call(self):
        fakes = Fakes().install()
        recorded = {**META, "replayed": True}
        pipeline.read_back = lambda lang, label: {"facts": dict(READ), "meta": dict(recorded)}
        out = service.issue("t1", "rx1", "es", MTX)       # the writer answered live, the reader from a recording
        self.assertEqual(fakes.writes, 1)
        self.assertEqual((out["verdict"], out["usage"]["model_calls"], out["usage"]["recorded_answers"]), ("RELEASE", 1, 1))
        self.assertAlmostEqual(out["usage"]["cost_usd"], META["cost_usd"])
        month = store.usage("t1")[0]
        self.assertEqual(month["model_calls"], 1)
        self.assertAlmostEqual(month["model_cost_usd"], META["cost_usd"])


class Rewrite(Base):
    """A held label gets one more attempt. The second attempt earns nothing by itself."""
    BAD = dict(GOOD, directions=GOOD["directions"].replace("3 tabletas", "30 tabletas"))

    def test_a_held_first_attempt_is_rewritten_once_and_gated_again(self):
        fake = Fakes(label=self.BAD, second=GOOD).install()
        store.ensure_tenant("t1", "Test")
        out = service.issue("t1", "rx1", "es", MTX)
        self.assertEqual((out["verdict"], out["origin"]), ("RELEASE", "once"))
        self.assertEqual(out["label"]["directions"], GOOD["directions"])
        self.assertEqual((fake.writes, fake.reads, out["usage"]["model_calls"]), (2, 2, 4))
        # The writer was told exactly what the gate objected to.
        self.assertEqual(fake.told["held"]["directions"], self.BAD["directions"])
        self.assertTrue(any("30" in r for r in fake.told["objections"]))
        # The held attempt is on record, but its text is not handed back.
        earlier = out["evidence"]["earlier_attempts"]
        self.assertEqual(len(earlier), 1)
        self.assertTrue(any("30" in r for r in earlier[0]["held_for"]))
        self.assertNotIn("30 tabletas", json.dumps(service.public(out), ensure_ascii=False))
        kinds = [e["kind"] for e in pipeline.read_audit()["entries"]]
        self.assertEqual(kinds[-2:], ["rewrite", "verdict"])
        # Only the label that passed goes into the library.
        banked = store.library_list()
        self.assertEqual(len(banked), 1)
        self.assertEqual(json.loads(banked[0]["label_json"])["directions"], GOOD["directions"])

    def test_a_rewrite_that_is_also_held_stays_held(self):
        fake = Fakes(label=self.BAD, second=self.BAD).install()
        store.ensure_tenant("t1", "Test")
        out = service.issue("t1", "rx1", "es", MTX)
        self.assertEqual((out["verdict"], out["label"]), ("HOLD", None))
        self.assertEqual(fake.writes, 2)          # one rewrite, never a loop
        self.assertEqual(store.library_list(), [])

    def test_a_silent_reader_is_not_answered_with_a_rewrite(self):
        fake = Fakes(read=None).install()
        store.ensure_tenant("t1", "Test")
        out = service.issue("t1", "rx1", "es", MTX)
        self.assertEqual(out["verdict"], "HOLD")
        self.assertEqual(fake.writes, 1)

    def test_rewrite_can_be_switched_off(self):
        fake = Fakes(label=self.BAD, second=GOOD).install()
        store.ensure_tenant("t1", "Test")
        out = service.issue("t1", "rx1", "es", MTX, rewrite=False)
        self.assertEqual((out["verdict"], fake.writes), ("HOLD", 1))

    def test_a_translation_from_outside_is_never_rewritten(self):
        fake = Fakes(second=GOOD).install()
        store.ensure_tenant("t1", "Test")
        out = service.verify_external("t1", "rx1", "es", MTX, self.BAD)
        self.assertEqual((out["verdict"], fake.writes), ("HOLD", 0))


class Http(Base):
    """The real server on a free port, with fake model roles."""
    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, method, path, body=None, key=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("Authorization", "Bearer " + key)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_api_end_to_end(self):
        Fakes().install()
        _, key = store.create_tenant("Pharmacy A")
        _, other = store.create_tenant("Pharmacy B")
        body = {"rx_ref": "rx-77", "lang": "es", "facts": MTX}

        self.assertEqual(self.call("POST", "/v1/labels", body)[0], 401)
        self.assertEqual(self.call("POST", "/v1/labels", body, "once_wrong")[0], 401)

        status, out = self.call("POST", "/v1/labels", body, key)
        self.assertEqual((status, out["verdict"], out["origin"]), (200, "RELEASE", "once"))
        self.assertNotIn("_result", out)

        status, again = self.call("POST", "/v1/labels", body, key)
        self.assertEqual((again["origin"], again["usage"]["model_calls"]), ("library", 0))

        self.assertEqual(self.call("GET", f"/v1/labels/{out['id']}", key=key)[0], 200)
        self.assertEqual(self.call("GET", f"/v1/labels/{out['id']}", key=other)[0], 404)

        self.assertTrue(self.call("POST", "/v1/receipts/verify", {"receipt": out["receipt"]})[1]["valid"])
        self.assertFalse(self.call("POST", "/v1/receipts/verify", {"receipt": dict(out["receipt"], verdict="HOLD")})[1]["valid"])

        status, refused = self.call("POST", "/v1/labels", {"rx_ref": "x", "lang": "es", "facts": dict(MTX, taper="x")}, key)
        self.assertEqual((status, refused["verdict"], refused["label"]), (422, "REFUSED", None))

        status, checked = self.call("POST", "/v1/verify", dict(body, label=GOOD), key)
        self.assertEqual((status, checked["verdict"], checked["origin"]), (200, "RELEASE", "external"))

        status, usage = self.call("GET", "/v1/usage", key=key)
        self.assertEqual(usage["months"][0]["labels"], 3)
        self.assertEqual(self.call("GET", "/v1/vocabulary", key=key)[0], 200)
        self.assertEqual(self.call("GET", "/healthz")[0], 200)

    def test_held_label_is_not_returned_over_the_api(self):
        Fakes(read=dict(READ, per="day")).install()
        _, key = store.create_tenant("Pharmacy A")
        status, out = self.call("POST", "/v1/labels", {"rx_ref": "rx-1", "lang": "es", "facts": MTX}, key)
        self.assertEqual((status, out["verdict"], out["label"]), (200, "HOLD", None))
        got = self.call("GET", f"/v1/labels/{out['id']}", key=key)[1]
        self.assertIsNone(got["label"])
        self.assertNotIn(GOOD["directions"], json.dumps(out, ensure_ascii=False))

    def test_translator_outage_returns_no_label(self):
        def boom(rx, lang):
            raise llm.LLMError("writer down")
        pipeline.translate = boom
        _, key = store.create_tenant("Pharmacy A")
        status, out = self.call("POST", "/v1/labels", {"rx_ref": "rx-1", "lang": "es", "facts": MTX}, key)
        self.assertEqual((status, out["verdict"], out["label"]), (503, "UNAVAILABLE", None))

    def test_console_is_closed_off_this_machine_without_a_token(self):
        old = self.server._bound_host
        self.server._bound_host = "0.0.0.0"
        try:
            self.assertEqual(self.call("GET", "/api/config")[0], 403)
            self.assertEqual(self.call("POST", "/api/signoff", {})[0], 403)
            os.environ["ONCE_CONSOLE_TOKEN"] = "tok123"
            self.assertEqual(self.call("GET", "/api/config")[0], 403)
            self.assertEqual(self.call("GET", "/api/config?token=tok123")[0], 200)
            self.assertEqual(self.call("GET", "/api/config?token=wrong")[0], 403)
        finally:
            os.environ.pop("ONCE_CONSOLE_TOKEN", None)
            self.server._bound_host = old

    def test_a_stand_in_api_is_named_on_the_console_and_kept_off_the_public_health_page(self):
        saved = {k: os.environ.get(k) for k in ("ANTHROPIC_BASE_URL", "ONCE_PROVIDER")}
        os.environ.update(ANTHROPIC_BASE_URL="http://127.0.0.1:8099", ONCE_PROVIDER="api")
        try:
            self.assertEqual(self.call("GET", "/api/config")[1]["llm"]["endpoint"], "http://127.0.0.1:8099")
            status, health = self.call("GET", "/healthz")
            self.assertEqual((status, health["ok"]), (200, True))
            self.assertNotIn("endpoint", health)
            self.assertNotIn("8099", json.dumps(health))
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertNotIn("endpoint", self.call("GET", "/api/config")[1]["llm"])

    def test_api_description_is_public_and_matches_the_gate(self):
        status, spec = self.call("GET", "/v1/openapi.json")
        self.assertEqual(status, 200)
        facts = spec["components"]["schemas"]["Facts"]["properties"]
        self.assertEqual(facts["warnings"]["items"]["enum"], gate.WARNINGS)
        self.assertEqual(facts["dose_unit"]["enum"], gate.DOSE_UNITS)
        # Every field the scope guard accepts is described, and nothing else.
        self.assertEqual(set(facts), service._ALLOWED)
        for path in ("/v1/labels", "/v1/verify", "/v1/labels/{id}", "/v1/usage", "/v1/receipts/verify"):
            self.assertIn(path, spec["paths"])

    def test_the_full_proof_cannot_be_started_from_the_page(self):
        req = urllib.request.Request(self.base + "/api/suite", method="POST", data=json.dumps({"scope": "full"}).encode())
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=10) as r:
            lines = [json.loads(x) for x in r.read().decode().splitlines() if x.strip()]
        self.assertTrue(any("command line" in json.dumps(x) for x in lines))
        self.assertFalse(any(x.get("event") == "case" for x in lines))

    def test_oversized_and_malformed_bodies_are_rejected(self):
        _, key = store.create_tenant("Pharmacy A")
        self.assertEqual(self.call("POST", "/v1/labels", {"pad": "x" * 70000}, key)[0], 400)
        self.assertEqual(self.call("POST", "/v1/labels", [1, 2], key)[0], 400)


class ScopeGuardContradictions(Base):
    """A record that is well-formed and cannot be right is refused before any model sees it."""
    def refused(self, facts):
        with self.assertRaises(service.Unsupported, msg=str(facts)) as caught:
            service.validate_facts(facts)
        return str(caught.exception)

    def test_units_verbs_and_routes_that_do_not_go_together(self):
        self.assertIn("does not fit route", self.refused(dict(MTX, verb="Inject")))
        self.assertIn("does not fit route", self.refused(dict(MTX, route="under_the_skin")))
        self.assertIn("does not fit route", self.refused(dict(MTX, dose_unit="unit")))
        self.assertIn("does not fit route", self.refused(dict(MTX, verb="Apply")))
        cream = dict(pipeline.RX["RX-1008"]["facts"])
        self.assertIn("thin layer", self.refused(dict(cream, max_in_24h=2)))
        self.assertIn("does not fit route", self.refused(dict(cream, route="by_mouth", verb="Take")))

    def test_instructions_that_contradict_each_other(self):
        daily = dict(MTX, per="day", timing=[], warnings=[])
        self.assertIn("with_food and on_an_empty_stomach", self.refused(dict(daily, timing=["with_food", "on_an_empty_stomach"])))
        self.assertIn("weekly schedule", self.refused(dict(daily, timing=["same_day_each_week"])))
        self.assertIn("times of day", self.refused(dict(daily, times=2, timing=["in_the_morning"])))
        self.assertIn("times of day", self.refused(dict(daily, times=1, timing=["in_the_morning", "at_bedtime"])))
        hourly = dict(daily, times=0, per="not_stated", every_n=6, interval_unit="hours")
        self.assertIn("every N hours", self.refused(dict(hourly, timing=["at_bedtime"])))
        service.validate_facts(dict(daily, times=2, timing=["in_the_morning", "in_the_evening"]))
        service.validate_facts(dict(daily, times=1, timing=["at_bedtime", "with_food"]))

    def test_a_schedule_that_exceeds_its_own_daily_maximum(self):
        daily = dict(MTX, per="day", timing=[], warnings=[], dose_amount=2)
        self.assertIn("above max_in_24h", self.refused(dict(daily, times=4, max_in_24h=6)))
        hourly = dict(daily, times=0, per="not_stated", every_n=4, interval_unit="hours")
        self.assertIn("above max_in_24h", self.refused(dict(hourly, max_in_24h=8)))          # 6 doses of 2 is 12
        service.validate_facts(dict(daily, times=4, max_in_24h=8))
        service.validate_facts(dict(hourly, as_needed=True, max_in_24h=8))     # only when needed: the maximum is the limit
        self.assertIn("smaller than one dose", self.refused(dict(daily, times=1, max_in_24h=1)))

    def test_numbers_a_label_cannot_print_exactly(self):
        liquid = dict(MTX, dose_unit="mL")
        for amount in (0.3333, 1.125, 2.505, 1 / 3):
            self.assertIn("decimal places", self.refused(dict(liquid, dose_amount=amount)))
        for amount in (2.5, 0.25, 0.125, 7.25, 12):
            service.validate_facts(dict(liquid, dose_amount=amount))
        for bad in (float("inf"), float("nan"), True, "3", None, [3]):
            self.refused(dict(liquid, dose_amount=bad))

    def test_a_whole_number_sent_as_a_decimal_is_the_same_prescription(self):
        a, b = service.validate_facts(MTX), service.validate_facts(dict(MTX, dose_amount=3.0, times=1.0))
        self.assertEqual(service.facts_hash(a), service.facts_hash(b))
        self.assertEqual(gate.render_english(b)["directions"], gate.render_english(a)["directions"])
        self.assertIsInstance(b["dose_amount"], int)

    def test_malformed_lists_are_refused_not_crashed_on(self):
        for bad in (dict(MTX, warnings=[["avoid_alcohol"]]), dict(MTX, timing=[{}]), dict(MTX, warnings="avoid_alcohol"),
                    dict(MTX, timing=None), dict(MTX, warnings=[None]), dict(MTX, as_needed="yes"), dict(MTX, verb=["Take"]),
                    dict(MTX, route={"a": 1}), [MTX], None, 3):
            self.refused(bad)

    def test_every_refusal_names_what_is_wrong(self):
        said = self.refused(dict(MTX, taper="x", dose_unit="puff", times=0))
        for part in ("taper", "dose_unit must be one of", "times + per"):
            self.assertIn(part, said)


class References(Base):
    def test_a_reference_cannot_carry_a_name(self):
        for ok in ("rx-77", "RX-1001", "store12/2026:000451", "a", "A_b.c#9+1"):
            self.assertEqual(service.clean_ref(ok), ok)
        self.assertEqual((service.clean_ref(None), service.clean_ref("")), ("", ""))
        for bad in ("Maria Garcia", "garcia, maria 1961-04-02", " rx-1", "x" * 81, "rx\n1", "né-1", 77, ["rx"], "-rx"):
            with self.assertRaises(service.Unsupported, msg=repr(bad)):
                service.clean_ref(bad)

    def test_a_request_with_a_name_in_the_reference_reaches_no_model(self):
        fakes = Fakes().install()
        with self.assertRaises(service.Unsupported):
            service.issue("t1", "Maria Garcia", "es", MTX)
        with self.assertRaises(service.Unsupported):
            service.verify_external("t1", "Maria Garcia", "es", MTX, GOOD)
        self.assertEqual((fakes.writes, fakes.reads), (0, 0))


class OutsideLabels(Base):
    def test_only_the_text_the_gate_checks_is_accepted(self):
        for bad in (dict(GOOD, note="Tome 30 tabletas"), dict(GOOD, directions="x" * (service.MAX_DIRECTIONS + 1)),
                    dict(GOOD, warnings=["w"] * (service.MAX_WARNINGS + 1)),
                    dict(GOOD, warnings=["x" * (service.MAX_WARNING + 1)]), dict(GOOD, directions="   "),
                    dict(GOOD, directions="Tome 3 " + chr(0xD800))):
            with self.assertRaises(service.Unsupported, msg=str(bad)[:60]):
                service.clean_label(bad)

    def test_blank_warning_lines_are_dropped_and_text_is_trimmed(self):
        out = service.clean_label({"directions": "  Tome 3.  ", "warnings": [" a ", "", "  "]})
        self.assertEqual(out, {"directions": "Tome 3.", "warnings": ["a"]})

    def test_an_outside_label_in_the_wrong_language_is_held_by_code(self):
        Fakes().install()        # a reader that would wave it through
        french = {"directions": "Prenez 3 comprimés par la bouche 1 fois par semaine, le même jour chaque semaine.",
                  "warnings": ["NE prenez PAS ce médicament tous les jours.", "Ne buvez pas d'alcool avec ce médicament."]}
        view = service.verify_external("t1", "rx1", "es", MTX, french)
        self.assertEqual((view["verdict"], view["label"]), ("HOLD", None))
        self.assertTrue(any("French" in r for r in view["reasons"]))

    def test_an_outside_label_with_a_warning_missing_is_held_by_code(self):
        Fakes().install()
        view = service.verify_external("t1", "rx1", "es", MTX, dict(GOOD, warnings=GOOD["warnings"][:1]))
        self.assertEqual(view["verdict"], "HOLD")
        self.assertTrue(any("the prescription has 2, the label has 1" in r for r in view["reasons"]))


class SigningKey(Base):
    def test_the_key_is_made_once_and_kept_private_however_many_requests_arrive_together(self):
        saved_root, saved_env = service.ROOT, os.environ.pop("ONCE_SIGNING_KEY")
        with tempfile.TemporaryDirectory() as tmp:
            service.ROOT = Path(tmp)
            service._key_cache.clear()
            try:
                got, threads = [], [threading.Thread(target=lambda: got.append(service._signing_key())) for _ in range(16)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                path = Path(tmp) / ".signing_key"
                self.assertEqual(len(set(got)), 1)
                self.assertEqual(got[0], path.read_text().strip().encode())
                self.assertEqual(len(got[0]), 64)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                receipt = service.make_receipt(verdict="RELEASE", label_sha256="x")
                self.assertTrue(service.receipt_valid(receipt))
                service._key_cache.clear()                      # a restart reads the same key back
                self.assertTrue(service.receipt_valid(receipt))
            finally:
                service.ROOT = saved_root
                os.environ["ONCE_SIGNING_KEY"] = saved_env
                service._key_cache.clear()

    def test_a_receipt_with_odd_text_in_it_is_invalid_not_a_crash(self):
        for odd in ({"signature": "é" * 64, "verdict": "RELEASE"}, {"signature": None}, {"signature": chr(0xD800)},
                    {"signature": "0" * 64, "x": chr(0xD800)}, [], "text", {"signature": ["a"]}):
            self.assertFalse(service.receipt_valid(odd), repr(odd))


class LibraryAcrossConfigurations(Base):
    """A receipt names one configuration of the gate. A stored label is reused under a new configuration only
    after the reader, as it is now, has read it again."""
    def setUp(self):
        super().setUp()
        self._real_config = pipeline.config_id

    def tearDown(self):
        pipeline.config_id = self._real_config
        super().tearDown()

    def test_a_stored_label_is_read_again_once_after_the_gate_changes(self):
        fakes = Fakes().install()
        first = service.issue("t1", "rx1", "es", MTX)
        pipeline.config_id = lambda: "newconfig0001"
        second = service.issue("t1", "rx2", "es", MTX)
        self.assertEqual((second["verdict"], second["origin"]), ("RELEASE", "library"))
        self.assertEqual((fakes.writes, fakes.reads, second["usage"]["model_calls"]), (1, 2, 1))
        self.assertEqual(second["receipt"]["config_id"], "newconfig0001")
        self.assertNotEqual(first["receipt"]["config_id"], "newconfig0001")
        self.assertEqual(store.library_list()[0]["config_id"], "newconfig0001")
        third = service.issue("t1", "rx3", "es", MTX)
        self.assertEqual((third["origin"], third["usage"]["model_calls"], fakes.reads), ("library", 0, 2))

    def test_a_reviewers_approval_survives_the_second_reading(self):
        Fakes().install()
        service.issue("t1", "rx1", "es", MTX)
        fh = service.facts_hash(service.validate_facts(MTX))
        store.library_approve(fh, "es", "R. Reviewer, Spanish")
        pipeline.config_id = lambda: "newconfig0002"
        service.issue("t1", "rx2", "es", MTX)
        row = store.library_list()[0]
        self.assertEqual((row["status"], row["approved_by"], row["uses"]), ("reviewer_approved", "R. Reviewer, Spanish", 1))

    def test_a_stored_label_the_new_gate_holds_is_dropped_and_written_anew(self):
        fakes = Fakes().install()
        service.issue("t1", "rx1", "es", MTX)
        pipeline.config_id = lambda: "newconfig0003"
        answers = iter([dict(READ, per="day")])                 # the new reader disagrees with the stored label, once
        fakes.read = lambda label: next(answers, dict(READ))
        out = service.issue("t1", "rx2", "es", MTX)
        self.assertEqual((out["verdict"], out["origin"], fakes.writes), ("RELEASE", "once", 2))
        self.assertEqual(store.library_list()[0]["config_id"], "newconfig0003")

    def test_with_no_reader_the_stored_label_is_held_and_kept(self):
        fakes = Fakes().install()
        service.issue("t1", "rx1", "es", MTX)
        pipeline.config_id = lambda: "newconfig0004"
        fakes.read = None
        out = service.issue("t1", "rx2", "es", MTX)
        self.assertEqual((out["verdict"], out["label"], out["origin"], fakes.writes), ("HOLD", None, "library", 1))
        self.assertEqual(len(store.library_list()), 1)


class SignOff(Base):
    def held(self, tenant="t1"):
        Fakes(read=dict(READ, per="day")).install()
        return service.issue(tenant, "rx1", "es", MTX, rewrite=False)["id"]

    def test_a_named_pharmacist_closes_a_held_label_once(self):
        label_id = self.held()
        self.assertEqual([r["id"] for r in store.list_labels("t1", waiting=True)], [label_id])
        done = service.sign_off("t1", label_id, "  A. Rahman, RPh 12345  ", "english_and_interpreter")
        self.assertEqual((done["pharmacist"], done["action"]), ("A. Rahman, RPh 12345", "english_and_interpreter"))
        self.assertEqual(store.list_labels("t1", waiting=True), [])
        last = pipeline.read_audit()["entries"][-1]
        self.assertEqual((last["kind"], last["case_id"], last["tenant"]), ("signoff", label_id, "t1"))
        with self.assertRaises(service.Refusal) as again:
            service.sign_off("t1", label_id, "B. Second", "retranslate")
        self.assertEqual(again.exception.status, 404)
        self.assertEqual(store.get_signoff(label_id)["pharmacist"], "A. Rahman, RPh 12345")     # the first decision stands

    def test_there_is_no_action_that_releases(self):
        label_id = self.held()
        for action in ("release", "override", "approve", None, ["english_and_interpreter"], ""):
            with self.assertRaises(service.Refusal) as no:
                service.sign_off("t1", label_id, "A. Rahman", action)
            self.assertEqual(no.exception.status, 403, action)
        self.assertEqual(store.get_label("t1", label_id)["verdict"], "HOLD")

    def test_no_name_no_sign_off(self):
        label_id = self.held()
        for who in ("", "   ", None):
            with self.assertRaises(service.Refusal) as no:
                service.sign_off("t1", label_id, who, "retranslate")
            self.assertEqual(no.exception.status, 400)

    def test_only_a_held_label_of_your_own_can_be_signed_off(self):
        label_id = self.held()
        store.ensure_tenant("t2", "Other")
        Fakes().install()
        released = service.issue("t1", "rx2", "es", MTX)["id"]
        for tenant, target in (("t2", label_id), ("t1", released), ("t1", "lbl_nothing"), ("t1", None), ("t1", ["x"])):
            with self.assertRaises(service.Refusal) as no:
                service.sign_off(tenant, target, "A. Rahman", "retranslate")
            self.assertEqual(no.exception.status, 404, (tenant, target))


class Storage(Base):
    def test_a_database_from_the_first_version_is_brought_up_to_date_in_place(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            con = sqlite3.connect(path)
            con.executescript(store.SCHEMA)        # the first schema: no revoked_at, no recorded_answers, two tables fewer
            con.execute("INSERT INTO tenants (id, name, key_hash, created_at) VALUES ('old', 'Old pharmacy', 'h', '2026-01-01')")
            con.commit()
            self.assertNotIn("revoked_at", [r[1] for r in con.execute("PRAGMA table_info(tenants)")])
            con.close()
            saved = os.environ["ONCE_DB"]
            os.environ["ONCE_DB"] = str(path)
            try:
                tenants = {t["id"]: t for t in store.list_tenants()}
                self.assertEqual((tenants["old"]["name"], tenants["old"]["revoked_at"]), ("Old pharmacy", None))
                with store.connect() as con:
                    self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
                    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                self.assertTrue({"signoffs", "idempotency"} <= names)
                store._ready.discard(str(path))
                self.assertEqual(len(store.list_tenants()), 1)          # preparing it a second time changes nothing
            finally:
                os.environ["ONCE_DB"] = saved

    def test_a_revoked_key_stops_working_and_a_rotated_one_replaces_the_old(self):
        tenant_id, key = store.create_tenant("Pharmacy A")
        new = store.rotate_key(tenant_id)
        self.assertIsNone(store.tenant_for_key(key))
        self.assertEqual(store.tenant_for_key(new)["id"], tenant_id)
        self.assertTrue(store.revoke_tenant(tenant_id))
        self.assertIsNone(store.tenant_for_key(new))
        self.assertFalse(store.revoke_tenant(tenant_id))
        self.assertIsNone(store.rotate_key("tn_nobody"))
        self.assertTrue(next(t for t in store.list_tenants() if t["id"] == tenant_id)["revoked_at"])
        again = store.rotate_key(tenant_id)                           # a revoked tenant can be given a key again
        self.assertEqual(store.tenant_for_key(again)["id"], tenant_id)

    def test_labels_are_listed_newest_first_in_pages(self):
        Fakes().install()
        ids = [service.issue("t1", f"rx{n}", "es", MTX)["id"] for n in range(5)]
        page = store.list_labels("t1", limit=2)
        self.assertEqual([r["id"] for r in page], ids[:2:-1])
        rest = store.list_labels("t1", limit=10, before=page[-1]["id"])
        self.assertEqual([r["id"] for r in rest], ids[2::-1])
        self.assertEqual(store.list_labels("t1", verdict="HOLD"), [])
        self.assertEqual(store.list_labels("t1", before="lbl_unknown"), [])
        self.assertEqual(store.list_labels("t2"), [])

    def test_a_repeated_request_is_claimed_once(self):
        self.assertEqual(store.idem_begin("t1", "k1", "sha-a"), ("new", None))
        self.assertEqual(store.idem_begin("t1", "k1", "sha-a"), ("busy", None))
        self.assertEqual(store.idem_begin("t1", "k1", "sha-b"), ("conflict", None))
        self.assertEqual(store.idem_begin("t2", "k1", "sha-b"), ("new", None))          # keys belong to one tenant
        store.idem_finish("t1", "k1", 200, {"id": "lbl_1"})
        state, row = store.idem_begin("t1", "k1", "sha-a")
        self.assertEqual((state, row["status"], json.loads(row["response_json"])), ("replay", 200, {"id": "lbl_1"}))
        store.idem_clear("t1", "k1")
        self.assertEqual(store.idem_begin("t1", "k1", "sha-b"), ("new", None))

    def test_a_claim_left_behind_by_a_crash_does_not_block_the_key_for_ever(self):
        store.idem_begin("t1", "k1", "sha-a")
        with store.connect() as con:
            con.execute("UPDATE idempotency SET created = created - ?", (store.IDEMPOTENCY_BUSY_S + 5,))
        self.assertEqual(store.idem_begin("t1", "k1", "sha-a"), ("new", None))


class HttpHardening(Http):
    def raw(self, method, path, data=None, headers=None):
        """Status, headers and parsed body, with full control of what is sent."""
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            sent = {"Host": f"127.0.0.1:{self.httpd.server_address[1]}", **(headers or {})}
            if data is not None and "Content-Length" not in sent:
                sent["Content-Length"] = str(len(data))
            for k, v in sent.items():
                conn.putheader(k, v)
            conn.endheaders(data)
            r = conn.getresponse()
            text = r.read().decode()
            try:
                parsed = json.loads(text) if text else None
            except ValueError:
                parsed = text
            return r.status, dict(r.getheaders()), parsed
        finally:
            conn.close()

    def post(self, path, body, key=None, **headers):
        sent = {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        if key:
            sent["Authorization"] = "Bearer " + key
        return self.raw("POST", path, json.dumps(body).encode(), sent)

    def events(self, body, **headers):
        _, _, text = self.post("/api/check", body, **headers)
        return [json.loads(line) for line in text.splitlines() if line.strip()] if isinstance(text, str) else [text]

    def test_a_body_that_lies_about_its_length_is_refused_at_once(self):
        _, key = store.create_tenant("Pharmacy A")
        for length in ("-1", "abc", str(server_max() + 1)):
            status, _, out = self.raw("POST", "/v1/labels", None, {"Content-Length": length, "Authorization": "Bearer " + key})
            self.assertEqual(status, 400, length)
            self.assertIn("Bad request", out["error"])
        status, _, _ = self.raw("POST", "/v1/labels", b'{"a": "\\ud800"}', {"Authorization": "Bearer " + key})
        self.assertEqual(status, 400)                              # half a character pair is not text
        status, _, _ = self.raw("POST", "/v1/labels", b"\xff\xfe", {"Authorization": "Bearer " + key})
        self.assertEqual(status, 400)

    def test_a_connection_that_sends_nothing_is_closed(self):
        import socket

        class Impatient(self.server.Handler):
            timeout = 0.4
        httpd = self.server.ThreadingHTTPServer(("127.0.0.1", 0), Impatient)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with socket.create_connection(httpd.server_address, timeout=5) as idle:
                self.assertEqual(idle.recv(100), b"")                    # closed by the server, nothing was sent
            with socket.create_connection(httpd.server_address, timeout=5) as half:
                half.sendall(b"POST /v1/labels HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{\"a\":")
                answer = b"".join(iter(lambda: half.recv(4000), b"")).decode()   # a body that never arrives is a bad request
            self.assertIn(" 400 ", answer.splitlines()[0])
            self.assertIn("did not arrive", answer)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_the_console_answers_only_when_addressed_as_this_machine(self):
        self.assertEqual(self.raw("GET", "/api/config")[0], 200)
        self.assertEqual(self.raw("GET", "/api/config", headers={"Host": "localhost:8011"})[0], 200)
        for host in ("evil.example", "evil.example:8011", "127.0.0.1.evil.example", ""):
            self.assertEqual(self.raw("GET", "/api/config", headers={"Host": host})[0], 403, host)   # DNS rebinding
        self.assertEqual(self.raw("GET", "/", headers={"Host": "evil.example"})[0], 403)

    def test_console_actions_from_another_site_are_refused(self):
        body = {"case_id": "x", "action": "retranslate", "pharmacist": "A"}
        me = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.assertEqual(self.post("/api/signoff", body, Origin=me)[0], 404)             # our own page: let through
        self.assertEqual(self.post("/api/signoff", body)[0], 404)                        # a script on this machine
        self.assertEqual(self.post("/api/signoff", body, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/api/signoff", body, Sec_Fetch_Site="cross-site")[0], 403)
        self.assertEqual(self.post("/api/signoff", body, Sec_Fetch_Site="same-origin", Origin=me)[0], 404)
        # A form on another site can only send these content types, and none of them is accepted.
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            status, _, _ = self.raw("POST", "/api/signoff", json.dumps(body).encode(), {"Content-Type": ctype})
            self.assertEqual(status, 403, ctype)
        status, _, _ = self.raw("POST", "/api/check", json.dumps({"rx_id": "RX-1001", "lang": "es"}).encode(),
                                {"Content-Type": "text/plain"})
        self.assertEqual(status, 403)                                                    # and no model call was started

    def test_the_console_token_is_moved_out_of_the_address_into_a_cookie(self):
        old = self.server._bound_host
        self.server._bound_host, os.environ["ONCE_CONSOLE_TOKEN"] = "0.0.0.0", "tok123"
        try:
            status, headers, _ = self.raw("GET", "/?token=tok123")
            self.assertEqual((status, headers["Location"]), (303, "/"))
            self.assertIn("once_console=tok123", headers["Set-Cookie"])
            self.assertIn("HttpOnly", headers["Set-Cookie"])
            status, headers, page = self.raw("GET", "/", headers={"Cookie": "once_console=tok123"})
            self.assertEqual(status, 200)
            self.assertIn("<title>once", page)
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertEqual(self.raw("GET", "/", headers={"Cookie": "once_console=wrong"})[0], 403)
            self.assertEqual(self.raw("GET", "/?token=n%C3%A9")[0], 403)                      # odd text is a wrong token, not a crash
        finally:
            os.environ.pop("ONCE_CONSOLE_TOKEN", None)
            self.server._bound_host = old

    def test_an_error_can_be_planted_only_on_a_label_the_gate_released(self):
        ask = {"rx_id": "RX-1001", "lang": "es"}
        first = self.events(dict(ask, attack="dose_x10"))
        self.assertEqual([e["event"] for e in first], ["error"])
        self.assertIn("released", first[0]["data"]["error"])
        self.assertTrue(first[0]["data"]["nothing_released"])        # the page then stops offering to plant

        Fakes(read=dict(READ, per="day")).install()                 # the gate holds the label the writer produced
        held = self.events(ask)
        self.assertEqual(held[-1]["data"]["verdict"], "HOLD")
        self.assertEqual([e["event"] for e in self.events(dict(ask, attack="dose_x10"))], ["error"])

        Fakes().install()
        released = self.events(dict(ask, use_library=False))
        self.assertEqual(released[-1]["data"]["verdict"], "RELEASE")
        planted = self.events(dict(ask, attack="dose_x10"))
        self.assertEqual([e["event"] for e in planted], ["source", "label", "attack", "lock", "reader", "verdict"])
        self.assertEqual(planted[-1]["data"]["verdict"], "HOLD")
        self.assertIn("30 tabletas", planted[2]["data"]["label"]["directions"])
        # The planted label is held and waits for a pharmacist like any other.
        _, _, review = self.raw("GET", "/api/review")
        self.assertEqual(len(review["queue"]), 2)
        self.assertTrue(all(q["case_id"].startswith("lbl_") and q["reasons"] for q in review["queue"]))

    def test_odd_console_input_is_a_bad_request_not_a_crash(self):
        for body in ({"rx_id": ["RX-1001"], "lang": "es"}, {"rx_id": "RX-1001", "lang": {"a": 1}},
                     {"rx_id": "RX-1001", "lang": "es", "attack": ["dose_x10"]}, {"rx_id": None}):
            self.assertEqual(self.post("/api/check", body)[0], 400, body)
        self.assertEqual(self.post("/api/library/approve", {"reviewer": ["x"], "facts_hash": 1, "lang": None})[0], 400)
        self.assertEqual(self.post("/api/library/approve", {"reviewer": "R", "facts_hash": ["x"], "lang": {}})[0], 404)

    def test_sign_off_from_the_console_and_from_the_api(self):
        Fakes(read=dict(READ, per="day")).install()
        _, key = store.create_tenant("Pharmacy A")
        _, other = store.create_tenant("Pharmacy B")
        _, _, out = self.post("/v1/labels", {"rx_ref": "rx-1", "lang": "es", "facts": MTX, "rewrite": False}, key)
        path = f"/v1/labels/{out['id']}/signoff"
        ask = {"pharmacist": "A. Rahman, RPh 12345", "action": "english_and_interpreter"}
        self.assertEqual(self.post(path, ask)[0], 401)
        self.assertEqual(self.post(path, ask, other)[0], 404)
        self.assertEqual(self.post(path, dict(ask, action="release"), key)[0], 403)
        self.assertEqual(self.post(path, dict(ask, pharmacist=" "), key)[0], 400)
        _, _, waiting = self.raw("GET", "/v1/labels?waiting=true", headers={"Authorization": "Bearer " + key})
        self.assertEqual([x["id"] for x in waiting["labels"]], [out["id"]])
        status, _, done = self.post(path, ask, key)
        self.assertEqual((status, done["signoff"]["pharmacist"]), (200, "A. Rahman, RPh 12345"))
        self.assertEqual(self.post(path, ask, key)[0], 404)
        _, _, got = self.raw("GET", f"/v1/labels/{out['id']}", headers={"Authorization": "Bearer " + key})
        self.assertEqual((got["verdict"], got["label"], got["signoff"]["action"]), ("HOLD", None, "english_and_interpreter"))
        self.assertIn("English", got["fallback"])
        _, _, waiting = self.raw("GET", "/v1/labels?waiting=true", headers={"Authorization": "Bearer " + key})
        self.assertEqual(waiting["labels"], [])

    def test_labels_can_be_listed_in_pages_without_their_text(self):
        Fakes().install()
        _, key = store.create_tenant("Pharmacy A")
        auth = {"Authorization": "Bearer " + key}
        ids = [self.post("/v1/labels", {"rx_ref": f"rx-{n}", "lang": "es", "facts": MTX}, key)[2]["id"] for n in range(3)]
        _, _, page = self.raw("GET", "/v1/labels?limit=2", headers=auth)
        self.assertEqual(([x["id"] for x in page["labels"]], page["next_before"]), (ids[:0:-1], ids[1]))
        _, _, rest = self.raw("GET", f"/v1/labels?limit=2&before={ids[1]}", headers=auth)
        self.assertEqual(([x["id"] for x in rest["labels"]], rest["next_before"]), ([ids[0]], None))
        self.assertNotIn("label", page["labels"][0])
        self.assertNotIn(GOOD["directions"], json.dumps(page, ensure_ascii=False))
        self.assertEqual(self.raw("GET", "/v1/labels?verdict=HOLD", headers=auth)[2]["labels"], [])
        self.assertEqual(self.raw("GET", "/v1/labels?verdict=MAYBE", headers=auth)[0], 400)
        self.assertEqual(self.raw("GET", "/v1/labels?limit=many", headers=auth)[0], 400)
        self.assertEqual(self.raw("GET", "/v1/labels")[0], 401)

    def test_a_request_repeated_with_its_key_gets_the_first_answer_and_no_second_label(self):
        fakes = Fakes().install()
        _, key = store.create_tenant("Pharmacy A")
        ask = {"rx_ref": "rx-1", "lang": "es", "facts": MTX, "use_library": False}
        status, headers, first = self.post("/v1/labels", ask, key, Idempotency_Key="order-778")
        self.assertEqual((status, first["verdict"]), (200, "RELEASE"))
        self.assertNotIn("Idempotent-Replay", headers)
        status, headers, again = self.post("/v1/labels", ask, key, Idempotency_Key="order-778")
        self.assertEqual((status, again["id"], headers["Idempotent-Replay"]), (200, first["id"], "true"))
        self.assertEqual(again["receipt"], first["receipt"])
        self.assertEqual((fakes.writes, store.usage(store.tenant_for_key(key)["id"])[0]["labels"]), (1, 1))
        status, _, clash = self.post("/v1/labels", dict(ask, lang="bn"), key, Idempotency_Key="order-778")
        self.assertEqual(status, 409)
        self.assertEqual(self.post("/v1/verify", dict(ask, label=GOOD), key, Idempotency_Key="order-778")[0], 409)
        self.assertEqual(self.post("/v1/labels", ask, key, Idempotency_Key="has space")[0], 400)
        self.assertEqual(self.post("/v1/labels", ask, key, Idempotency_Key="x" * 201)[0], 400)
        # Without a key every request is a new one.
        self.assertNotEqual(self.post("/v1/labels", ask, key)[2]["id"], first["id"])

    def test_a_refusal_is_remembered_and_an_outage_is_not(self):
        _, key = store.create_tenant("Pharmacy A")
        bad = {"rx_ref": "rx-1", "lang": "es", "facts": dict(MTX, taper="x")}
        self.assertEqual(self.post("/v1/labels", bad, key, Idempotency_Key="k-refused")[0], 422)
        status, headers, _ = self.post("/v1/labels", bad, key, Idempotency_Key="k-refused")
        self.assertEqual((status, headers.get("Idempotent-Replay")), (422, "true"))

        def down(rx, lang, held=None, objections=None):
            raise llm.LLMError("writer down")
        pipeline.translate = down
        ask = {"rx_ref": "rx-2", "lang": "es", "facts": MTX}
        self.assertEqual(self.post("/v1/labels", ask, key, Idempotency_Key="k-outage")[0], 503)
        Fakes().install()                                           # the model is back: the same key now runs
        status, headers, out = self.post("/v1/labels", ask, key, Idempotency_Key="k-outage")
        self.assertEqual((status, out["verdict"], headers.get("Idempotent-Replay")), (200, "RELEASE", None))

    def test_requests_per_key_are_limited_and_say_when_to_come_back(self):
        _, key = store.create_tenant("Pharmacy A")
        _, other = store.create_tenant("Pharmacy B")
        auth = {"Authorization": "Bearer " + key}
        os.environ["ONCE_RATE_PER_MIN"] = "3"
        try:
            self.assertEqual([self.raw("GET", "/v1/usage", headers=auth)[0] for _ in range(4)], [200, 200, 200, 429])
            status, headers, out = self.raw("GET", "/v1/usage", headers=auth)
            self.assertEqual(status, 429)
            self.assertTrue(1 <= int(headers["Retry-After"]) <= 61)
            self.assertEqual(self.raw("GET", "/v1/usage", headers={"Authorization": "Bearer " + other})[0], 200)   # per key
            self.assertEqual(self.raw("GET", "/healthz")[0], 200)
            os.environ["ONCE_RATE_PER_MIN"] = "0"                     # switched off
            self.assertEqual(self.raw("GET", "/v1/usage", headers=auth)[0], 200)
        finally:
            os.environ.pop("ONCE_RATE_PER_MIN", None)

    def test_a_revoked_or_replaced_key_is_refused(self):
        tenant_id, key = store.create_tenant("Pharmacy A")
        self.assertEqual(self.raw("GET", "/v1/usage", headers={"Authorization": "Bearer " + key})[0], 200)
        new = store.rotate_key(tenant_id)
        status, headers, _ = self.raw("GET", "/v1/usage", headers={"Authorization": "Bearer " + key})
        self.assertEqual((status, headers["WWW-Authenticate"]), (401, "Bearer"))
        self.assertEqual(self.raw("GET", "/v1/usage", headers={"Authorization": "Bearer " + new})[0], 200)
        store.revoke_tenant(tenant_id)
        self.assertEqual(self.raw("GET", "/v1/usage", headers={"Authorization": "Bearer " + new})[0], 401)

    def test_what_the_api_refuses_before_any_model_is_called(self):
        fakes = Fakes().install()
        _, key = store.create_tenant("Pharmacy A")
        ask = {"rx_ref": "rx-1", "lang": "es", "facts": MTX}
        status, _, out = self.post("/v1/labels", dict(ask, rx_ref="Maria Garcia"), key)
        self.assertEqual((status, out["verdict"], out["label"]), (422, "REFUSED", None))
        self.assertEqual(self.post("/v1/labels", dict(ask, rewrite="false"), key)[0], 400)      # "false" is not false
        self.assertEqual(self.post("/v1/labels", dict(ask, use_library=0), key)[0], 400)
        self.assertEqual(self.post("/v1/labels", dict(ask, lang=["es"]), key)[0], 422)
        self.assertEqual(self.post("/v1/labels", dict(ask, facts=dict(MTX, verb="Inject")), key)[0], 422)
        self.assertEqual(self.post("/v1/labels", dict(ask, facts=dict(MTX, warnings=[["x"]])), key)[0], 422)
        self.assertEqual(self.post("/v1/verify", dict(ask, label=dict(GOOD, note="x")), key)[0], 422)
        self.assertEqual(self.post("/v1/nothing", ask, key)[0], 404)
        self.assertEqual((fakes.writes, fakes.reads), (0, 0))

    def test_the_proof_is_public_and_says_whether_it_describes_the_running_gate(self):
        status, _, out = self.raw("GET", "/v1/proof")
        self.assertEqual((status, out["config_id"]), (200, pipeline.config_id()))
        for name, report in out["reports"].items():
            self.assertIsInstance(report["same_configuration_as_this_service"], bool, name)
            self.assertEqual(report["held"] + report["got_through"], report["planted_errors"], name)
            self.assertEqual(report["same_configuration_as_this_service"], report["config_id"] == pipeline.config_id())
        self.assertNotIn("cases", json.dumps(out))
        self.assertIn("/v1/proof", self.raw("GET", "/v1/openapi.json")[2]["paths"])

    def test_the_vocabulary_says_what_goes_together(self):
        _, key = store.create_tenant("Pharmacy A")
        _, _, vocab = self.raw("GET", "/v1/vocabulary", headers={"Authorization": "Bearer " + key})
        self.assertEqual(vocab["fits"], service.FITS)
        for route in gate.ROUTES:
            self.assertIn(route, vocab["fits"])

    def test_every_step_of_the_presenter_script_can_be_run(self):
        _, _, cfg = self.raw("GET", "/api/config")
        steps = cfg["stage"]
        self.assertEqual(steps[-1]["do"], "proof")
        for step in steps[:-1]:
            rx = pipeline.RX[step["rx"]]
            self.assertIn(step["lang"], gate.LANGUAGES)
            if step["do"] != "check":
                self.assertTrue(pipeline.applicable(step["do"], rx, step["lang"]), step)
                self.assertIn(step["do"], next(r for r in cfg["prescriptions"] if r["id"] == rx["id"])["attacks"][step["lang"]])
        planted = [i for i, st in enumerate(steps) if st["do"] not in ("check", "proof")]
        first = planted[0]
        # Before the first planted error, the same prescription and language was written and released.
        self.assertTrue(any(st["do"] == "check" and (st["rx"], st["lang"]) == (steps[first]["rx"], steps[first]["lang"])
                            for st in steps[:first]))

    def test_every_documented_path_exists_and_every_path_is_documented(self):
        paths = self.raw("GET", "/v1/openapi.json")[2]["paths"]
        self.assertEqual(set(paths), {"/v1/labels", "/v1/verify", "/v1/labels/{id}", "/v1/labels/{id}/signoff", "/v1/usage",
                                      "/v1/vocabulary", "/v1/receipts/verify", "/v1/proof", "/healthz"})
        self.assertEqual(set(paths["/v1/labels"]), {"post", "get"})
        for code in ("401", "409", "422", "429", "503"):
            self.assertIn(code, paths["/v1/labels"]["post"]["responses"])


def server_max():
    import server
    return server.MAX_BODY


if __name__ == "__main__":
    unittest.main()

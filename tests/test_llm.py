"""The API path, exercised against a stand-in for the Anthropic API. No network, no key.

This is the path used at the event, so the request the SDK really sends and the way every kind of answer is
handled are checked here instead of being discovered on stage.
"""
import contextlib
import io
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["ONCE_MODE"] = "replay"

import anthropic  # noqa: E402
try:   # the SDK's own HTTP library, under whichever name this SDK version ships it
    import httpx2 as httpx  # noqa: E402
except ImportError:
    import httpx  # noqa: E402

import llm  # noqa: E402
import pipeline  # noqa: E402

ANSWER = {"directions": "Tome 3 tabletas por la boca 1 vez a la semana.", "warnings": []}


def message(text=json.dumps(ANSWER), stop="end_turn", model="claude-opus-5-5"):
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}], "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 80}}


def error(status, kind, text):
    return httpx.Response(status, json={"type": "error", "error": {"type": kind, "message": text}})


class ApiPath(unittest.TestCase):
    def setUp(self):
        self._saved = (llm._client, llm._fallbacks_ok, llm._quota_until, llm._down_until, dict(os.environ))
        self.requests = []
        llm._fallbacks_ok, llm._quota_until, llm._down_until = True, 0.0, 0.0
        os.environ["ONCE_RETRIES"] = "0"          # no waiting between retries in these tests
        for name in ("ONCE_TIMEOUT_S", "ONCE_BREAKER_S"):
            os.environ.pop(name, None)

    def tearDown(self):
        llm._client, llm._fallbacks_ok, llm._quota_until, llm._down_until, env = self._saved
        os.environ.clear()
        os.environ.update(env)

    def serve(self, *answers):
        """Each request gets the next answer; the last one repeats."""
        queue = list(answers)

        def handler(request):
            self.requests.append({"path": request.url.path, "beta": request.headers.get("anthropic-beta"),
                                  "body": json.loads(request.content), "timeout": request.extensions.get("timeout")})
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
        # The client's own retry count is deliberately high: the tests show that this code decides, not the client.
        llm._client = anthropic.Anthropic(api_key="sk-ant-not-a-real-key", max_retries=5,
                                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    def ask(self, model="claude-opus-5-5", role="translator"):
        return llm._api("system text", "user text", pipeline.LABEL_SCHEMA, model, "low", *llm.limits(role))

    def test_the_request_asks_for_a_structured_answer_with_the_refusal_fallback(self):
        self.serve(message())
        data, served_by, usage = self.ask()
        self.assertEqual(data, ANSWER)
        self.assertEqual((served_by, usage), ("claude-opus-5-5", {"tokens_in": 1200, "tokens_out": 80}))
        sent = self.requests[0]
        self.assertEqual(sent["path"], "/v1/messages")
        body = sent["body"]
        self.assertEqual(body["model"], "claude-opus-5-5")
        self.assertEqual(body["system"], "system text")
        self.assertEqual(body["messages"], [{"role": "user", "content": "user text"}])
        self.assertEqual(body["output_config"], {"effort": "low", "format": {"type": "json_schema",
                                                                             "schema": pipeline.LABEL_SCHEMA}})
        self.assertEqual(body["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", sent["beta"])
        self.assertNotIn("thinking", body)       # this model thinks by itself; a budget would be a 400
        self.assertNotIn("temperature", body)

    def test_an_account_without_the_fallback_still_works(self):
        self.serve(error(400, "invalid_request_error", "fallbacks: Extra inputs are not permitted"), message())
        data, _, _ = self.ask()
        self.assertEqual(data, ANSWER)
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("fallbacks", self.requests[1]["body"])
        self.assertFalse(llm._fallbacks_ok)
        self.ask()                                # and it does not try the fallback again
        self.assertNotIn("fallbacks", self.requests[2]["body"])

    def test_a_key_not_allowed_the_fallback_still_works(self):
        self.serve(error(403, "permission_error", "This beta is not available to your organization"), message())
        data, _, _ = self.ask()
        self.assertEqual((data, len(self.requests)), (ANSWER, 2))
        self.assertNotIn("fallbacks", self.requests[1]["body"])

    def test_when_the_fallback_was_not_the_problem_the_real_error_is_reported(self):
        self.serve(error(404, "not_found_error", "model: claude-opus-5-5"))
        with self.assertRaises(llm.LLMError) as caught:
            self.ask()
        self.assertIn("API error 404", str(caught.exception))
        self.assertIn("model: claude-opus-5-5", str(caught.exception))
        self.assertEqual(len(self.requests), 2)       # once with the fallback, once plainly

    def test_a_rejected_key_is_not_tried_twice(self):
        self.serve(error(401, "authentication_error", "invalid x-api-key"))
        with self.assertRaises(llm.LLMError) as caught:
            self.ask()
        self.assertIn(".env", str(caught.exception))
        self.assertEqual(len(self.requests), 1)

    def test_a_model_without_the_fallback_is_called_plainly(self):
        self.serve(message(model="claude-haiku-5-5"))
        self.ask("claude-haiku-5-5")
        self.assertNotIn("fallbacks", self.requests[0]["body"])
        self.assertIn("output_config", self.requests[0]["body"])

    def test_a_refusal_a_cut_off_answer_and_broken_json_are_all_failures(self):
        for answer, words in ((message(stop="refusal"), "declined"), (message(stop="max_tokens"), "cut off"),
                              (message(text="not json"), "valid JSON"), (dict(message(), content=[]), "empty")):
            self.serve(answer)
            with self.assertRaises(llm.LLMError) as caught:
                self.ask()
            self.assertIn(words, str(caught.exception))

    def test_a_bad_key_says_so(self):
        self.serve(error(401, "authentication_error", "invalid x-api-key"))
        with self.assertRaises(llm.LLMError) as caught:
            self.ask("claude-haiku-5-5")
        self.assertIn(".env", str(caught.exception))

    def test_running_out_of_credit_trips_the_breaker(self):
        self.serve(error(400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."))
        with self.assertRaises(llm.QuotaError):
            self.ask("claude-haiku-5-5")
        self.assertTrue(llm.quota_blocked())

    def test_an_overloaded_api_is_an_ordinary_failure_not_a_quota_stop(self):
        self.serve(error(529, "overloaded_error", "Overloaded"))
        with self.assertRaises(llm.LLMError) as caught:
            self.ask("claude-haiku-5-5")
        self.assertNotIsInstance(caught.exception, llm.QuotaError)
        self.assertFalse(llm.quota_blocked())
        self.assertEqual(len(self.requests), 1)   # ONCE_RETRIES=0 was obeyed, not the client's own 5

    def test_on_stage_a_call_waits_seconds_not_minutes(self):
        self.assertEqual(llm.limits("reader"), (30.0, 0))
        self.serve(message())
        self.ask()
        waits = self.requests[0]["timeout"]
        self.assertEqual(waits["connect"], 5.0)
        self.assertAlmostEqual(waits["read"], 30.0, delta=0.5)

    def test_the_red_team_and_the_proof_run_are_given_longer(self):
        self.assertEqual(llm.limits("redteam:red_team_a")[0], 240.0)
        os.environ.update(ONCE_TIMEOUT_S="120", ONCE_RETRIES="4")
        self.assertEqual(llm.limits("reader"), (120.0, 4))
        self.serve(message())
        self.ask()
        self.assertAlmostEqual(self.requests[0]["timeout"]["read"], 120.0, delta=0.5)

    def test_a_timeout_is_never_waited_for_twice(self):
        os.environ["ONCE_RETRIES"] = "4"
        self.serve(httpx.ReadTimeout("timed out"))
        with self.assertRaises(llm.Unreachable) as caught:
            self.ask()
        self.assertIn("did not answer in time", str(caught.exception))
        self.assertEqual(len(self.requests), 1)

    def test_a_quick_failure_is_retried_once_by_default(self):
        del os.environ["ONCE_RETRIES"]
        self.assertEqual(llm.limits("translator"), (30.0, 1))
        self.serve(error(529, "overloaded_error", "Overloaded"), message())
        with mock.patch("time.sleep") as pause:
            data, _, _ = self.ask()
        self.assertEqual((data, len(self.requests)), (ANSWER, 2))
        pause.assert_called_once_with(0.5)

    def test_a_dropped_connection_is_retried_and_then_reported_as_unreachable(self):
        os.environ["ONCE_RETRIES"] = "2"
        self.serve(httpx.ConnectError("connection refused"))
        with mock.patch("time.sleep"), self.assertRaises(llm.Unreachable) as caught:
            self.ask()
        self.assertIn("network error", str(caught.exception))
        self.assertEqual(len(self.requests), 3)

    def test_the_wait_the_server_asks_for_is_used(self):
        os.environ["ONCE_RETRIES"] = "1"
        limited = httpx.Response(429, headers={"retry-after": "2"},
                                 json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}})
        self.serve(limited, message())
        with mock.patch("time.sleep") as pause:
            self.ask()
        pause.assert_called_once_with(2.0)

    def test_retries_stop_when_the_time_allowed_would_run_out(self):
        os.environ.update(ONCE_RETRIES="9", ONCE_TIMEOUT_S="0.3")   # the first pause, 0.5 s, is already too long
        self.serve(error(529, "overloaded_error", "Overloaded"))
        started = time.time()
        with self.assertRaises(llm.LLMError):
            self.ask()
        self.assertEqual(len(self.requests), 1)
        self.assertLess(time.time() - started, 0.3)

    def test_what_cannot_succeed_is_not_retried(self):
        os.environ["ONCE_RETRIES"] = "3"
        self.serve(error(400, "invalid_request_error", "output_config.format.schema: unsupported keyword"))
        with self.assertRaises(llm.LLMError) as caught:
            self.ask("claude-haiku-5-5")
        self.assertIn("API error 400", str(caught.exception))
        self.assertEqual(len(self.requests), 1)


class WholeCallThroughTheApi(unittest.TestCase):
    """llm.call end to end on the API provider: record, then replay with no client at all."""
    def setUp(self):
        import tempfile
        self._saved = (llm._client, llm.CACHE, dict(os.environ), llm._quota_until, llm._fallbacks_ok, llm._down_until)
        self._dir = tempfile.TemporaryDirectory()
        llm.CACHE = Path(self._dir.name)
        llm._quota_until, llm._fallbacks_ok, llm._down_until = 0.0, True, 0.0
        os.environ["ONCE_RETRIES"] = "0"
        os.environ.pop("ONCE_BREAKER_S", None)

    def client(self, handler):
        llm._client = anthropic.Anthropic(api_key="sk-ant-not-a-real-key", max_retries=0,
                                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    def tearDown(self):
        llm._client, llm.CACHE, env, llm._quota_until, llm._fallbacks_ok, llm._down_until = self._saved
        os.environ.clear()
        os.environ.update(env)
        self._dir.cleanup()

    def test_live_answer_is_recorded_priced_and_replayable(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(200, json=message())
        llm._client = anthropic.Anthropic(api_key="sk-ant-not-a-real-key", max_retries=0,
                                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="live")
        data, meta = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual(data, ANSWER)
        self.assertEqual((meta["provider"], meta["replayed"], meta["model"]), ("api", False, "claude-opus-5-5"))
        self.assertAlmostEqual(meta["cost_usd"], (1200 * 4 + 80 * 20) / 1_000_000)
        self.assertEqual(len(list(llm.CACHE.glob("*.json"))), 1)

        os.environ["ONCE_MODE"] = "replay"
        again, meta2 = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual((again, meta2["replayed"], len(calls)), (ANSWER, True, 1))

    def test_a_failed_live_call_falls_back_to_the_recording_for_that_exact_step(self):
        state = {"fail": False}

        def handler(request):
            if state["fail"]:
                return error(500, "api_error", "boom")
            return httpx.Response(200, json=message())
        llm._client = anthropic.Anthropic(api_key="sk-ant-not-a-real-key", max_retries=0,
                                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="live")
        llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        state["fail"] = True
        data, meta = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual((data, meta["replayed"]), (ANSWER, True))
        with self.assertRaises(llm.LLMError):     # no recording for a different question: no answer is invented
            llm.call("translator", "system text", "another user text", pipeline.LABEL_SCHEMA)

    def test_a_recording_is_written_once_and_a_later_live_answer_does_not_replace_it(self):
        other = {"directions": "Tome 3 tabletas por vía oral 1 vez por semana.", "warnings": []}
        answers = [message(), message(text=json.dumps(other))]
        self.client(lambda request: httpx.Response(200, json=answers.pop(0)))
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="live")
        first, _ = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        second, meta = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual((first, second, meta["replayed"]), (ANSWER, other, False))   # the live answer is used now
        os.environ["ONCE_MODE"] = "replay"
        kept, _ = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual(kept, ANSWER)                                                 # the recording is the first
        self.assertEqual(len(list(llm.CACHE.glob("*.json"))), 1)

    def test_after_no_answer_what_is_on_record_is_used_without_waiting_again(self):
        state = {"down": False, "requests": 0}

        def handler(request):
            state["requests"] += 1
            if state["down"]:
                raise httpx.ReadTimeout("timed out")
            return httpx.Response(200, json=message())
        self.client(handler)
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="live")
        llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)      # recorded while all is well
        state["down"] = True
        with self.assertRaises(llm.Unreachable):                                       # the one wait
            llm.call("translator", "system text", "a question never recorded", pipeline.LABEL_SCHEMA)
        self.assertEqual(state["requests"], 2)
        data, meta = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual((data, meta["replayed"]), (ANSWER, True))
        self.assertEqual(state["requests"], 2)                                         # no request, no wait
        llm._down_until = time.time() - 1                                              # the pause is over
        state["down"] = False
        _, meta = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual((meta["replayed"], state["requests"]), (False, 3))

    def test_a_step_with_no_recording_is_always_tried_live(self):
        """Production has no recordings: one request that got no answer must never hold up another label."""
        state = {"down": True, "requests": 0}

        def handler(request):
            state["requests"] += 1
            if state["down"]:
                raise httpx.ConnectError("connection refused")
            return httpx.Response(200, json=message())
        self.client(handler)
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="live")
        with self.assertRaises(llm.Unreachable):
            llm.call("translator", "system text", "label one", pipeline.LABEL_SCHEMA)
        self.assertTrue(time.time() < llm._down_until)                                 # the pause is on
        state["down"] = False
        data, meta = llm.call("translator", "system text", "label two", pipeline.LABEL_SCHEMA)
        self.assertEqual((data, meta["replayed"], state["requests"]), (ANSWER, False, 2))

    def test_an_overloaded_api_does_not_pause_live_calls(self):
        answers = [error(529, "overloaded_error", "Overloaded"), httpx.Response(200, json=message())]
        self.client(lambda request: answers.pop(0))
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="live")
        with self.assertRaises(llm.LLMError):
            llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        data, meta = llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA)
        self.assertEqual((data, meta["replayed"]), (ANSWER, False))

    def test_the_same_question_asked_twice_at_once_is_answered_once(self):
        calls = []

        def handler(request):
            calls.append(1)
            time.sleep(0.15)
            return httpx.Response(200, json=message())
        self.client(handler)
        os.environ.update(ONCE_PROVIDER="api", ONCE_MODE="fill")
        got = []

        def ask():
            got.append(llm.call("translator", "system text", "user text", pipeline.LABEL_SCHEMA))
        threads = [threading.Thread(target=ask) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual([data for data, _ in got], [ANSWER] * 4)
        self.assertEqual(sorted(meta["replayed"] for _, meta in got), [False, True, True, True])


class Smoke(unittest.TestCase):
    """`python app.py smoke` is the first thing run at the event. It must not pass on recordings when the key is bad."""
    def run_smoke(self, **env):
        import app
        saved, argv, state = dict(os.environ), sys.argv, (llm._quota_until, llm._down_until)
        llm._quota_until, llm._down_until = 0.0, 0.0
        os.environ.pop("ONCE_REPLAY_ON_ERROR", None)
        os.environ.update(env)
        sys.argv = ["app.py", "smoke"]
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = app.main()
        finally:
            os.environ.clear()
            os.environ.update(saved)
            sys.argv, (llm._quota_until, llm._down_until) = argv, state
        return code, out.getvalue()

    @staticmethod
    def from_recordings(system, user, schema, model, effort, *limits):
        """A stand-in for a working API: it gives the answer on record for whichever role is asking."""
        for role in ("translator", "reader", "saboteur:frequency_swap"):
            rec = llm._read(llm._key(role, model, system, user, schema, effort))
            if rec:
                return rec["data"], rec["model"], {"tokens_in": rec["tokens_in"], "tokens_out": rec["tokens_out"]}
        raise llm.LLMError("the stand-in has no answer for this question")

    def test_recordings_alone_pass_and_the_last_line_says_no_model_was_called(self):
        code, out = self.run_smoke(ONCE_MODE="replay")
        self.assertEqual(code, 0, out)
        self.assertIn("recorded answers only", out)
        self.assertNotIn("live answers", out)

    def test_a_rejected_key_fails_even_though_a_recording_exists_for_every_step(self):
        refused = llm.LLMError("API key rejected. Check ANTHROPIC_API_KEY in .env")
        with mock.patch.object(llm, "_api", side_effect=refused):
            code, out = self.run_smoke(ONCE_MODE="live", ONCE_PROVIDER="api")
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED: API key rejected", out)
        self.assertNotIn("PASSED", out)

    def test_a_reader_that_does_not_answer_fails_it_too(self):
        def writer_only(system, user, schema, model, effort, *limits):
            if schema is pipeline.READER_SCHEMA:
                raise llm.Unreachable("the API did not answer in time (waited 30 s, 30 s allowed)")
            return Smoke.from_recordings(system, user, schema, model, effort)
        with mock.patch.object(llm, "_api", side_effect=writer_only):
            code, out = self.run_smoke(ONCE_MODE="live", ONCE_PROVIDER="api")
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED: reader: the API did not answer in time", out)

    def test_four_live_answers_are_counted_and_no_recording_is_touched(self):
        before = {f.name: f.stat().st_mtime_ns for f in llm.CACHE.glob("*.json")}
        with mock.patch.object(llm, "_api", side_effect=Smoke.from_recordings):
            code, out = self.run_smoke(ONCE_MODE="live", ONCE_PROVIDER="api")
        self.assertEqual(code, 0, out)
        self.assertIn("SMOKE TEST PASSED: 4 live answers through the API", out)
        self.assertEqual(before, {f.name: f.stat().st_mtime_ns for f in llm.CACHE.glob("*.json")})


if __name__ == "__main__":
    unittest.main()

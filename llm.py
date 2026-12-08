"""Model calls. Two ways to reach Claude, one recording of every answer.

provider "api"  Anthropic SDK with your API key. This is the event path.
provider "cli"  `claude -p` (Claude Code signed in on this machine). For
                rehearsing before the API credits arrive.

Every answer is written to cache/, once: a recording is never replaced by a
later answer to the same question. ONCE_MODE=replay serves only those
recordings, so the demo still runs if the network does not. ONCE_MODE=fill
uses a recording when there is one and calls the model when there is not.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parent
CACHE = ROOT / "cache"
CACHE.mkdir(exist_ok=True)

# Models that accept the server-side refusal fallback (see README).
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5",
                    "claude-opus-5", "claude-sonnet-5-5"}


class LLMError(Exception):
    """Any reason a model call produced no usable answer."""


class QuotaError(LLMError):
    """The account is out of usage or credit. Retrying will not help until it resets."""


class Unreachable(LLMError):
    """The API did not answer: no connection, or no answer inside the time allowed."""


# After a quota error, live calls fail at once for a while instead of queueing up more refusals.
_quota_until = 0.0
_QUOTA_PAUSE_S = 120
_QUOTA_SIGNS = ("hit your", "usage limit", "limit reached", "credit balance", "out of credits", "quota")


def quota_blocked() -> bool:
    return time.time() < _quota_until


# After the API fails to answer, a step that has a recording uses it at once for a while instead of waiting again:
# on stage one stalled call should cost one wait. A step with no recording is always tried live, so in production,
# where there are no recordings, one slow request never holds up another label. ONCE_BREAKER_S=0 turns this off.
_down_until = 0.0


def _breaker_s() -> float:
    return float(os.environ.get("ONCE_BREAKER_S") or 120)


def _raise_if_quota(message: str) -> None:
    global _quota_until
    low = message.lower()
    if any(sign in low for sign in _QUOTA_SIGNS):
        _quota_until = time.time() + _QUOTA_PAUSE_S
        raise QuotaError(message)


def load_env() -> None:
    """Read KEY=value lines from .env so the key never has to be typed on screen."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value and not value.startswith("sk-ant-your"):
            os.environ.setdefault(key.strip(), value)


load_env()


def _has_api_credentials() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def provider() -> str:
    want = os.environ.get("ONCE_PROVIDER", "auto")
    if want != "auto":
        return want
    if _has_api_credentials():
        return "api"
    if shutil.which("claude"):
        return "cli"
    return "none"


def mode() -> str:
    want = os.environ.get("ONCE_MODE", "auto")
    if want != "auto":
        return want
    return "replay" if provider() == "none" else "live"


_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
            "fable": "claude-fable-5-2"}
# USD per million tokens (input, output), list price.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0),
          "claude-haiku-5-5": (0.10, 0.50), "claude-fable-5-2": (8.0, 40.0)}


def model_name(role: str = "") -> str:
    """Canonical model id for a role. The reader can run on a different model than the writer."""
    want = os.environ.get("ONCE_MODEL", "claude-opus-5-5")
    if role == "reader":
        want = os.environ.get("ONCE_READER_MODEL", want)
    return _ALIASES.get(want, want)


def _cli_alias(model: str) -> str:
    return next((a for a, full in _ALIASES.items() if full == model), model)


def cost_usd(model: str, tokens_in: int, tokens_out: int) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((tokens_in * pin + tokens_out * pout) / 1_000_000, 6)


def describe() -> dict:
    info = {"provider": provider(), "mode": mode(), "model": model_name(),
            "reader_model": model_name("reader"), "recordings": len(list(CACHE.glob("*.json")))}
    # An overridden address (a stand-in for rehearsal, a proxy) is named wherever the app says "live".
    if info["provider"] == "api" and os.environ.get("ANTHROPIC_BASE_URL"):
        info["endpoint"] = os.environ["ANTHROPIC_BASE_URL"]
    return info


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------
def _key(role: str, model: str, system: str, user: str, schema: dict, effort: str) -> str:
    """Everything that shapes an answer is in the key, so a recording can never stand in for a different question."""
    blob = json.dumps([role, model, system, user, schema, effort], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


def _read(key: str):
    path = CACHE / f"{key}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _write(key: str, record: dict) -> None:
    tmp = CACHE / f"{key}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1))
    tmp.replace(CACHE / f"{key}.json")


# The same question asked twice at the same moment is answered once: the second caller waits and gets the
# recording. A fixed set of locks, so a long-running server does not grow one per label.
_LOCKS = [threading.Lock() for _ in range(1024)]


def _lock_for(key: str) -> threading.Lock:
    return _LOCKS[int(key[:8], 16) % len(_LOCKS)]


def limits(role: str) -> tuple[float, int]:
    """(seconds allowed for one answer in all, retries of quick failures inside that time). Short by default:
    on stage a stalled network should give way to the recording in seconds. The slowest answer recorded for the
    writer or the reader took 15 seconds. The proof run sets longer limits (see app.py)."""
    slow = role.startswith("redteam")
    return (float(os.environ.get("ONCE_TIMEOUT_S") or (240 if slow else 30)),
            int(os.environ.get("ONCE_RETRIES") or 1))


def _wait_before_retry(error, tries: int) -> float:
    """What the server asked for, when it asked for something reasonable; otherwise 0.5 s, 1 s, 2 s ... up to 8 s."""
    try:
        asked = float(error.response.headers.get("retry-after"))
        if 0 < asked <= 60:
            return asked
    except (AttributeError, TypeError, ValueError):
        pass
    return min(0.5 * 2 ** (tries - 1), 8.0)


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------
_client = None
_client_lock = threading.Lock()
_fallbacks_ok = True


def _api(system: str, user: str, schema: dict, model: str, effort: str,
         timeout_s: float = 30.0, retries: int = 1) -> tuple[dict, str, dict]:
    import anthropic

    global _client
    with _client_lock:
        if _client is None:
            _client = anthropic.Anthropic()
    kwargs = dict(
        model=model,
        max_tokens=8000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort,
                       "format": {"type": "json_schema", "schema": schema}},
    )
    use_fallbacks = model in _FALLBACK_MODELS and os.environ.get("ONCE_FALLBACKS", "1") == "1"

    def attempt(seconds: float):
        global _fallbacks_ok
        # Five seconds to connect, the rest of the time allowed for the answer. Retries are decided below.
        client = _client.with_options(timeout=anthropic.Timeout(seconds, connect=min(5.0, seconds)), max_retries=0)
        if use_fallbacks and _fallbacks_ok:
            try:
                return client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
            except (anthropic.APIStatusError, TypeError) as e:
                # This account, model or SDK does not take the fallback parameter: go without it. The plain call
                # below then gives the real answer, or the real error if the parameter was not the problem.
                if getattr(e, "status_code", 400) not in (400, 403, 404, 422):
                    raise
                _raise_if_quota(str(getattr(e, "message", e)))
                _fallbacks_ok = False
                print(f"[once] refusal fallback not accepted ({getattr(e, 'message', e)}); continuing without it")
        return client.messages.create(**kwargs)

    start = time.time()
    end = start + timeout_s
    tries = 0
    try:
        while True:
            try:
                resp = attempt(max(end - time.time(), 1.0))
                break
            except anthropic.APITimeoutError:
                raise              # never waited for twice
            except (anthropic.APIConnectionError, anthropic.APIStatusError) as e:
                # Retry what the SDK itself would: a failed connection, 408, 409, 429 and any 5xx.
                status = getattr(e, "status_code", None)
                quick = status is None or status in (408, 409, 429) or status >= 500
                if status is not None and e.response.headers.get("x-should-retry") == "false":
                    quick = False
                tries += 1
                wait = _wait_before_retry(e, tries)
                if not quick or tries > retries or time.time() + wait >= end:
                    raise
                time.sleep(wait)
    except anthropic.AuthenticationError as e:
        raise LLMError("API key rejected. Check ANTHROPIC_API_KEY in .env") from e
    except anthropic.RateLimitError as e:
        raise LLMError("rate limited") from e
    except anthropic.APIStatusError as e:
        _raise_if_quota(str(e.message))
        raise LLMError(f"API error {e.status_code}: {e.message}") from e
    except anthropic.APITimeoutError as e:
        raise Unreachable(f"the API did not answer in time (waited {time.time() - start:.0f} s, "
                          f"{timeout_s:.0f} s allowed)") from e
    except anthropic.APIConnectionError as e:
        raise Unreachable("network error reaching the API") from e

    if resp.stop_reason == "refusal":
        raise LLMError("model declined the request")
    if resp.stop_reason == "max_tokens":
        raise LLMError("answer was cut off")
    text = next((b.text for b in resp.content if b.type == "text"), None)
    if not text:
        raise LLMError("empty answer")
    u = resp.usage
    tokens_in = (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0) \
        + (getattr(u, "cache_read_input_tokens", 0) or 0)
    try:
        return json.loads(text), resp.model, {"tokens_in": tokens_in, "tokens_out": u.output_tokens or 0}
    except json.JSONDecodeError as e:
        raise LLMError("answer was not valid JSON") from e


_CLI_CWD = tempfile.mkdtemp(prefix="once-cli-")


def _cli(system: str, user: str, schema: dict, model: str, effort: str) -> tuple[dict, str, dict]:
    cmd = ["claude", "-p", "--model", _cli_alias(model), "--tools", "", "--strict-mcp-config",
           "--no-session-persistence", "--system-prompt", system, "--output-format", "json",
           "--json-schema", json.dumps(schema), "--effort", effort]
    try:
        proc = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=180, cwd=_CLI_CWD)
    except subprocess.TimeoutExpired as e:
        raise LLMError("claude CLI timed out") from e
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise LLMError(f"claude CLI gave no JSON: {(proc.stderr or proc.stdout)[:200]}") from e
    if out.get("is_error"):
        _raise_if_quota(str(out.get("result"))[:200])
        raise LLMError(f"claude CLI error: {str(out.get('result'))[:200]}")
    data = out.get("structured_output")
    if not isinstance(data, dict):
        raise LLMError("claude CLI returned no structured answer")
    u = out.get("usage") or {}
    tokens_in = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) \
        + (u.get("cache_read_input_tokens") or 0)
    return data, next(iter(out.get("modelUsage") or {}), model), \
        {"tokens_in": tokens_in, "tokens_out": u.get("output_tokens") or 0}


# --------------------------------------------------------------------------
# One entry point
# --------------------------------------------------------------------------
def _meta(rec: dict, replayed: bool, t0: float) -> dict:
    model = rec.get("model")
    tin, tout = rec.get("tokens_in", 0), rec.get("tokens_out", 0)
    return {"model": model, "provider": rec.get("provider"), "replayed": replayed,
            "ms": int((time.time() - t0) * 1000) if replayed else rec.get("ms", 0),
            "model_ms": rec.get("ms", 0), "tokens_in": tin, "tokens_out": tout,
            "cost_usd": cost_usd(model, tin, tout), "recorded_at": rec.get("recorded_at")}


def call(role: str, system: str, user: str, schema: dict) -> tuple[dict, dict]:
    """Returns (answer, meta). meta says which model answered, what it cost, and whether it was a recording."""
    model = model_name("reader" if role == "reader" else "")
    # The red team gets more thinking than the roles it attacks.
    effort = os.environ.get("ONCE_REDTEAM_EFFORT", "high") if role.startswith("redteam") \
        else os.environ.get("ONCE_EFFORT", "low")
    key = _key(role, model, system, user, schema, effort)
    with _lock_for(key):
        return _answer(role, system, user, schema, model, effort, key)


def _answer(role: str, system: str, user: str, schema: dict, model: str, effort: str, key: str) -> tuple[dict, dict]:
    global _down_until
    t0 = time.time()
    how = mode()
    if how in ("replay", "fill"):
        rec = _read(key)
        if rec is not None:
            return rec["data"], _meta(rec, True, t0)
        if how == "replay":
            raise LLMError("no recording for this step (replay mode)")
    fallback = _read(key) if os.environ.get("ONCE_REPLAY_ON_ERROR", "1") == "1" else None
    try:
        which = provider()
        if time.time() < _quota_until:
            raise QuotaError("usage limit reached a moment ago; not calling the model again yet")
        if which == "api":
            if fallback is not None and time.time() < _down_until:
                return fallback["data"], _meta(fallback, True, t0)      # no second wait for what is on record
            try:
                data, served_by, usage = _api(system, user, schema, model, effort, *limits(role))
            except Unreachable:
                _down_until = time.time() + _breaker_s()
                raise
        elif which == "cli":
            data, served_by, usage = _cli(system, user, schema, model, effort)
        else:
            raise LLMError("no model provider configured")
    except LLMError:
        if fallback is None:
            raise
        return fallback["data"], _meta(fallback, True, t0)
    rec = {"role": role, "model": served_by, "provider": which, "ms": int((time.time() - t0) * 1000),
           "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **usage, "data": data}
    if _read(key) is None:
        # Written once. A live answer to a question already on record is used now but does not replace the
        # recording: the saved proof stays reproducible however often the demo is run live.
        _write(key, rec)
    return data, _meta(rec, False, t0)

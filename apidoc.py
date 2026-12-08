"""OpenAPI description of the /v1 API, built from the same vocabulary the gate uses so the two cannot drift."""
from __future__ import annotations

import gate
import service


def _facts_schema() -> dict:
    fits = "; ".join(f"{route}: {' or '.join(v['dose_unit'])}, {' or '.join(v['verb'])}" for route, v in service.FITS.items())
    return {
        "type": "object",
        "description": ("The dosing facts of one prescription, exactly as the pharmacy system holds them. No drug name, "
                        "no patient: the service never receives either. Give times + per, or every_n + interval_unit. "
                        "A record that contradicts itself is refused, not translated: a unit or verb that does not fit "
                        f"the route ({fits}), with_food together with on_an_empty_stomach, same_day_each_week without a "
                        "weekly schedule, times of day that do not match the number of doses, a schedule that adds up "
                        "to more than max_in_24h."),
        "required": ["dose_unit", "route"],
        "additionalProperties": False,
        "properties": {
            "verb": {"type": "string", "enum": service.VERBS, "default": "Take"},
            "dose_amount": {"type": "number", "minimum": 0.01, "maximum": 1000,
                            "description": "Amount per dose, printed digit for digit and never rounded: at most two "
                                           "decimal places, or three below 1. Omit for a thin layer."},
            "dose_unit": {"type": "string", "enum": gate.DOSE_UNITS},
            "route": {"type": "string", "enum": gate.ROUTES},
            "times": {"type": "integer", "minimum": 1, "maximum": 24},
            "per": {"type": "string", "enum": gate.PERS},
            "every_n": {"type": "integer", "minimum": 1, "maximum": 168},
            "interval_unit": {"type": "string", "enum": gate.INTERVAL_UNITS},
            "as_needed": {"type": "boolean", "default": False},
            "max_in_24h": {"type": "number", "minimum": 0, "maximum": 1000,
                           "description": "Not below one dose. Same decimal places as dose_amount. Not for a thin layer."},
            "duration_days": {"type": "integer", "minimum": 0, "maximum": 366},
            "timing": {"type": "array", "items": {"type": "string", "enum": gate.TIMINGS}, "uniqueItems": True},
            "warnings": {"type": "array", "items": {"type": "string", "enum": gate.WARNINGS}, "uniqueItems": True,
                         "description": "; ".join(f"{k}: {v}" for k, v in gate.WARNING_EN.items())},
        },
    }


def _label_schema() -> dict:
    return {"type": "object", "required": ["directions"], "additionalProperties": False,
            "properties": {"directions": {"type": "string", "maxLength": service.MAX_DIRECTIONS},
                           "warnings": {"type": "array", "maxItems": service.MAX_WARNINGS,
                                        "items": {"type": "string", "maxLength": service.MAX_WARNING}}}}


def _signoff_schema() -> dict:
    return {"type": ["object", "null"], "description": "What a named pharmacist did about a held label. Null until then.",
            "properties": {"pharmacist": {"type": "string"}, "action": {"type": "string", "enum": list(service.SIGNOFF_ACTIONS)},
                           "outcome": {"type": "string"}, "created_at": {"type": "string"}}}


def _verdict_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Label id, lbl_..."},
            "verdict": {"type": "string", "enum": ["RELEASE", "HOLD"]},
            "origin": {"type": "string", "enum": ["once", "library", "external"],
                       "description": "once: written and gated now. library: a label that already passed for identical "
                                      "facts, code checks re-run, no model call unless the gate has changed since it "
                                      "was read. external: a translation you supplied."},
            "lang": {"type": "string", "enum": list(gate.LANGUAGES)},
            "rx_ref": {"type": "string"},
            "english": {"$ref": "#/components/schemas/Label"},
            "label": {"oneOf": [{"$ref": "#/components/schemas/Label"}, {"type": "null"}],
                      "description": "The text to print. Always null when the verdict is HOLD."},
            "fallback": {"type": ["string", "null"], "description": f"Set when nothing may be printed: \"{service.FALLBACK}\""},
            "reasons": {"type": "array", "items": {"type": "string"}, "description": "Why it was held. Empty on RELEASE."},
            "evidence": {"type": "object", "description": "The code checks, the reader's back-translation, and the "
                                                          "field-by-field comparison with the facts you sent."},
            "usage": {"type": "object", "description": "Model calls made for this verdict, their tokens and list-price "
                                                      "cost in USD, and milliseconds. recorded_answers counts steps "
                                                      "answered from a saved recording (demo and replay only): those "
                                                      "are not model calls and carry no cost."},
            "receipt": {"type": "object", "description": "Signed record of this verdict: label hash, facts hash, "
                                                         "configuration id. Check it at /v1/receipts/verify."},
        },
    }


def _error(desc: str, verdict: str) -> dict:
    return {"description": desc, "content": {"application/json": {"schema": {
        "type": "object", "properties": {"error": {"type": "string"}, "verdict": {"type": "string", "enum": [verdict]},
                                         "label": {"type": "null"}, "fallback": {"type": "string"}}}}}}


def spec() -> dict:
    ok = {"description": "Verdict", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Verdict"}}},
          "headers": {"Idempotent-Replay": {"schema": {"type": "string"},
                                            "description": "true when this is the stored answer to an earlier request "
                                                           "with the same Idempotency-Key"}}}
    refused = _error("The directions need something this version does not model, or contradict themselves. "
                     "Nothing was translated.", "REFUSED")
    unavailable = _error("No verdict could be reached. Nothing may be printed in translation.", "UNAVAILABLE")
    unauth = {"description": "Missing, unknown or revoked API key."}
    slow = {"description": "Too many requests for this key in the last minute. Retry-After says when to try again."}
    clash = {"description": "The Idempotency-Key was used for a different request, or its first request is still running."}
    retry_key = {"name": "Idempotency-Key", "in": "header", "required": False,
                 "schema": {"type": "string", "maxLength": 200},
                 "description": ("Send the same key when you repeat a request you got no answer to. For 24 hours the "
                                 "first verdict is returned again: no second label, no second charge. A request that "
                                 "reached no verdict (503) is not remembered and runs again.")}

    def body(props: dict, required: list[str]) -> dict:
        return {"required": True, "content": {"application/json": {"schema": {
            "type": "object", "required": required, "properties": props}}}}

    common = {"lang": {"type": "string", "enum": list(gate.LANGUAGES)},
              "rx_ref": {"type": "string", "pattern": "^" + service._REF_RE.pattern.replace(r"\Z", "$"),
                         "description": "Your own opaque reference: up to 80 letters, digits and . _ : / # + - with no "
                                        "spaces, so that it cannot carry a patient's name."},
              "facts": {"$ref": "#/components/schemas/Facts"}}
    one_id = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
    return {
        "openapi": "3.1.0",
        "info": {"title": "once", "version": "1.1.0",
                 "description": ("Prescription-label directions in the patient's language. A translation is returned for "
                                 "printing only if code finds the same numbers in it and an independent reader, shown the "
                                 "label alone, recovers the same dosing facts. Anything else is held, and a held label is "
                                 "never returned.")},
        "security": [{"key": []}],
        "paths": {
            "/v1/labels": {
                "post": {
                    "summary": "Write the label for these facts and gate it", "parameters": [retry_key],
                    "requestBody": body({**common, "use_library": {"type": "boolean", "default": True},
                                         "rewrite": {"type": "boolean", "default": True,
                                                     "description": "If the gate holds a fresh label, let the writer try "
                                                                    "once more, told why. The second attempt faces the "
                                                                    "same gate."}},
                                        ["lang", "facts"]),
                    "responses": {"200": ok, "401": unauth, "409": clash, "422": refused, "429": slow, "503": unavailable}},
                "get": {
                    "summary": "Verdicts you were given, newest first",
                    "parameters": [
                        {"name": "verdict", "in": "query", "schema": {"type": "string", "enum": ["RELEASE", "HOLD"]}},
                        {"name": "waiting", "in": "query", "schema": {"type": "boolean"},
                         "description": "Only held labels that no pharmacist has signed off yet"},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}},
                        {"name": "before", "in": "query", "schema": {"type": "string"},
                         "description": "Continue after this label id: pass next_before from the previous page"}],
                    "responses": {"200": {"description": "{labels: [...], next_before: id or null}. The list carries no "
                                                         "label text; fetch one label for that."},
                                  "401": unauth, "429": slow}}},
            "/v1/verify": {"post": {
                "summary": "Gate a translation written by something else", "parameters": [retry_key],
                "requestBody": body({**common, "label": {"$ref": "#/components/schemas/Label"}}, ["lang", "facts", "label"]),
                "responses": {"200": ok, "401": unauth, "409": clash, "422": refused, "429": slow, "503": unavailable}}},
            "/v1/labels/{id}": {"get": {
                "summary": "Fetch a verdict you were given earlier, with its sign-off if it was held",
                "parameters": [one_id],
                "responses": {"200": ok, "401": unauth, "404": {"description": "No such label for this key."}}}},
            "/v1/labels/{id}/signoff": {"post": {
                "summary": "Record what a named pharmacist did about a held label",
                "description": "There is no action that releases a held label. One decision per label; it cannot be changed.",
                "parameters": [one_id],
                "requestBody": body({"pharmacist": {"type": "string", "maxLength": 120, "description": "Name and licence number"},
                                     "action": {"type": "string", "enum": list(service.SIGNOFF_ACTIONS),
                                                "description": "; ".join(f"{k}: {v}" for k, v in service.SIGNOFF_ACTIONS.items())}},
                                    ["pharmacist", "action"]),
                "responses": {"200": {"description": "{id, signoff}"}, "400": {"description": "No pharmacist named."},
                              "401": unauth, "403": {"description": "Not one of the allowed actions."},
                              "404": {"description": "Not a held label of yours, or already signed off."}}}},
            "/v1/usage": {"get": {"summary": "Labels, holds, library hits and model cost by month",
                                  "responses": {"200": {"description": "Usage by month"}, "401": unauth}}},
            "/v1/vocabulary": {"get": {"summary": "Every value the facts may take, and which go together",
                                       "responses": {"200": {"description": "Vocabulary"}, "401": unauth}}},
            "/v1/receipts/verify": {"post": {
                "summary": "Check that a receipt was issued by this service and not altered", "security": [],
                "requestBody": body({"receipt": {"type": "object"}}, ["receipt"]),
                "responses": {"200": {"description": "{valid: true|false}"}}}},
            "/v1/proof": {"get": {
                "summary": "The saved proof runs in numbers, and whether they describe the gate that is running now",
                "security": [], "responses": {"200": {"description": "Planted errors held and correct labels released, by report"}}}},
            "/healthz": {"get": {"summary": "Liveness and the configuration id", "security": [],
                                 "responses": {"200": {"description": "ok"}}}},
        },
        "components": {
            "securitySchemes": {"key": {"type": "http", "scheme": "bearer", "description": "Authorization: Bearer once_..."}},
            "schemas": {"Facts": _facts_schema(), "Label": _label_schema(), "Verdict": _verdict_schema(),
                        "Signoff": _signoff_schema()},
        },
    }

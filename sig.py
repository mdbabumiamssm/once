"""Typed directions, read twice before anything is translated.

Pharmacy systems store the directions of a prescription as English text. Before once translates directions typed
at the counter, two readings of that text must agree on every dosing fact:

  1. the code reading: the parser below. It must place every word of the text in a field, or it refuses;
  2. the Claude reading: a separate model call that sees only the text, fills the same fields, and quotes anything
     the fields cannot hold.

Code compares the two readings field by field. A disagreement, a phrase either reading cannot place, or no answer
at all, and the directions are refused: the pharmacist enters the facts from the record, or the patient gets the
English label and an interpreter. Agreed facts then go through the same gate as any other prescription.

The code reading runs first. Text it cannot fully place (a name, a note, a stray word) is refused before any model
call, so nothing typed here reaches a model unless code has accounted for every word of it.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import gate
import llm
import service

MAX_TEXT = 300
ROOT = Path(__file__).parent


class Refused(ValueError):
    """The directions cannot be read exactly. Each reason says why, in words a pharmacist can act on."""

    def __init__(self, reasons):
        self.reasons = [reasons] if isinstance(reasons, str) else list(reasons)
        super().__init__("; ".join(self.reasons))


# --------------------------------------------------------------------------
# Before reading: abbreviations and numbers known to be misread (ISMP List of Error-Prone Abbreviations,
# Symbols, and Dose Designations). Each is refused with what to write instead.
# --------------------------------------------------------------------------
_MISREAD = [
    (r"\bqd\b", "QD is misread as QID (four times a day): write 'daily'"),
    (r"\bqod\b", "QOD is misread as QD or QID: write 'every other day'"),
    (r"\bhs\b", "HS is misread as 'half-strength': write 'at bedtime'"),
    (r"\bqhs\b", "write 'once daily at bedtime' in words"),
    (r"\bsub\s?q\b|\bsc\b|\bsq\b", "SC is misread as SL (under the tongue) and SQ as '5 every': write 'under the skin'"),
    (r"\bper\s+os\b", "'per os' is misread as 'left eye' (OS): write 'by mouth'"),
    (r"\bcc\b", "cc is misread as U (units): write 'mL'"),
    (r"\b\d+(?:\.\d+)?\s?i?u\b", "U is misread as 0 or 4, and IU as IV or 10: write 'units'"),
    (r"\btiw\b", "TIW is misread as three times a day: write 'three times a week'"),
    (r"\bx\s?\d+\s?d(?:ays?)?\b", "'x' before a number of days ('x3d') is misread as a number of doses: write 'for 3 days'"),
]
_NUMBER_TRAPS = [
    (r"\b\d+\.0+\b", "a trailing zero ('1.0') is read as ten times the dose when the point is missed: write '1'"),
    (r"(?<![\d.])\.\d", "a number without a leading zero ('.5') is read as 5: write '0.5'"),
    (r"\b\d{1,3}(?:,\d{3})+\b", "write numbers without a thousands comma"),
    (r"\b\d+\s+\d+/\d+\b", "a mixed fraction ('1 1/2') can be read as '11/2': write '1.5'"),
]
_WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                 "ten": 10, "eleven": 11, "twelve": 12, "fourteen": 14, "twenty": 20, "thirty": 30}
_RANGE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:-|to|or)\s*\d+(?:\.\d+)?\b")

# Phrases that are clear enough to name, and outside what this version models.
_NOT_MODELLED = [
    (r"\b(?:tea|table)spoons?(?:ful)?s?\b|\btsp\b|\btbsp\b|\bspoonfuls?\b",
     "a spoon is not a measure on a label: write the dose in mL"),
    (r"\b\d+(?:\.\d+)?\s?(?:mg|mcg|g|grams?|milligrams?|micrograms?)\b",
     "a dose in mg is the strength, not what to take: write how many tablets, capsules, mL or units"),
    (r"\bpills?\b", "write 'tablet' or 'capsule', not 'pill'"),
    (r"\b(?:drops?|puffs?|sprays?|patch(?:es)?|suppositor(?:y|ies)|inhalations?|sachets?|packets?|vials?|pens?|lozenges?)\b",
     "this dose form is not modelled in this version"),
    (r"\baffected\s+(?:area|part|site)s?\b", "'affected area' does not say skin: write 'to the affected skin'"),
    (r"\b(?:eyes?|ears?|nose|nostrils?|vagina(?:lly)?|rectum|rectally|scalp|lips?|gums?|tongue|throat)\b",
     "a body site other than the affected skin is not modelled in this version"),
    (r"\bat\s+night\b|\bnightly\b", "'at night' can mean bedtime or evening: write 'at bedtime' or 'in the evening'"),
    (r"\b(?:before|after)\s+(?:meals?|food|eating|breakfast|lunch|dinner|supper)\b|\bwith\s+(?:breakfast|lunch|dinner|supper)\b",
     "only 'with food' and 'on an empty stomach' are modelled in this version"),
    (r"\buntil\b", "'until' is not modelled: tick 'Finish all of this medicine' instead, or give the number of days"),
    (r"\bthen\b|\bafter\s+that\b|\bfollowed\s+by\b", "a second step (a taper or a change of dose) is not modelled"),
    (r"\bas\s+directed\b|\bas\s+instructed\b|\buse\s+as\b", "'as directed' gives the patient nothing to follow"),
    (r"\bfor\s+\d+\s+months?\b", "a month is not a fixed number of days: write the days"),
]

# --------------------------------------------------------------------------
# The code reading
# --------------------------------------------------------------------------
_NUM = r"(\d+(?:\.\d+)?)"
_UNIT = r"(tablets?|tabs?|capsules?|caps?|ml|milliliters?|millilitres?|units?)"
_UNIT_OF = {"tab": "tablet", "tablet": "tablet", "cap": "capsule", "capsule": "capsule", "ml": "mL",
            "milliliter": "mL", "millilitre": "mL", "unit": "unit"}
_PER = {"day": "day", "daily": "day", "week": "week", "weekly": "week", "month": "month", "monthly": "month"}
_ROUTES = [(r"\bby\s+mouth\b|\borally\b|\bpo\b", "by_mouth"),
           (r"\bunder\s+the\s+skin\b|\bsubcutaneously\b|\bsubcut\b|\bsubq\b", "under_the_skin"),
           (r"\b(?:to|on|onto)\s+(?:the\s+)?affected\s+skin\b", "on_the_skin")]
_TIMINGS = [(r"\b(?:in\s+the|every|each)\s+morning\b", "in_the_morning"),
            (r"\b(?:in\s+the|every|each)\s+evening\b", "in_the_evening"),
            (r"\bat\s+bed\s?time\b", "at_bedtime"),
            (r"\bwith\s+(?:food|meals|a\s+meal)\b", "with_food"),
            (r"\bon\s+(?:an\s+)?empty\s+stomach\b", "on_an_empty_stomach"),
            (r"\b(?:on\s+)?the\s+same\s+day\s+(?:each|every)\s+week\b", "same_day_each_week")]
_FILLER = {"and", ",", ".", "§"}


def _unit(word: str) -> str:
    w = word.lower().rstrip("s") if word.lower() not in ("ml",) else "ml"
    return _UNIT_OF[w]


def _number(text: str) -> float | int:
    v = float(text)
    return int(v) if v.is_integer() else v


def clean_text(text) -> str:
    if not isinstance(text, str) or not text.strip():
        raise Refused("type the directions, in English")
    text = " ".join(text.split())
    if len(text) > MAX_TEXT:
        raise Refused(f"directions are longer than a label can be ({MAX_TEXT} characters)")
    if re.search(r"[^\x20-\x7E]", text):
        raise Refused("only plain English letters, digits and punctuation are read here")
    return text


def _normalise(text: str) -> str:
    s = text.lower()
    s = re.sub(r"\b((?:[a-z]\.){1,3}[a-z])\.?(?=\W|$)", lambda m: m.group(1).replace(".", ""), s)   # p.o. -> po
    s = re.sub(r"[–—]", "-", s)
    s = re.sub(r"\b(?:one[\s-]half|half\s+an?|1/2)\b", "0.5", s)
    s = re.sub(r"\b(" + "|".join(_WORD_NUMBERS) + r")\b", lambda m: str(_WORD_NUMBERS[m.group(1)]), s)
    s = re.sub(r"\bfor\s+an?\s+(day|week)\b", r"for 1 \1", s)
    s = re.sub(r"[,;:()]", " , ", s)
    s = re.sub(r"\.(?!\d)", " . ", s)
    return " " + " ".join(s.split()) + " "


def _gap(n: str, unit: str, keep_one: bool = False) -> dict:
    """'every 6 hours', 'every 3 days'. Every 1 day is 1 time a day, the way the label says it; a wait of at least
    1 day between doses that are taken only when needed stays a wait."""
    v = float(n)
    if not v.is_integer():
        raise Refused("an interval must be a whole number")
    unit = "hours" if unit.startswith("h") else "days" if unit.startswith("d") else "weeks"
    if v == 1 and unit != "hours" and not keep_one:
        return {"times": 1, "per": unit[:-1]}
    return {"every_n": int(v), "interval_unit": unit}


def _times(word: str, per: str) -> dict:
    n = {"once": 1, "twice": 2}.get(word.split()[0], None)
    if n is None:
        v = float(re.match(r"\d+(?:\.\d+)?", word).group(0))
        if not v.is_integer():
            raise Refused("a number of times must be a whole number")
        n = int(v)
    return {"times": n, "per": _PER[per]}


# Tried in this order. A phrase is blanked once read, so 'once daily' is never read again as 'daily'.
_SCHEDULES = [
    (r"\bevery\s+other\s+(day|week)\b", lambda m: {"every_n": 2, "interval_unit": m.group(1) + "s"}),
    (r"\bevery\s+(\d+(?:\.\d+)?)\s+(hours?|hrs?|days?|weeks?)\b", lambda m: _gap(m.group(1), m.group(2))),
    (r"\bq\s?(\d+)\s?(?:h|hrs?|hours?)\b", lambda m: _gap(m.group(1), "hours")),
    (r"\bevery\s+hour\b", lambda m: {"every_n": 1, "interval_unit": "hours"}),
    (r"\b(?:every|each)\s+(day|week|month)\b", lambda m: {"times": 1, "per": m.group(1)}),
    (r"\b(once|twice|\d+(?:\.\d+)?\s+times?|1\s?x)\s+(?:a|per|each|every)\s+(day|week|month)\b",
     lambda m: _times(m.group(1).replace("1x", "once").replace("1 x", "once"), m.group(2))),
    (r"\b(once|twice|\d+(?:\.\d+)?\s+times)\s+(daily|weekly|monthly)\b", lambda m: _times(m.group(1), m.group(2))),
    (r"\b(daily|weekly|monthly)\b", lambda m: {"times": 1, "per": _PER[m.group(1)]}),
    (r"\b(bid|tid|qid)\b", lambda m: {"times": {"bid": 2, "tid": 3, "qid": 4}[m.group(1)], "per": "day"}),
]


def _say(f: dict) -> str:
    if f.get("times"):
        return f"how often: {f['times']} {'time' if f['times'] == 1 else 'times'} a {f['per']}"
    return f"how often: every {f['every_n']} {f['interval_unit']}"


def parse(text, warnings=()) -> dict:
    """The code reading. Returns {'facts', 'spans'} or raises Refused. Every word must be placed in a field."""
    text = clean_text(text)
    raw = " " + text.lower() + " "
    s = _normalise(text)
    problems = [why for pattern, why in _MISREAD if re.search(pattern, s)]
    problems += [why for pattern, why in _NUMBER_TRAPS if re.search(pattern, raw)]
    if _RANGE.search(s):
        problems.append("a range ('1 to 2', 'every 4 to 6 hours') is not modelled: the label must give one number")
    problems += [why for pattern, why in _NOT_MODELLED if re.search(pattern, s)]
    if problems:
        raise Refused(list(dict.fromkeys(problems)))

    facts: dict = {"timing": [], "warnings": list(warnings)}
    spans: list[list[str]] = []
    state = {"s": s}

    def take(pattern: str, what: str, read, many: bool = False) -> int:
        """Read every match of the pattern, then blank it out so no word is read twice. Returns how many."""
        found = list(re.finditer(pattern, state["s"]))
        if len(found) > 1 and not many:
            problems.append(f"{len(found)} {what}s: a second {what} is not modelled")
        for m in found[: None if many else 1]:
            try:
                spans.append([m.group(0).strip(), read(m)])
            except Refused as e:
                problems.extend(e.reasons)
        state["s"] = re.sub(pattern, " § ", state["s"])
        return len(found)

    def verb(m):
        facts["verb"] = m.group(1).capitalize()
        return "verb: " + facts["verb"]

    def daily_limit(m):
        facts["max_in_24h"] = _number(m.group(1))
        facts["_max_unit"] = _unit(m.group(2)) if m.group(2) else None
        return f"daily maximum: {m.group(1)}"

    def thin_layer(m):
        facts.update(dose_unit="thin_layer", dose_amount=0)
        return "dose: a thin layer"

    def dose(m):
        facts.update(dose_amount=_number(m.group(1)), dose_unit=_unit(m.group(2)))
        return f"dose: {m.group(1)} {facts['dose_unit']}"

    def route(value):
        def read(m):
            if facts.get("route", value) != value:
                problems.append("two routes: say one")
            facts["route"] = value
            return "route: " + gate.ROUTE_EN[value]
        return read

    def timing(value):
        def read(m):
            if value not in facts["timing"]:
                facts["timing"].append(value)
            if re.match(r"(every|each)\s", m.group(0).strip()):
                facts["_daily"] = True          # 'every morning' says once a day, in the morning
            return "when: " + gate.TIMING_EN[value]
        return read

    def schedule(build):
        def read(m):
            got = build(m)
            if any(k in facts for k in ("times", "every_n")):
                problems.append("two schedules: a second schedule is not modelled")
            facts.update(got)
            return _say(got)
        return read

    def as_needed(m):
        facts["as_needed"] = True
        return "only when needed"

    def duration(m):
        n = float(m.group(1))
        if not n.is_integer():
            raise Refused("a duration must be a whole number of days or weeks")
        facts["duration_days"] = int(n) * (7 if m.group(2).startswith("week") else 1)
        return f"for how long: {facts['duration_days']} days"

    if not take(r"^\s(take|give|inject|apply)\b", "verb", verb):
        problems.append("start with Take, Give, Inject or Apply")
    take(rf"\b(?:do\s+not\s+(?:exceed|(?:take|give|use|inject|apply)\s+more\s+than)|"
         rf"not\s+to\s+exceed|no\s+more\s+than|maximum(?:\s+of)?|max(?:\s+of)?)\s+{_NUM}\s*{_UNIT}?\s*"
         rf"(?:in|per|a|each|every)\s+(?:24\s*(?:hours?|hrs?|h)|day)\b", "daily limit", daily_limit)
    take(r"\b(?:a\s+)?thin\s+layer\b", "dose", thin_layer)
    take(rf"\b{_NUM}\s*{_UNIT}\b", "dose", dose)
    if "dose_unit" not in facts:
        problems.append("give the dose as a number of tablets, capsules, mL or units, or 'a thin layer'")
    for pattern, value in _ROUTES:
        take(pattern, "route", route(value))
    if "route" not in facts:
        problems.append("say how it is used: by mouth, under the skin, or to the affected skin")
    take(r"\b(?:only\s+)?(?:as|when|if)\s+needed\b|\bprn\b", "'as needed'", as_needed)
    prn_gap = r"\bwait\s+at\s+least\s+(\d+(?:\.\d+)?)\s+(hours?|days?|weeks?)\s+between\s+doses\b"
    if re.search(prn_gap, state["s"]):
        if facts.get("as_needed"):
            take(prn_gap, "schedule", schedule(lambda m: _gap(m.group(1), m.group(2), keep_one=True)))
        else:
            problems.append("'wait at least ... between doses' is a limit that needs 'as needed'")
    prn_limit = r"\bup\s+to\s+(\d+(?:\.\d+)?\s+times?)\s+(?:a|per|each)\s+(day|week|month)\b"
    if re.search(prn_limit, state["s"]):
        if facts.get("as_needed"):
            take(prn_limit, "schedule", schedule(lambda m: _times(m.group(1), m.group(2))))
        else:
            problems.append("'up to' a number of times is a limit that needs 'as needed'")
    written = sorted((m.start(), i) for i, (pattern, _) in enumerate(_TIMINGS) for m in [re.search(pattern, state["s"])] if m)
    for _, i in written:                                   # in the order they are written
        take(_TIMINGS[i][0], "timing", timing(_TIMINGS[i][1]), many=True)
    for pattern, build in _SCHEDULES:
        take(pattern, "schedule", schedule(build), many=True)
    if "times" not in facts and "every_n" not in facts:
        if facts.pop("_daily", False):
            facts.update(times=1, per="day")
        else:
            problems.append("say how often: for example 'twice daily', 'once a week' or 'every 6 hours'")
    facts.pop("_daily", None)
    take(rf"\bfor\s+{_NUM}\s+(days?|weeks?)\b", "duration", duration)
    m = re.search(r"\bfor\s+([a-z]+(?:\s+[a-z]+)?)", state["s"])
    if m:
        problems.append(f"a reason or a person ('for {m.group(1)}') is not modelled in this version")
        state["s"] = state["s"].replace(m.group(0), " § ")
    left = [w for w in state["s"].split() if w not in _FILLER]
    if left:
        problems.append("these words are not part of any dosing fact this version models: '" + " ".join(left) + "'")
    max_unit = facts.pop("_max_unit", None)
    if max_unit and facts.get("dose_unit") not in (None, max_unit):
        problems.append("the daily limit is in a different unit from the dose")
    if problems:
        raise Refused(list(dict.fromkeys(problems)))
    try:
        checked = service.validate_facts(facts)
    except service.Unsupported as e:
        raise Refused(str(e).split("; ")) from None
    return {"facts": checked, "spans": spans}


# --------------------------------------------------------------------------
# The Claude reading: a separate call that sees only the text
# --------------------------------------------------------------------------
def _defs(table: dict) -> str:
    return "; ".join(f"{k} = '{v}'" for k, v in table.items())


READING_SCHEMA = {
    "type": "object",
    "properties": {
        "verb": {"type": "string", "enum": service.VERBS + ["other"],
                 "description": "The first word of the directions when it is Take, Give, Inject or Apply. other = anything else."},
        "dose_amount": {"type": "number",
                        "description": "The amount for one dose, exactly as written. 0 for a thin layer, or when no amount is written."},
        "dose_unit": {"type": "string", "enum": gate.DOSE_UNITS + ["other", "not_stated"],
                      "description": "tablet; capsule; mL; unit (insulin units); thin_layer (a thin layer of cream or ointment). "
                                     "other = any other measure, such as a teaspoon, mg, a drop or a puff."},
        "route": {"type": "string", "enum": gate.ROUTES + ["other", "not_stated"],
                  "description": "by_mouth = by mouth, orally or PO; under_the_skin = under the skin or subcutaneously; "
                                 "on_the_skin = on or to the affected skin. other = anything else, including 'the affected area'."},
        "times": {"type": "integer",
                  "description": "When the schedule is a number of times per day, week or month ('twice daily', 'once a week', "
                                 "'daily' = 1 per day, 'every day' = 1 per day, 'BID' = 2 per day): that number. 0 when the "
                                 "schedule is 'every N hours', 'every N days' with N above 1, or 'every other day/week'."},
        "per": {"type": "string", "enum": gate.PERS + ["not_stated"],
                "description": "day, week or month, for times. not_stated when times is 0."},
        "every_n": {"type": "integer",
                    "description": "N for 'every N hours' or 'every N days/weeks' with N above 1; 2 for 'every other day/week'; "
                                   "N for 'as needed, wait at least N hours between doses'. 0 otherwise. "
                                   "'Every day' is times 1 per day, not every_n."},
        "interval_unit": {"type": "string", "enum": gate.INTERVAL_UNITS + ["not_stated"],
                          "description": "hours, days or weeks, for every_n. not_stated when every_n is 0."},
        "as_needed": {"type": "boolean", "description": "true only when the directions say as needed, when needed, if needed or PRN."},
        "max_in_24h": {"type": "number",
                       "description": "A written limit on the total amount in 24 hours or in a day, in the dose's own unit. 0 if none."},
        "duration_days": {"type": "integer",
                          "description": "How long to keep going, in days ('for 2 weeks' = 14). 0 if not written."},
        "timing": {"type": "array", "items": {"type": "string", "enum": gate.TIMINGS},
                   "description": "Each of these the directions state, defined by these phrases: " + _defs(gate.TIMING_EN) +
                                  ". 'Daily at bedtime' is times 1 per day with at_bedtime; 'every morning' is times 1 per day with in_the_morning."},
        "cannot_express": {"type": "array", "items": {"type": "string"},
                           "description": "Each phrase of the directions that the fields above cannot hold exactly, quoted from "
                                          "the text: a range ('1 to 2 tablets'), a second step or taper, a reason ('for pain'), "
                                          "a person, a body site other than the affected skin, a spoon or mg measure, 'at night', "
                                          "'before meals', a month, 'as directed', an abbreviation that can be misread, or any "
                                          "word that is not part of the directions. Empty when every word is accounted for."},
    },
    "required": ["verb", "dose_amount", "dose_unit", "route", "times", "per", "every_n", "interval_unit", "as_needed",
                 "max_in_24h", "duration_days", "timing", "cannot_express"],
    "additionalProperties": False,
}

READER_SYSTEM = (
    "You read the directions of one prescription, in English, exactly as a pharmacy system stores them, and record what "
    "they say in the fields provided. You see nothing but the directions. Record only what the words say: never assume a "
    "usual dose, a usual schedule or a missing word. If any phrase cannot be recorded exactly in the fields, quote it in "
    "cannot_express instead of approximating it. Your reading is compared field by field with an independent reading, and "
    "any difference stops the label from being translated, so an honest 'cannot express' is always better than a guess."
)
_FIELDS = ["verb", "dose_amount", "dose_unit", "route", "times", "per", "every_n", "interval_unit", "as_needed",
           "max_in_24h", "duration_days", "timing"]


def reading_config() -> str:
    """Fingerprint of everything that decides whether typed directions are accepted."""
    parts = [hashlib.sha256((ROOT / "sig.py").read_bytes()).hexdigest(), READER_SYSTEM, READING_SCHEMA,
             llm.model_name(), "directions_reader"]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]


def model_reading(text: str) -> tuple[dict, dict]:
    return llm.call("directions_reader", READER_SYSTEM, text, READING_SCHEMA)


# --------------------------------------------------------------------------
# Comparison, by code
# --------------------------------------------------------------------------
ROWS = [("verb", "Verb"), ("dose", "Dose"), ("route", "Route"), ("schedule", "How often"), ("as_needed", "Only as needed"),
        ("max_in_24h", "Daily maximum"), ("duration_days", "For how long"), ("timing", "When / with what")]


def canonical(f: dict) -> dict:
    """One way to write each fact, so two readings that mean the same thing compare equal."""
    f = dict(f)
    # "every 1 day" is "1 time a day". Not when it is taken only as needed: a wait of 1 day between doses is not a schedule.
    if f.get("every_n") == 1 and f.get("interval_unit") in ("days", "weeks") and not f.get("as_needed"):
        f.update(times=1, per=f["interval_unit"][:-1], every_n=0, interval_unit="not_stated")
    if f.get("times"):
        how = f"{f['times']} {'time' if f['times'] == 1 else 'times'} a {f['per']}"
    else:
        how = f"every {f.get('every_n')} {f.get('interval_unit')}"
    unit = f.get("dose_unit")
    dose = "a thin layer" if unit == "thin_layer" else f"{gate._num(f.get('dose_amount') or 0)} {unit}"
    return {"verb": f.get("verb"), "dose": dose, "route": gate.ROUTE_EN.get(f.get("route"), f.get("route")),
            "schedule": how, "as_needed": "yes" if f.get("as_needed") else "no",
            "max_in_24h": gate._num(f["max_in_24h"]) if f.get("max_in_24h") else "none",
            "duration_days": f"{f['duration_days']} days" if f.get("duration_days") else "not limited",
            "timing": ", ".join(gate.TIMING_EN[t] for t in sorted(f.get("timing") or [])) or "none"}


def compare(a: dict, b: dict) -> list[dict]:
    ca, cb = canonical(a), canonical(b)
    return [{"field": k, "name": name, "code": ca[k], "model": cb[k], "ok": ca[k] == cb[k]} for k, name in ROWS]


def read_twice(text, warnings=(), emit=None) -> dict:
    """Both readings and the comparison. Returns {'agreed', 'facts' (when agreed), 'reasons', 'rows'}."""
    emit = emit or (lambda event, data: None)
    warnings = [w for w in (warnings or []) if isinstance(w, str)]
    bad = [w for w in warnings if w not in gate.WARNINGS]
    if bad or len(set(warnings)) != len(warnings):
        raise Refused("warnings must be drawn, without repeats, from: " + ", ".join(gate.WARNINGS))
    try:
        code = parse(text, warnings)
    except Refused as e:
        emit("code", {"ok": False, "reasons": e.reasons})
        return {"agreed": False, "reasons": e.reasons, "rows": [], "stage": "code", "model_called": False}
    emit("code", {"ok": True, "facts": code["facts"], "spans": code["spans"]})
    text = clean_text(text)
    try:
        raw, meta = model_reading(text)
    except llm.LLMError as e:
        why = f"the second reading gave no answer ({e}); with one reading the directions are refused"
        emit("model", {"ok": False, "error": str(e)})
        return {"agreed": False, "reasons": [why], "rows": [], "stage": "model", "model_called": True}
    cannot = [str(x).strip() for x in raw.get("cannot_express") or [] if str(x).strip()]
    reasons = [f"the second reading could not place: '{c}'" for c in cannot]
    other = {k: raw.get(k) for k in _FIELDS}
    if other.get("times"):
        other.update(every_n=0, interval_unit="not_stated")
    elif other.get("every_n"):
        other.update(times=0, per="not_stated")
    try:
        model_facts = service.validate_facts({**other, "warnings": warnings})
    except service.Unsupported as e:
        model_facts = None
        reasons.append("the second reading is not a prescription this version can check: " + str(e))
    emit("model", {"ok": model_facts is not None and not cannot, "facts": other, "cannot_express": cannot, "meta": meta})
    rows = compare(code["facts"], model_facts or {**other})
    reasons += [f"{r['name']}: code read '{r['code']}', the second reading '{r['model']}'" for r in rows if not r["ok"]]
    agreed = not reasons
    emit("compare", {"rows": rows, "agreed": agreed})
    out = {"agreed": agreed, "reasons": reasons, "rows": rows, "stage": "compare", "model_called": True, "meta": meta}
    if agreed:
        out["facts"] = code["facts"]
    return out

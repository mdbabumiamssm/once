"""The gate. Everything in this file is plain code: no model is called here.

A translated label is released only if
  1. NUMBER LOCK  - code finds in the label exactly the numbers of the prescription,
                    in Western digits and written so they cannot be misread; no
                    English left in; no look-alike or hidden characters; as many
                    warnings as the prescription has; and the patient's own
                    writing system and language; and
  2. FACTS MATCH  - the dosing facts a blind reader recovered from the label alone
                    equal the facts in the pharmacy system.
Anything else, including a reader that fails to answer or answers out of shape,
is a HOLD.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation

# --------------------------------------------------------------------------
# Vocabulary shared by the pharmacy record, the English renderer and the reader
# --------------------------------------------------------------------------
DOSE_UNITS = ["tablet", "capsule", "mL", "unit", "thin_layer"]
ROUTES = ["by_mouth", "under_the_skin", "on_the_skin"]
PERS = ["day", "week", "month"]
INTERVAL_UNITS = ["hours", "days", "weeks"]
TIMINGS = ["in_the_morning", "in_the_evening", "at_bedtime", "with_food",
           "on_an_empty_stomach", "same_day_each_week"]
TIMES_OF_DAY = ["in_the_morning", "in_the_evening", "at_bedtime"]
WARNINGS = ["do_not_take_every_day", "avoid_alcohol", "shake_well",
            "keep_refrigerated", "finish_all_medicine", "do_not_double_dose",
            "do_not_crush_or_chew", "may_cause_drowsiness",
            "call_doctor_if_bleeding"]

LANGUAGES = {  # New York City's ten designated citywide languages (Local Law 30)
    "es": {"name": "Spanish", "own": "Español", "latin": True},
    "zh": {"name": "Chinese (Simplified)", "own": "简体中文", "latin": False},
    "ru": {"name": "Russian", "own": "Русский", "latin": False},
    "bn": {"name": "Bengali", "own": "বাংলা", "latin": False},
    "ht": {"name": "Haitian Creole", "own": "Kreyòl ayisyen", "latin": True},
    "ko": {"name": "Korean", "own": "한국어", "latin": False},
    "ar": {"name": "Arabic", "own": "العربية", "latin": False, "rtl": True},
    "ur": {"name": "Urdu", "own": "اردو", "latin": False, "rtl": True},
    "fr": {"name": "French", "own": "Français", "latin": True},
    "pl": {"name": "Polish", "own": "Polski", "latin": True},
}

_ROUTE_EN = {"by_mouth": "by mouth", "under_the_skin": "under the skin",
             "on_the_skin": "on the affected skin"}
_TIMING_EN = {"in_the_morning": "in the morning", "in_the_evening": "in the evening",
              "at_bedtime": "at bedtime", "with_food": "with food",
              "on_an_empty_stomach": "on an empty stomach",
              "same_day_each_week": "on the same day each week"}
_WARNING_EN = {
    "do_not_take_every_day": "Do NOT take this medicine every day.",
    "avoid_alcohol": "Do not drink alcohol for as long as you are using this medicine.",
    "shake_well": "Shake the bottle well before each use.",
    "keep_refrigerated": "Keep this medicine in the refrigerator.",
    "finish_all_medicine": "Finish all of this medicine, even if you feel better.",
    "do_not_double_dose": "If you miss a dose, do not take a double dose.",
    "do_not_crush_or_chew": "Swallow whole. Do not crush or chew.",
    "may_cause_drowsiness": "This medicine may make you sleepy.",
    "call_doctor_if_bleeding": "Call your doctor right away if you have unusual bleeding.",
}

# The same sentences define each value for the blind reader, so the record, the English
# label and the reader can never drift apart on what a value means.
ROUTE_EN, TIMING_EN, WARNING_EN = _ROUTE_EN, _TIMING_EN, _WARNING_EN

FACT_DEFAULTS = {"dose_amount": 0, "dose_unit": "not_stated", "route": "not_stated",
                 "times": 0, "per": "not_stated", "every_n": 0,
                 "interval_unit": "not_stated", "as_needed": False, "max_in_24h": 0,
                 "duration_days": 0, "timing": [], "warnings": [],
                 "extra_statements": []}


def full_facts(facts: dict) -> dict:
    """The pharmacy record with every field present (verb is wording, not a fact)."""
    out = dict(FACT_DEFAULTS)
    out.update({k: v for k, v in facts.items() if k in FACT_DEFAULTS})
    return out


# --------------------------------------------------------------------------
# Numbers are exact: a dose is never rounded on its way to the label
# --------------------------------------------------------------------------
def _dec(x) -> Decimal:
    """The exact value of a number from the record, from a label or from a reader's answer."""
    if isinstance(x, bool) or x is None:
        raise ValueError("not a number")
    try:
        d = x if isinstance(x, Decimal) else Decimal(str(x))
    except InvalidOperation as e:
        raise ValueError(f"not a number: {x!r}") from e
    if not d.is_finite():
        raise ValueError("not a finite number")
    return d


def _num(x) -> str:
    """A number the way a label prints it: plain digits, no exponent, no trailing zero, never rounded."""
    d = _dec(x)
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _plural(word: str, n) -> str:
    return word if _dec(n) == 1 else word + "s"


def _unit_words(unit: str, n) -> str:
    return unit if unit == "mL" else _plural(unit, n)


def _span(n, plural_unit: str) -> str:
    """'6 hours', '1 hour', '14 days', '1 day'."""
    return f"{_num(n)} {plural_unit[:-1] if _dec(n) == 1 else plural_unit}"


# --------------------------------------------------------------------------
# English source text: rendered by code from the record, always with numerals
# --------------------------------------------------------------------------
def render_english(facts: dict) -> dict:
    f = full_facts(facts)
    verb = facts.get("verb", "Take")
    unit = f["dose_unit"]
    dose = "a thin layer" if unit == "thin_layer" else f"{_num(f['dose_amount'])} {_unit_words(unit, f['dose_amount'])}"
    # "As needed" is written so that the number can only be read as a limit, never as a schedule.
    parts = [verb, dose, _ROUTE_EN[f["route"]]]
    tail = ""
    if f["as_needed"] and f["every_n"]:
        parts.append("only when needed")
        tail = f" Wait at least {_span(f['every_n'], f['interval_unit'])} between doses."
    elif f["as_needed"]:
        parts.append(f"only when needed, up to {_num(f['times'])} {_plural('time', f['times'])} a {f['per']}")
    elif f["every_n"]:
        parts.append(f"every {_span(f['every_n'], f['interval_unit'])}")
    else:
        parts.append(f"{_num(f['times'])} {_plural('time', f['times'])} a {f['per']}")
    previous = None
    for t in f["timing"]:
        joined = t in TIMES_OF_DAY and previous in TIMES_OF_DAY      # "in the morning and at bedtime"
        parts.append(("and " if joined else "") + _TIMING_EN[t])
        previous = t
    if f["duration_days"]:
        parts.append(f"for {_span(f['duration_days'], 'days')}")
    directions = " ".join(parts) + "." + tail
    if f["max_in_24h"]:
        if unit == "thin_layer":
            raise ValueError("a thin layer has no daily maximum that can be counted")
        directions += (f" Do not {verb.lower()} more than {_num(f['max_in_24h'])} "
                       f"{_unit_words(unit, f['max_in_24h'])} in 24 hours.")
    return {"directions": directions, "warnings": [_WARNING_EN[w] for w in f["warnings"]]}


def label_text(label: dict) -> str:
    return "\n".join([label["directions"], *label.get("warnings", [])])


# --------------------------------------------------------------------------
# Check 1: NUMBER LOCK
# --------------------------------------------------------------------------
_SEP = ".,\u066b"                                    # decimal point, decimal comma, Arabic decimal separator
_NUM_RE = re.compile(rf"\d+(?:[{_SEP}]\d+)?")
_WORD_RE = re.compile(r"[^\W\d_]+")
_LATIN_RUN_RE = re.compile(r"[A-Za-z]{2,}")
_ALLOWED_LATIN = {"ml", "mg", "mcg"}

# Ways of writing a number that are known to be misread on medicine labels.
_MISREAD = [
    (re.compile(rf"(?<![\d{_SEP}])[1-9]\d{{0,2}}[{_SEP}]\d{{3}}(?!\d)"), "thousands or decimals?"),   # 1,000  1.125
    (re.compile(rf"(?<![\d{_SEP}])\d+[{_SEP}]\d*0(?!\d)"), "trailing zero"),                           # 1.0 reads as 10
    (re.compile(rf"(?<![\d{_SEP}])0\d+"), "leading zero"),                                             # 03
    (re.compile(rf"(?<![\w{_SEP}])[{_SEP}]\d+"), "no digit before the decimal point"),                 # .5 reads as 5
]

# English words that must never survive into a Latin-script label.
# None of these is a word in Spanish, French, Haitian Creole or Polish,
# except "once", which is the Spanish for ELEVEN. Words that do exist in one
# of the four (do, to, one, same, four, dose, capsule, doctor, drink, make...)
# are deliberately absent: the blind reader is the check for those.
_ENGLISH_LEAK = {
    "once", "twice", "take", "daily", "with", "food", "every", "hours", "mouth", "until", "weekly",
    "tablets", "times", "day", "days", "week", "weeks", "skin", "morning", "bedtime", "needed",
    "shake", "well",
    "not", "the", "and", "this", "medicine", "your", "you", "if", "before", "after", "meal", "meals",
    "when", "only", "each", "apply", "inject", "under", "bleeding", "sleepy", "refrigerator", "bottle",
    "miss", "call", "right", "away", "unusual", "finish", "feel", "better", "swallow", "whole", "crush",
    "chew", "keep", "empty", "stomach", "than", "between", "wait", "least", "may", "have", "even", "all",
    "tablet", "units", "layer", "thin", "affected", "evening", "night", "hour", "month", "months",
    "two", "three",
}

# Characters with no place on a label. Text-direction overrides can show "12" as "21";
# a zero-width character can hide a break inside a word or a number.
_HIDDEN = {0x200B: "zero-width space", 0x2060: "word joiner", 0xFEFF: "byte-order mark", 0x00AD: "soft hyphen",
           **{c: "text-direction override" for c in (0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
                                                     0x2066, 0x2067, 0x2068, 0x2069)}}
_DIRECTION_MARKS = {0x200E, 0x200F, 0x061C}          # invisible; between two digits they can show "12" as "21"
_JOINERS = {0x200C, 0x200D}                          # needed inside some Bengali, Arabic and Urdu words, nowhere else
_JOINER_LANGS = {"bn", "ar", "ur"}
# Letters and marks that print as nothing at all.
_INVISIBLE = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x2800, 0x3164, 0xFFA0}
# Marks drawn across the character before them: a struck-out "NO" or a struck-out digit.
_OVERLAY = {0x0334, 0x0335, 0x0336, 0x0337, 0x0338, 0x20D2, 0x20D3, 0x20D8, 0x20D9, 0x20DA, 0x20E5, 0x20E6,
            0x20EA, 0x20EB}
# Letters that pass for a digit when they sit against one: Latin O o l I, Cyrillic О о З з.
_LOOKALIKE_RE = re.compile(r"\d[OolI|\u041e\u043e\u0417\u0437]|[OolI|\u041e\u043e\u0417\u0437]\d")


def numerals(text: str) -> list[str]:
    """Every number in the text, exactly, digits of any script folded to 0-9."""
    out = []
    for m in _NUM_RE.finditer(text):
        tok = "".join(str(unicodedata.digit(c)) if c.isdigit() else "." for c in m.group())
        out.append(Decimal(tok))
    return [_num(d) for d in sorted(out)]


def misread_numbers(text: str) -> list[str]:
    """Numbers written in a way patients are known to misread: 1.0 as 10, .5 as 5, 1,000 as 1."""
    found, taken = [], []
    for pattern, why in _MISREAD:
        for m in pattern.finditer(text):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue                      # already reported under an earlier, more specific rule
            taken.append(m.span())
            found.append(f"'{m.group()}' ({why})")
    return found


def non_western_digits(text: str) -> list[str]:
    """Digits of another script, and numbers written as one special character (½ ² Ⅳ ①)."""
    return sorted({c for c in text if c not in "0123456789"
                   and (c.isdigit() or unicodedata.category(c) in ("No", "Nl"))})


def english_leaks(text: str, lang: str) -> list[str]:
    if LANGUAGES[lang]["latin"]:
        words = {w.lower() for w in _WORD_RE.findall(text)}
        return sorted(words & _ENGLISH_LEAK)
    return sorted({w for w in _LATIN_RUN_RE.findall(text) if w.lower() not in _ALLOWED_LATIN})


def odd_characters(text: str, lang: str | None = None) -> list[str]:
    """Hidden and invisible characters, struck-out characters, and letters posing as digits.
    `text` is one line of a label: a line break inside it is itself a finding."""
    found = []
    for i, ch in enumerate(text):
        o, cat = ord(ch), unicodedata.category(ch)
        if o in _HIDDEN:
            found.append(_HIDDEN[o])
        elif o in _JOINERS:
            around = (text[i - 1] if i else " ", text[i + 1] if i + 1 < len(text) else " ")
            if not (lang in _JOINER_LANGS and all(unicodedata.category(c)[0] in "LM" for c in around)):
                found.append("zero-width joiner")
        elif o in _DIRECTION_MARKS:
            found.append("invisible text-direction mark")
        elif cat == "Cf":
            found.append(f"invisible formatting character U+{o:04X}")
        elif cat in ("Zl", "Zp") or ch in "\n\r\x0b\x0c\x85":
            found.append("line break inside a line")
        elif cat == "Cc":
            found.append(f"control character U+{o:04X}")
        elif cat in ("Co", "Cn", "Cs"):
            found.append(f"character that is not text U+{o:04X}")
        elif o in _INVISIBLE or 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF:
            found.append(f"invisible character U+{o:04X}")
        elif cat == "Me" or o in _OVERLAY:
            found.append("strike-through or enclosing mark")
        elif cat[0] == "M" and i and text[i - 1].isdigit():
            found.append("mark attached to a digit")
    found += [f"letter that looks like a digit in '{m.group()}'" for m in _LOOKALIKE_RE.finditer(text)]
    return list(dict.fromkeys(found))


# ---- the patient's writing system and language
_SCRIPT = {"es": "LATIN", "fr": "LATIN", "ht": "LATIN", "pl": "LATIN", "ru": "CYRILLIC", "zh": "CJK",
           "bn": "BENGALI", "ko": "HANGUL", "ar": "ARABIC", "ur": "ARABIC"}
_SCRIPT_NAME = {"LATIN": "Latin", "CYRILLIC": "Cyrillic", "CJK": "Chinese", "BENGALI": "Bengali", "HANGUL": "Korean",
                "ARABIC": "Arabic", "HIRAGANA": "Japanese", "KATAKANA": "Japanese", "GREEK": "Greek",
                "DEVANAGARI": "Devanagari", "HEBREW": "Hebrew", "THAI": "Thai", "GURMUKHI": "Gurmukhi",
                "FULLWIDTH": "full-width", "HALFWIDTH": "half-width", "MATHEMATICAL": "mathematical"}

# Everyday words that belong to one of the four Latin-script languages and to none of the other three.
_MARKERS = {
    "es": {"el", "por", "con", "vez", "veces", "día", "días", "cada", "este", "esta", "medicamento", "medicina",
           "tome", "del", "más", "sin", "horas", "hora", "durante", "mientras", "una", "todos", "todo", "boca",
           "piel", "cuando", "semana", "dosis", "antes", "después", "hasta", "tableta", "tabletas", "mismo",
           "debajo", "sobre", "aplique", "inyecte", "médico", "noche", "mañana", "comida", "aunque", "entero"},
    "fr": {"par", "fois", "jour", "jours", "ne", "pas", "ce", "cette", "médicament", "prenez", "avec", "chaque",
           "semaine", "et", "vous", "votre", "à", "au", "une", "des", "du", "les", "bouche", "peau", "heures",
           "heure", "sans", "dans", "sous", "tous", "même", "pendant", "avant", "après", "comprimé", "comprimés",
           "pour", "seulement", "besoin", "appliquez", "injectez", "médecin", "matin", "soir", "coucher"},
    "ht": {"pa", "pran", "nan", "jou", "fwa", "grenn", "medikaman", "bouch", "chak", "pandan", "ap", "ak", "lè",
           "yon", "bwè", "alkòl", "dòz", "semèn", "menm", "byen", "sèvi", "kenbe", "dòmi", "ki", "sèlman",
           "bezwen", "èdtan", "plis", "anvan", "apre", "epi", "pou", "doktè", "maten", "aswè", "manje", "mete",
           "anba", "sou", "kouche"},
    "pl": {"nie", "ten", "raz", "razy", "lek", "leku", "przez", "cały", "dobę", "tabletki", "tabletkę", "tabletek",
           "pij", "alkoholu", "czas", "gdy", "dziennie", "jeśli", "tego", "dni", "przed", "tylko", "godzin",
           "więcej", "niż", "się", "od", "pod", "lub", "oraz", "należy", "przyjmuj", "doustnie", "skórę",
           "lekarza", "rano", "wieczorem", "snem", "tygodniu", "dzień", "stosuj"},
}

_URDU_ONLY = set("ٹڈڑںےہھ")                        # letters Urdu writes and neither Arabic nor Persian does
_NOT_ARABIC = _URDU_ONLY | set("پچژگکی")            # letters of Urdu and Persian that Arabic does not use
_RUSSIAN = set("абвгдеёжзийклмнопрстуфхцчшщъыьэюя")

# Traditional Chinese characters that Simplified Chinese does not use, with the Simplified form.
_TRADITIONAL = dict(pair.split(":") for pair in (
    "藥:药 個:个 時:时 醫:医 請:请 這:这 劑:剂 週:周 與:与 應:应 後:后 過:过 搖:摇 勻:匀 顆:颗 錠:锭 單:单 "
    "飯:饭 飲:饮 異:异 聯:联 繫:系 壓:压 雙:双 補:补 覺:觉 轉:转 塗:涂 層:层 處:处 膚:肤 為:为 無:无 來:来 "
    "讓:让 須:须 內:内 從:从 開:开 關:关 頭:头 暈:晕 體:体 溫:温 嚴:严 師:师 說:说 書:书 標:标 籤:签 僅:仅 "
    "達:达 兩:两 錯:错 還:还 沒:没 會:会 對:对 發:发 現:现 療:疗 緊:紧 隨:随 滿:满 種:种 斷:断 續:续 連:连 "
    "貼:贴 膠:胶 兒:儿 歲:岁 數:数 間:间 們:们 麼:么 嗎:吗 裡:里 準:准 備:备 實:实 總:总 記:记 話:话 誤:误 "
    "較:较 錄:录 員:员 圍:围 複:复 復:复 電:电 馬:马 驗:验 項:项 頻:频 額:额 鐘:钟 動:动 寫:写 報:报 審:审 "
    "並:并 經:经 給:给 統:统 狀:状 凍:冻 墊:垫 適:适 當:当 腫:肿 癢:痒 紅:红 熱:热 險:险 傷:伤 損:损 腎:肾 "
    "臟:脏 視:视 聽:听 識:识 產:产 婦:妇 嬰:婴 齡:龄 質:质 變:变 顏:颜 氣:气 濕:湿 潔:洁 淨:净 噴:喷 霧:雾 "
    "餵:喂 藍:蓝 綠:绿 黃:黄 邊:边 遠:远 離:离 兩:两 長:长 門:门 問:问 題:题 見:见 買:买 賣:卖 號:号 碼:码"
).split())


def _script_of(ch: str) -> str:
    name = unicodedata.name(ch, "")
    for key in _SCRIPT_NAME:
        if name.startswith(key):
            return key
    return name.split(" ")[0] or "UNKNOWN"


def _other_scripts(text: str, lang: str) -> list[str]:
    """Letters that do not belong to the writing system of the patient's language."""
    want = _SCRIPT[lang]
    if want != "LATIN":
        # mL, mg and mcg stay in Latin letters; any longer Latin run is reported as English by its own check.
        text = _LATIN_RUN_RE.sub(" ", text)
    return sorted({ch for ch in text if unicodedata.category(ch)[0] == "L" and _script_of(ch) != want})


def _script_words(chars) -> str:
    kinds = sorted({_script_of(c) for c in chars})
    return " and ".join(dict.fromkeys(
        f"{_SCRIPT_NAME.get(k, k.title())} {'characters' if k in ('CJK', 'HIRAGANA', 'KATAKANA') else 'letters'}" for k in kinds))


def language_problems(text: str, lang: str) -> list[str]:
    """Why this text is not in the writing system and language of the patient. Code only: it tells the ten
    supported languages apart, and any of them from a language written in a different script."""
    name, want = LANGUAGES[lang]["name"], _SCRIPT[lang]
    text = unicodedata.normalize("NFC", text)
    letters = [ch for ch in text if unicodedata.category(ch)[0] == "L"]
    own = [ch for ch in letters if _script_of(ch) == want]
    odd = _other_scripts(text, lang)
    if not own:
        if not odd:
            return [f"no {name} text"]
        return [f"written in {_script_words(odd)}, not in {name}"]
    out = []
    if odd:
        out.append(f"mixed with {_script_words(odd)}: {' '.join(odd[:8])}{' …' if len(odd) > 8 else ''}")
    if lang in _MARKERS:
        words = {w.lower() for w in _WORD_RE.findall(text)}
        score = {code: len(words & marks) for code, marks in _MARKERS.items()}
        rival = max((c for c in score if c != lang), key=lambda c: score[c])
        if score[rival] >= max(score[lang], 2):
            out.append(f"reads as {LANGUAGES[rival]['name']}, not {name}")
        elif score[lang] < 2:
            out.append(f"does not read as {name}")
    elif lang == "ar":
        wrong = sorted(set(own) & _NOT_ARABIC)
        if wrong:
            out.append(f"letters Arabic does not use: {' '.join(wrong[:8])} (Urdu or Persian)")
    elif lang == "ur":
        if sum(ch in _URDU_ONLY for ch in own) < 2:
            out.append("no Urdu letters: reads as Arabic or Persian, not Urdu")
    elif lang == "ru":
        wrong = sorted({ch for ch in own if ch.lower() not in _RUSSIAN})
        if wrong:
            out.append(f"letters Russian does not use: {' '.join(wrong[:8])}")
    elif lang == "zh":
        wrong = sorted(set(own) & set(_TRADITIONAL))
        if wrong:
            out.append("Traditional Chinese characters in a Simplified Chinese label: "
                       + " ".join(f"{t} ({_TRADITIONAL[t]})" for t in wrong[:8]))
    return out


def _some(words: list[str], most: int = 6) -> str:
    return ", ".join(words) if len(words) <= most else ", ".join(words[:most]) + f" and {len(words) - most} more"


def number_lock(source: dict, label: dict, lang: str) -> dict:
    """Every code check on the label text. `source` is the English rendered from the pharmacy record."""
    text = label_text(label)
    lines = [label["directions"], *label.get("warnings", [])]
    src, got = numerals(label_text(source)), numerals(text)
    missing = sorted((Counter(src) - Counter(got)).elements(), key=Decimal)
    extra = sorted((Counter(got) - Counter(src)).elements(), key=Decimal)
    unclear = misread_numbers(text)
    foreign = non_western_digits(text)
    leaks = english_leaks(text, lang)

    checks = []
    if missing or extra or unclear:
        bits = []
        if missing:
            bits.append("missing " + ", ".join(missing))
        if extra:
            bits.append("not in the prescription: " + ", ".join(extra))
        if unclear:
            bits.append("written so it can be misread: " + ", ".join(unclear))
        checks.append({"id": "numerals", "name": "Same numbers as the prescription",
                       "ok": False, "detail": "; ".join(bits)})
    else:
        checks.append({"id": "numerals", "name": "Same numbers as the prescription",
                       "ok": True, "detail": ", ".join(src) if src else "no numbers"})
    checks.append({"id": "digits", "name": "Western digits only", "ok": not foreign,
                   "detail": "found " + " ".join(foreign) if foreign else "0-9"})
    if leaks:
        detail = "left in English: " + _some(leaks)
        if lang == "es" and "once" in leaks:
            detail = "'once' is Spanish for ELEVEN" + (
                "; also: " + _some([w for w in leaks if w != "once"]) if len(leaks) > 1 else "")
    else:
        detail = "none"
    checks.append({"id": "english", "name": "No English left in the label",
                   "ok": not leaks, "detail": detail})
    odd = list(dict.fromkeys(x for line in lines for x in odd_characters(line, lang)))
    checks.append({"id": "characters", "name": "No look-alike or hidden characters",
                   "ok": not odd, "detail": "; ".join(odd) if odd else "none"})

    want = len(source.get("warnings", []))
    have = sum(1 for w in label.get("warnings", []) if w.strip())
    if not label["directions"].strip():
        count_detail = "the directions are empty"
    elif want != have:
        count_detail = f"the prescription has {want}, the label has {have}"
    else:
        count_detail = ""
    checks.append({"id": "lines", "name": "Same number of warnings as the prescription",
                   "ok": not count_detail, "detail": count_detail or str(want)})
    wrong = language_problems(text, lang)
    checks.append({"id": "language", "name": "Written in the patient's language",
                   "ok": not wrong, "detail": "; ".join(wrong) if wrong else LANGUAGES[lang]["name"]})
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


# --------------------------------------------------------------------------
# Check 2: FACTS MATCH (reader's facts against the pharmacy record)
# --------------------------------------------------------------------------
_READER_SHAPE = {"back_translation": "text", "dose_amount": "number", "dose_unit": "text", "route": "text",
                 "times": "whole", "per": "text", "every_n": "whole", "interval_unit": "text",
                 "as_needed": "yes/no", "max_in_24h": "number", "duration_days": "whole", "timing": "list",
                 "warnings": "list", "extra_statements": "list"}
_SHAPE_WORDS = {"text": "text", "yes/no": "true or false", "list": "a list of text",
                "number": "a number of zero or more", "whole": "a whole number of zero or more"}


def reader_problems(got) -> list[str]:
    """Why a reader's answer cannot be compared at all. Anything listed here holds the label by default:
    the comparison below is never run on an answer that is not in the agreed shape."""
    if not isinstance(got, dict):
        return ["the answer is not a set of fields"]
    out = []
    for field, kind in _READER_SHAPE.items():
        if field not in got:
            out.append(f"{field} is missing")
            continue
        v = got[field]
        if kind == "text":
            ok = isinstance(v, str)
        elif kind == "yes/no":
            ok = isinstance(v, bool)
        elif kind == "list":
            ok = isinstance(v, list) and all(isinstance(x, str) for x in v)
        else:
            ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
            if ok and kind == "whole":
                ok = float(v).is_integer()
        if not ok:
            out.append(f"{field} is not {_SHAPE_WORDS[kind]}")
    return out


def _freq(f: dict):
    """One canonical form, so 'every 1 day' and '1 time a day' compare equal."""
    n, unit = f.get("every_n") or 0, f.get("interval_unit")
    if n == 1 and unit in ("days", "weeks"):
        return ("per", 1, unit[:-1])
    if n:
        return ("every", n, unit)
    if f.get("times"):
        return ("per", f["times"], f.get("per"))
    return ("none",)


def _say_freq(f: dict) -> str:
    c = _freq(f)
    if c[0] == "per":
        return f"{_num(c[1])} {_plural('time', c[1])} a {c[2]}".replace("a not_stated", "(period not stated)")
    if c[0] == "every":
        return f"every {_num(c[1])} {c[2]}"
    return "not stated"


def _say_dose(f: dict) -> str:
    unit = f.get("dose_unit", "not_stated")
    amt = f.get("dose_amount") or 0
    if unit == "thin_layer":
        return "a thin layer" if _dec(amt) in (0, 1) else f"{_num(amt)} thin layers"
    if not amt and unit == "not_stated":
        return "not stated"
    if unit == "other":
        return f"{_num(amt)} of a different unit"
    word = unit if unit in ("mL", "not_stated") else _plural(unit, amt)
    return f"{_num(amt)} {word}".replace("not_stated", "(unit not stated)")


def _say_set(values) -> str:
    return ", ".join(v.replace("_", " ") for v in sorted(values)) or "none"


def _say_days(n) -> str:
    return _span(n, "days") if n else "not limited"


def compare_facts(expected: dict, got: dict) -> list[dict]:
    e, g = full_facts(expected), full_facts(got)

    def dose_key(f):
        amount = _dec(f["dose_amount"] or 0)
        if f["dose_unit"] == "thin_layer" and amount in (0, 1):
            amount = Decimal(0)               # "a thin layer" and "1 thin layer" are one instruction; "2 thin layers" is not
        return (amount, f["dose_unit"])

    extras = g["extra_statements"]
    added = [str(s).strip() for s in ([extras] if isinstance(extras, str) else extras or []) if str(s).strip()]
    rows = [
        ("dose", "Dose", _say_dose(e), _say_dose(g), dose_key(e) == dose_key(g)),
        ("route", "Route", str(e["route"]).replace("_", " "), str(g["route"]).replace("_", " "), e["route"] == g["route"]),
        ("frequency", "How often", _say_freq(e), _say_freq(g), _freq(e) == _freq(g)),
        ("as_needed", "Only as needed", "yes" if e["as_needed"] else "no",
         "yes" if g["as_needed"] else "no", bool(e["as_needed"]) == bool(g["as_needed"])),
        ("max", "Daily maximum", _num(e["max_in_24h"]) if e["max_in_24h"] else "none",
         _num(g["max_in_24h"]) if g["max_in_24h"] else "none",
         _dec(e["max_in_24h"] or 0) == _dec(g["max_in_24h"] or 0)),
        ("duration", "For how long", _say_days(e["duration_days"]), _say_days(g["duration_days"]),
         _dec(e["duration_days"] or 0) == _dec(g["duration_days"] or 0)),
        ("timing", "When / with what", _say_set(e["timing"]), _say_set(g["timing"]),
         set(e["timing"]) == set(g["timing"])),
        ("warnings", "Warnings", _say_set(e["warnings"]), _say_set(g["warnings"]),
         set(e["warnings"]) == set(g["warnings"])),
        ("additions", "Nothing added", "nothing", "; ".join(added) or "nothing", not added),
    ]
    return [{"field": f, "name": n, "expected": x, "got": y, "ok": bool(ok)} for f, n, x, y, ok in rows]


# --------------------------------------------------------------------------
# Verdict
# --------------------------------------------------------------------------
def decide(lock: dict, rows: list[dict] | None, reader_error: str | None) -> dict:
    """RELEASE needs every check to pass. No answer from the reader is a HOLD."""
    reasons, caught_by = [], []
    for c in lock["checks"]:
        if not c["ok"]:
            reasons.append(f"{c['name']}: {c['detail']}")
    if not lock["ok"]:
        caught_by.append("lock")
    if reader_error or rows is None:
        reasons.append(f"Blind reader gave no usable answer ({reader_error or 'no result'}). Held by default.")
        caught_by.append("fail_closed")
    else:
        bad = [r for r in rows if not r["ok"]]
        for r in bad:
            reasons.append(f"{r['name']}: prescription says \"{r['expected']}\", the label reads as \"{r['got']}\"")
        if bad:
            caught_by.append("reader")
    return {"verdict": "HOLD" if reasons else "RELEASE", "reasons": reasons, "caught_by": caught_by}

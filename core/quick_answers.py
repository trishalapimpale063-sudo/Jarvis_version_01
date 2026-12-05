"""
core/quick_answers.py — answers that need no AI model, no tool and no internet.

The time, the date, sums, unit conversions, the battery, a hello or a thank-you: each used to wait for a
full model round trip (a median of 3.5 s in the 10 Nov log, longer when the first provider failed). These
are worked out on this PC in well under a millisecond.

answer(text) -> str | None. None means "not one of these": the caller goes on to the command router
and then the AI brain. Patterns are strict on purpose — "time complexity of quicksort" or "the date of
Diwali" must still reach the model.
"""
from __future__ import annotations

from fractions import Fraction
from decimal import Decimal
import ast
import datetime as _dt
import math
import operator
import re

_PRE = r"^(?:(?:hey|hi|ok|okay)\s+)?(?:jarvis[,.\s]+)?(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?(?:tell\s+me\s+)?"
_END = r"\s*(?:jarvis|please|now|sir|bro|yaar)?[\s?.!]*$"


def _user() -> str:
    try:
        from memory.config_manager import get_pref
        return str(get_pref("user_name", "") or "").strip()
    except Exception:
        return ""


def _me() -> str:
    try:
        from memory.config_manager import get_pref
        return str(get_pref("assistant_name", "") or "JARVIS").strip() or "JARVIS"
    except Exception:
        return "JARVIS"


def _now() -> _dt.datetime:          # one place, so tests can fix the clock
    return _dt.datetime.now()


def _clock(t: _dt.datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


# ── time and date ────────────────────────────────────────────────────────────
_TIME = re.compile(_PRE + r"(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:right\s+)?now)?|(?:the\s+)?(?:current\s+)?time(?:\s+now)?|"
                   r"what\s+time\s+is\s+it(?:\s+now)?|time\s+kya\s+(?:hua|hai)|kitne\s+baje\s+(?:hain|hai|hue))" + _END, re.I)
_DATE = re.compile(_PRE + r"(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:date|today'?s\s+date)(?:\s+today)?|(?:today'?s\s+)?date(?:\s+today)?|"
                   r"what\s+date\s+is\s+(?:it|today)(?:\s+today)?|aaj\s+(?:ki\s+)?(?:date|tarikh)\s+kya\s+hai)" + _END, re.I)
_DAY = re.compile(_PRE + r"(?:what\s+day\s+is\s+(?:it\s+)?(?:today)?|which\s+day\s+is\s+(?:it\s+)?today|what(?:'s|\s+is)\s+the\s+day(?:\s+today)?|"
                  r"aaj\s+kaun\s+sa\s+din\s+hai)" + _END, re.I)
_TOMORROW = re.compile(_PRE + r"what(?:'s|\s+is)\s+(?:the\s+)?(?:date|day)\s+tomorrow" + _END, re.I)


# ── maths ────────────────────────────────────────────────────────────────────
_MATH_LEAD = re.compile(_PRE + r"(?:what(?:'s|\s+is)|calculate|compute|solve|how\s+much\s+is|evaluate)?\s*(?P<e>.+?)" + r"\s*(?:=|equals)?\s*\??" + _END, re.I)
_WORD_OPS = [
    (r"\bmultiplied\s+by\b|\btimes\b|\binto\b|(?<=\d)\s*[x×]\s*(?=\d)", "*"),
    (r"\bdivided\s+by\b|\bover\b|÷", "/"),
    (r"\bplus\b|\badd\b", "+"),
    (r"\bminus\b|\bsubtract\b|−", "-"),
    (r"\bto\s+the\s+power\s+(?:of\s+)?|\bpower\b|\^", "**"),
    (r"\bmod(?:ulo)?\b", "%"),
]
_PCT_OF = re.compile(r"^(?P<p>-?\d+(?:\.\d+)?)\s*(?:%|percent)\s+of\s+(?P<n>-?\d+(?:\.\d+)?)$", re.I)
_SQRT = re.compile(r"^(?:the\s+)?square\s+root\s+of\s+(?P<n>\d+(?:\.\d+)?)$", re.I)
_SQUARE = re.compile(r"^(?:the\s+)?(?:square\s+of\s+(?P<a>\d+(?:\.\d+)?)|(?P<b>\d+(?:\.\d+)?)\s+squared)$", re.I)
_CUBE = re.compile(r"^(?:the\s+)?(?:cube\s+of\s+(?P<a>\d+(?:\.\d+)?)|(?P<b>\d+(?:\.\d+)?)\s+cubed)$", re.I)
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.Pow: operator.pow, ast.FloorDiv: operator.floordiv}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _eval(node.operand)
        return v if isinstance(node.op, ast.UAdd) else -v
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(b) > 100 or abs(a) > 1e6):
            raise ValueError("too large")
        return _OPS[type(node.op)](a, b)
    raise ValueError("not arithmetic")


def _fmt(v: float) -> str:
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        v = int(v)
    if isinstance(v, int):
        return f"{v:,}"
    return f"{v:,.6f}".rstrip("0").rstrip(".")


def direct_study_answer(text):
    """Self-contained teaching and arithmetic requests with a checkable local answer."""
    if len(text) > 160:
        return None
    query = text.strip().rstrip("?.!").casefold()
    if re.fullmatch(r"(?:please )?(?:explain (?:python recursion|recursion in python)|how does python recursion work|python recursion (?:samjhao|समझाओ|ವಿವರಿಸಿ))", query):
        return ("A recursive Python function calls itself on a smaller input. A base case stops the calls. "
                "For example, factorial(1) returns 1. For a positive integer n above 1, factorial(n) "
                "returns n times factorial(n - 1). So factorial(3) returns 3 × 2 × 1 = 6.")
    revision = re.fullmatch(r"(?:please )?plan my (?:exam|study) revision for (monday|tuesday|wednesday|thursday|friday|saturday|sunday)", query)
    if revision:
        return (f"For {revision[1].title()}, here is a sample 60-minute revision plan. Spend 10 minutes recalling "
                "the topic from memory, 25 minutes on practice questions, 5 minutes on a break, "
                "15 minutes correcting missed questions, and 5 minutes choosing what to revisit. "
                "Which subjects and how much time do you have?")
    return _domain_math(text)


def _domain_math(text):
    number = r"-?\d{1,12}(?:\.\d{1,6})?"
    query = text.strip().rstrip("?.!").strip()
    discount = re.fullmatch(rf"(?:calculate|find|what is) (?:a |the )?({number})\s*% discount (?:on|off) ([₹$£€]?)\s*({number})", query, re.I)
    if discount:
        percent, currency, price = discount.groups()
        p, amount = Decimal(percent), Decimal(price)
        if 0 <= p <= 100 and amount >= 0:
            saving = p * amount / 100
            return f"Discount {currency}{saving:f}. Final price {currency}{amount-saving:f}."
    mean = re.fullmatch(rf"(?:find|calculate|what is) (?:the )?(?:mean|average) of ((?:{number}\s*(?:,\s*(?:and\s+)?|\s+and\s+)){number}(?:(?:,\s*(?:and\s+)?|\s+and\s+){number})*)", query, re.I)
    if mean:
        values = list(map(Fraction, re.findall(number, mean[1])))
        return f"The mean is {sum(values) / len(values)}."
    linear = re.fullmatch(rf"(?:solve\s+)?([+-]?\d{{0,12}})x\s*([+-])\s*({number})\s*=\s*({number})", query, re.I)
    if linear:
        coefficient, sign, constant, rhs = linear.groups()
        a = {"": 1, "+": 1, "-": -1}.get(coefficient)
        if a is None:
            a = int(coefficient)
        b = Fraction(constant) * (1 if sign == "+" else -1)
        if a:
            return f"x = {(Fraction(rhs) - b) / a}."
        return "Every x satisfies the equation." if b == Fraction(rhs) else "The equation has no solution."
    return None


def _math(text: str) -> str | None:
    m = _MATH_LEAD.match(text.strip())
    if not m:
        return None
    e = m.group("e").strip().rstrip("?.! ").replace(",", "")
    for rx, fn in ((_PCT_OF, lambda g: float(g["p"]) / 100 * float(g["n"])), (_SQRT, lambda g: math.sqrt(float(g["n"]))),
                   (_SQUARE, lambda g: float(g["a"] or g["b"]) ** 2), (_CUBE, lambda g: float(g["a"] or g["b"]) ** 3)):
        mm = rx.match(e)
        if mm:
            return f"{e} = {_fmt(fn(mm.groupdict()))}"
    expr = e
    for rx, sym in _WORD_OPS:
        expr = re.sub(rx, f" {sym} ", expr, flags=re.I)
    expr = expr.replace("%", " % ") if re.search(r"\d\s*%\s*\d", expr) else expr
    if not re.fullmatch(r"[\d\s.+\-*/%()]+", expr) or not re.search(r"\d\s*(?:\*\*|[+\-*/%])\s*[\d(]", expr):
        return None
    try:
        v = _eval(ast.parse(expr, mode="eval"))
    except ZeroDivisionError:
        return "That divides by zero, so it has no answer."
    except Exception:
        return None
    shown = re.sub(r"\s+", " ", expr).strip().replace("**", "^")
    return f"{shown} = {_fmt(v)}"


# ── unit conversion ──────────────────────────────────────────────────────────
_UNITS = {   # unit -> (dimension, factor to the base unit)
    "km": ("len", 1000.0), "kilometer": ("len", 1000.0), "kilometre": ("len", 1000.0), "m": ("len", 1.0), "meter": ("len", 1.0),
    "metre": ("len", 1.0), "cm": ("len", 0.01), "centimeter": ("len", 0.01), "centimetre": ("len", 0.01), "mm": ("len", 0.001),
    "millimeter": ("len", 0.001), "mile": ("len", 1609.344), "mi": ("len", 1609.344), "yard": ("len", 0.9144), "yd": ("len", 0.9144),
    "foot": ("len", 0.3048), "feet": ("len", 0.3048), "ft": ("len", 0.3048), "inch": ("len", 0.0254), "inches": ("len", 0.0254),
    "in": ("len", 0.0254),
    "kg": ("mass", 1.0), "kilogram": ("mass", 1.0), "g": ("mass", 0.001), "gram": ("mass", 0.001), "mg": ("mass", 1e-6),
    "lb": ("mass", 0.45359237), "lbs": ("mass", 0.45359237), "pound": ("mass", 0.45359237), "oz": ("mass", 0.028349523125),
    "ounce": ("mass", 0.028349523125), "ton": ("mass", 1000.0), "tonne": ("mass", 1000.0),
    "l": ("vol", 1.0), "liter": ("vol", 1.0), "litre": ("vol", 1.0), "ml": ("vol", 0.001), "milliliter": ("vol", 0.001),
    "millilitre": ("vol", 0.001), "gallon": ("vol", 3.785411784), "gal": ("vol", 3.785411784), "cup": ("vol", 0.2365882365),
    "kmh": ("speed", 1 / 3.6), "km/h": ("speed", 1 / 3.6), "kph": ("speed", 1 / 3.6), "mph": ("speed", 0.44704), "m/s": ("speed", 1.0),
    "gb": ("data", 1024.0), "mb": ("data", 1.0), "tb": ("data", 1024.0 ** 2), "kb": ("data", 1 / 1024),
    "hour": ("time", 3600.0), "hr": ("time", 3600.0), "minute": ("time", 60.0), "min": ("time", 60.0), "second": ("time", 1.0),
    "sec": ("time", 1.0), "day": ("time", 86400.0), "week": ("time", 604800.0),
}
_TEMPS = {"c": "c", "celsius": "c", "centigrade": "c", "f": "f", "fahrenheit": "f", "k": "k", "kelvin": "k"}
_CONVERT = re.compile(_PRE + r"(?:convert\s+|what(?:'s|\s+is)\s+|how\s+much\s+is\s+)?(?P<n>-?\d+(?:\.\d+)?)\s*(?:degrees?\s+)?(?P<a>[a-z/°]+)\s+"
                      r"(?:to|in|into|in\s+terms\s+of)\s+(?:degrees?\s+)?(?P<b>[a-z/°]+)" + _END, re.I)
_HOW_MANY = re.compile(_PRE + r"how\s+many\s+(?P<b>[a-z/]+)\s+(?:are\s+)?(?:in|make)\s+(?:a|an|one|1)?\s*(?P<a>[a-z/]+)" + _END, re.I)


def _unit(u: str) -> str:
    u = u.lower().strip().replace("°", "")
    if u in _UNITS or u in _TEMPS:
        return u
    if u.endswith("es") and u[:-2] in _UNITS:
        return u[:-2]
    return u[:-1] if u.endswith("s") and u[:-1] in _UNITS else u


def _temp(n: float, a: str, b: str) -> float:
    c = n if a == "c" else (n - 32) * 5 / 9 if a == "f" else n - 273.15
    return c if b == "c" else c * 9 / 5 + 32 if b == "f" else c + 273.15


def _convert(text: str) -> str | None:
    m = _CONVERT.match(text.strip())
    n = None
    if m:
        n, a, b = float(m.group("n")), _unit(m.group("a")), _unit(m.group("b"))
    else:
        m = _HOW_MANY.match(text.strip())
        if not m:
            return None
        n, a, b = 1.0, _unit(m.group("a")), _unit(m.group("b"))
    if a in _TEMPS and b in _TEMPS and _TEMPS[a] != _TEMPS[b]:
        v = _temp(n, _TEMPS[a], _TEMPS[b])
        return f"{_fmt(round(n, 4))}°{_TEMPS[a].upper()} = {_fmt(round(v, 2))}°{_TEMPS[b].upper()}"
    if a in _UNITS and b in _UNITS and _UNITS[a][0] == _UNITS[b][0] and a != b:
        v = n * _UNITS[a][1] / _UNITS[b][1]
        return f"{_fmt(round(n, 6))} {_plural(a, n)} = {_fmt(round(v, 4))} {_plural(b, v)}"
    return None


_IRREGULAR = {"foot": "feet", "inch": "inches", "feet": "feet", "inches": "inches"}


def _plural(u: str, n: float) -> str:
    """'mile' -> 'miles' when there is more than one; short symbols (km, lb, ml) stay as they are."""
    if abs(n) == 1 or len(u) <= 3 or "/" in u:
        return {"feet": "foot", "inches": "inch"}.get(u, u)
    return _IRREGULAR.get(u, u if u.endswith("s") else u + "s")


# ── this PC ──────────────────────────────────────────────────────────────────
_BATTERY = re.compile(_PRE + r"(?:how\s+much\s+battery(?:\s+is)?(?:\s+(?:left|remaining|do\s+i\s+have))?|battery(?:\s+(?:status|level|percentage|left))?|"
                      r"what(?:'s|\s+is)\s+(?:the\s+|my\s+)?battery(?:\s+(?:status|level|percentage))?|is\s+(?:my\s+|the\s+)?(?:laptop|pc)\s+charging|"
                      r"battery\s+kitni\s+hai)" + _END, re.I)


def _battery() -> str:
    try:
        import psutil
        b = psutil.sensors_battery()
    except Exception:
        b = None
    if b is None:
        return "This PC does not report a battery, so it is running on mains power."
    left = ""
    if not b.power_plugged and b.secsleft not in (None, -1, -2) and b.secsleft > 0:
        h, mnt = divmod(int(b.secsleft) // 60, 60)
        left = f", about {h} h {mnt} min left" if h else f", about {mnt} min left"
    return f"Battery is at {round(b.percent)}%, {'charging' if b.power_plugged else 'on battery'}{left}."


# ── small talk ───────────────────────────────────────────────────────────────
_HELLO = re.compile(r"^(?:(?:hi|hello|hey|hii+|helo|namaste|yo)(?:\s+there)?|good\s+(?:morning|afternoon|evening))(?:[\s,]+(?:jarvis|buddy|bro|there))?[\s!.]*$", re.I)
_THANKS = re.compile(r"^(?:(?:thanks?|thank\s+you|thx|ty|shukriya|dhanyavaad)(?:\s+(?:so\s+much|a\s+lot|very\s+much))?(?:[\s,]+(?:jarvis|buddy|bro))?|"
                     r"(?:great|nice|good|awesome|perfect)(?:\s+(?:job|work))?[\s,]*(?:thanks?|thank\s+you)?(?:[\s,]+jarvis)?)[\s!.]*$", re.I)
_WHO = re.compile(_PRE + r"(?:who\s+are\s+you|what(?:'s|\s+is)\s+your\s+name|tum\s+kaun\s+ho|what\s+are\s+you)" + _END, re.I)
_HOW = re.compile(_PRE + r"(?:how\s+are\s+you(?:\s+doing)?(?:\s+today)?|how(?:'s|\s+is)\s+it\s+going|kaise\s+ho|kya\s+haal\s+hai)" + _END, re.I)


def _hello(text: str) -> str:
    u = _user()
    name = f", {u}" if u else ""
    low = text.lower()
    hour = _now().hour
    if "morning" in low:
        part = "Good morning"
    elif "afternoon" in low:
        part = "Good afternoon"
    elif "evening" in low:
        part = "Good evening"
    else:
        part = "Hello"
    if part != "Hello" and ((part == "Good morning" and hour >= 12) or (part == "Good evening" and hour < 16)):
        part = "Hello"
    return f"{part}{name}. What can I do for you?"


def answer(text: str) -> str | None:
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t or len(t) > 120:
        return None
    now = _now()
    if _TIME.match(t):
        return f"It's {_clock(now)}."
    if _TOMORROW.match(t):
        d = now + _dt.timedelta(days=1)
        return f"Tomorrow is {d.strftime('%A')}, {d.day} {d.strftime('%B %Y')}."
    if _DATE.match(t):
        return f"Today is {now.strftime('%A')}, {now.day} {now.strftime('%B %Y')}."
    if _DAY.match(t):
        return f"Today is {now.strftime('%A')}."
    if _BATTERY.match(t):
        return _battery()
    if _HELLO.match(t):
        return _hello(t)
    if _THANKS.match(t):
        return "You're welcome" + (f", {_user()}" if _user() else "") + "."
    if _WHO.match(t):
        return f"I'm {_me()}, your assistant on this computer. I can open apps, play music, send messages, read your screen, search the web and answer questions."
    if _HOW.match(t):
        return "All systems running smoothly. What can I do for you?"
    domain = direct_study_answer(t)
    if domain:
        return domain
    conv = _convert(t)
    if conv:
        return conv
    return _math(t)

"""Read a meeting's own date out of words: its title, or what was said at
the start of its transcript (WO-2066).

Two readers, both strict. A wrong date is worse than a missing one, so
each returns None when the words are unclear.

- `title_date()`: the one date a title states. Two different dates in one
  title ("August 4-5", "Minutes of ...") give None.
- `spoken_date()`: the date a person states while opening the meeting
  ("Today is Tuesday, May 6th, 2025"). A date on its own is not enough:
  the words just before it must say it is today's meeting, because an
  opening also names other dates ("minutes of the April 15, 2025 meeting").

No network, no I/O.
"""

from __future__ import annotations

import re
from datetime import date as _date
from datetime import timedelta
from typing import Any, Iterable, List, Optional, Tuple

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_MONTH = (
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = r"(?P<day>\d{1,2})(?:\s?(?:st|nd|rd|th))?"

# "September 21, 2026", "Aug. 25th 2026", "SEPT 9,2026"
_MONTH_FIRST_RE = re.compile(
    rf"\b{_MONTH}\b\.?\s*{_DAY}(?:\s*,\s*|\s+)(?P<year>20\d{{2}})\b", re.I
)
# "21 September 2026"
_DAY_FIRST_RE = re.compile(
    rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}\b\.?,?\s+(?P<year>20\d{{2}})\b", re.I
)
# "2026 September 21"
_YEAR_FIRST_NAMED_RE = re.compile(
    rf"\b(?P<year>20\d{{2}})[\s,_-]+{_MONTH}\b\.?[\s_-]+{_DAY}\b", re.I
)
# "2026-09-21", "2026/9/21", "2026.09.21", "2026_09_21", "2020 3 16"
_YMD_RE = re.compile(
    r"(?<![\d./-])(?P<year>20\d{2})(?P<sep>[-/._ ])(?P<month>\d{1,2})(?P=sep)"
    r"(?P<day>\d{1,2})(?![\d/-])"
)
# "9/21/2026", "9-21-26", "09.21.2026", "9_8_26". One separator throughout.
_MDY_RE = re.compile(
    r"(?<![\d./:-])(?P<month>\d{1,2})(?P<sep>[/._-])(?P<day>\d{1,2})(?P=sep)"
    r"(?P<year>20\d{2}|\d{2})(?![\d/:-])"
)
_DATE_RES = (
    _MONTH_FIRST_RE,
    _DAY_FIRST_RE,
    _YEAR_FIRST_NAMED_RE,
    _YMD_RE,
    _MDY_RE,
)
# A date the title states without a year ("Tuesday, Aug 25th").
_NO_YEAR_RE = re.compile(rf"\b{_MONTH}\b\.?\s*{_DAY}\b(?!\s*,?\s*\d{{2}})", re.I)


def _make(match: "re.Match[str]", year: Optional[int] = None) -> Optional[_date]:
    raw_month = match["month"].lower()
    month = int(raw_month) if raw_month.isdigit() else _MONTHS[raw_month[:3]]
    if year is None:
        year = int(match["year"])
        year = year + 2000 if year < 100 else year
    try:
        return _date(year, month, int(match["day"]))
    except ValueError:
        return None


def _dates_with_spans(text: str) -> List[Tuple[int, int, _date]]:
    found: List[Tuple[int, int, _date]] = []
    for pattern in _DATE_RES:
        for match in pattern.finditer(text):
            when = _make(match)
            if when is None:
                continue
            if any(match.start() < e and s < match.end() for s, e, _ in found):
                continue
            found.append((match.start(), match.end(), when))
    return sorted(found)


def title_date(
    title: Optional[str],
    *,
    today: Optional[_date] = None,
    near: Optional[str] = None,
) -> Optional[str]:
    """The one date `title` states, as YYYY-MM-DD, else None.

    None when the title states two different dates, or a date more than a
    year ahead. `near` is a date already known for the meeting (YYYY-MM-DD).
    It is used only to supply the year when the title gives a month and day
    alone, and only when that lands within 10 days of `near`.
    """
    text = (title or "").strip()
    if not text:
        return None
    limit = (today or _date.today()) + timedelta(days=366)
    dates = {when for _, _, when in _dates_with_spans(text) if when <= limit}
    if len(dates) == 1:
        return dates.pop().isoformat()
    if dates or not near:
        return None
    try:
        known = _date.fromisoformat(near[:10])
    except ValueError:
        return None
    close = set()
    for match in _NO_YEAR_RE.finditer(text):
        for year in (known.year - 1, known.year, known.year + 1):
            when = _make(match, year)
            if when and abs((when - known).days) <= 10:
                close.add(when)
    return close.pop().isoformat() if len(close) == 1 else None


# How much of the opening to read. A pre-roll slide or music can run for
# several minutes before the call to order.
SPOKEN_WINDOW_SECONDS = 20 * 60
SPOKEN_WINDOW_CHARS = 12_000

_WEEKDAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
# Words that say "this meeting, now", ending right where the date begins.
_CUE_RE = re.compile(
    rf"""(?:
      \b(?:today(?:'s|\s+is|\s+being)?|tonight(?:'s|\s+is)?|this\s+evening(?:\s+is)?
         |this\s+(?:morning|afternoon)(?:\s+is)?)
        (?:\s+date)?(?:\s+is)?
      |\b(?:it\s+is|it's)(?:\s+(?:now|currently))?
      |\bthe\s+(?:date|time)\s+is(?:\s+now)?
      |\bthis\s+is\s+(?:the\s+)?(?:[\w'&-]+\s+){{0,12}}?
         (?:meeting|session|hearing|workshop)(?:\s+(?:of|for|on))?
      |\b(?:welcome\s+to|call(?:ing)?\s+to\s+order|call(?:ing)?|open(?:ing)?|convene)
         \s+(?:[\w'&-]+\s+){{0,16}}?
         (?:meeting|session|hearing|workshop)
         (?:\s+(?:of|for|on|to\s+order)
           |\s+of\s+(?:[\w'&-]+\s+){{1,12}}?(?:for|on))*
      |\b(?:welcome\s+to|call(?:ing)?\s+to\s+order|call(?:ing)?|this\s+is
         |open(?:ing)?|convene)(?:\s+(?:the|our|this))?
    )
    [\s,.]*(?:(?:on|for|of|the|is)\s+)*(?:{_WEEKDAY}[\s,.]*)?(?:the\s+)?$""",
    re.I | re.X,
)
# Words that say the date belongs to another meeting or document.
_OTHER_MEETING_RE = re.compile(
    r"\b(?:minutes|approv\w*|previous|prior|last|next|upcoming|continued|"
    r"postponed|deadline|adopted|dated|effective|until|through|since|posted)\b",
    re.I,
)


def _opening_text(segments: Iterable[Any]) -> str:
    parts: List[str] = []
    size = 0
    first: Optional[float] = None
    for seg in segments or []:
        get = seg.get if isinstance(seg, dict) else lambda k, s=seg: getattr(s, k, None)
        text = (get("text") or "").strip()
        if not text:
            continue
        start = get("start")
        if isinstance(start, (int, float)):
            first = start if first is None else first
            if start - first > SPOKEN_WINDOW_SECONDS:
                break
        parts.append(text)
        size += len(text) + 1
        if size > SPOKEN_WINDOW_CHARS:
            break
    return re.sub(r"\s+", " ", " ".join(parts)).replace("\u2019", "'")


def spoken_date(
    segments: Iterable[Any], *, latest: Optional[str] = None
) -> Optional[str]:
    """The date stated as "today" while the meeting is opened, else None.

    `latest` (YYYY-MM-DD, default today) is the last day the meeting can
    have happened, for example the day its page was made. Speech-to-text
    can mishear a year, so a later date is refused, and two different
    stated dates give None.
    """
    text = _opening_text(segments)
    if not text:
        return None
    try:
        limit = _date.fromisoformat((latest or "")[:10])
    except ValueError:
        limit = _date.today()
    limit += timedelta(days=1)
    stated = set()
    for start, _end, when in _dates_with_spans(text):
        before = text[max(0, start - 220) : start]
        cue = _CUE_RE.search(before)
        if not cue or _OTHER_MEETING_RE.search(cue.group(0)):
            continue
        stated.add(when)
    if len(stated) != 1:
        return None
    when = stated.pop()
    return when.isoformat() if when <= limit else None

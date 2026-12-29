"""Read a meeting's own date out of words: its title, or what was said at
the start of its transcript (WO-2068).

Three readers, all strict. A wrong date is worse than a missing one, so
each returns None when the words are unclear.

- `title_date()`: the one date a title states. Two different dates in one
  title ("August 4-5", "Minutes of ...") give None.
- `file_name_date()`: the date in the name of a video file
  ("M&C_Meeting_7-20-26.mp4").
- `spoken_date()`: the date a person states while opening the meeting
  ("Today is Tuesday, May 6th, 2025"). A date on its own is not enough:
  the words just before it must say it is today's meeting, because an
  opening also names other dates ("minutes of the April 15, 2025 meeting").

`best_meeting_date()` is the one rule for choosing between them and the
date a platform's adapter found. The Archive's ingest calls it, so every
sender gets the same answer.

Measured 2026-12-28 on all 15,128 Archive pages: 1,838 had no date, and
1,279 stored a date other than the one in their own title. In 1,217 of
those the stored date was the later one, the mark of an upload date.

No network, no I/O.
"""

from __future__ import annotations

import re
from datetime import date as _date
from datetime import timedelta
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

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
    r"(?P<day>\d{1,2})(?!\d|[/-]\d)"
)
# "9/21/2026", "9-21-26", "09.21.2026", "9_8_26". One separator throughout.
_MDY_RE = re.compile(
    r"(?<![\d./:-])(?P<month>\d{1,2})(?P<sep>[/._-])(?P<day>\d{1,2})(?P=sep)"
    r"(?P<year>20\d{2}|\d{2})(?!\d|[/:-]\d)"
)
# "26-09-25" (Michigan Senate, Castus). Only a first number no month can be.
_YY_MD_RE = re.compile(
    r"(?<![\d./:-])(?P<year>1[3-9]|2\d)(?P<sep>[/._-])(?P<month>\d{1,2})(?P=sep)"
    r"(?P<day>\d{1,2})(?!\d|[/:-]\d)"
)
# Digits alone: "20180517 SRC Meeting", "PC-Recording-09092026", "cm011226",
# "171205". Not part of a longer number.
_COMPACT_RE = re.compile(r"(?<!\d)(\d{8}|\d{6})(?!\d)")
# "Town Council Meeting 02 23 21", "Emergency Board Meeting 1 11 2021": month,
# day, year with spaces. Titles only, never speech. A one-digit month or day
# needs a four-digit year, so a list of numbers ("Items 7 8 9") is not read
# as a date.
_SPACED_RE = re.compile(
    r"(?<![\d./:#-])(?<!\d\s)(?:(?P<month>\d{2}) (?P<day>\d{2}) (?P<year>\d{2})"
    r"|(?P<month4>\d{1,2}) (?P<day4>\d{1,2}) (?P<year4>20\d{2}))"
    r"(?![\d./:-]|\s\d)"
)
_LIST_WORD_RE = re.compile(
    r"\b(?:items|cases|files|permits|bills|ordinances|resolutions|lots?|wards?"
    r"|districts?|precincts?|zones?|parts?|chapters?|sections?|articles?)\s*$",
    re.I,
)
# Digits after these words are a file or case number, not a date.
_NUMBER_WORD_RE = re.compile(
    r"(?:\b(?:no|nos|num|number|case|file|permit|item|bill|ord|ordinance|res"
    r"|resolution|parcel|project|id|contract|rfp|bid)\b[\s.:#-]*|#\s*)$",
    re.I,
)
_DATE_RES = (
    _MONTH_FIRST_RE,
    _DAY_FIRST_RE,
    _YEAR_FIRST_NAMED_RE,
    _YMD_RE,
    _MDY_RE,
    _YY_MD_RE,
)
# A clock time after a title's date with seconds in it ("8/12/2026 1:00:00
# AM", Las Vegas NV's PrimeGov videos): the title was written by software in
# UTC, so an evening meeting reads as the next day.
_MACHINE_TIME_RE = re.compile(r"^[\sT,-]*\d{1,2}:\d{2}:\d{2}")
# The date before the change, or one end of a range of years. A year that
# closes a full date ("7/28/2026 - Jul 28, 2026") is not a range.
_NOT_THIS_DATE_RE = re.compile(
    r"\b(?:from|minutes\s+of|postponed|cancell?ed|through|thru|until|to|since|due)"
    r"[\s:,(-]*$|(?<![/.-])(?<!\d,\s)(?<!\d\s)\b(?:19|20)\d{2}\s*[-\u2013\u2014]\s*$",
    re.I,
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


def _compact_date(digits: str) -> Optional[_date]:
    """8 digits as YYYYMMDD or MMDDYYYY, 6 as MMDDYY or YYMMDD, only when
    exactly one reading is a real date from 2005 on."""
    if len(digits) == 8:
        readings = [(digits[:4], digits[4:6], digits[6:])]
        readings.append((digits[4:], digits[:2], digits[2:4]))
    else:
        readings = [("20" + digits[4:], digits[:2], digits[2:4])]
        readings.append(("20" + digits[:2], digits[2:4], digits[4:]))
    found = set()
    for year, month, day in readings:
        try:
            when = _date(int(year), int(month), int(day))
        except ValueError:
            continue
        if 2005 <= when.year <= _date.today().year + 1:
            found.add(when)
    return found.pop() if len(found) == 1 else None


def _clean(text: str) -> str:
    # "9\u221523\u221526" (Durham NC, Castus): slashes a file name can hold.
    text = re.sub("[\u2215\u2044\uff0f\u29f8]", "/", text)
    # "Sept. 23_ 2026" (Boone NC, Cablecast): "_" standing in for a comma.
    text = re.sub(r"(?<=\d)_\s+(?=20\d{2}\b)", ", ", text)
    return text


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
    text = _clean((title or "").strip())
    if not text:
        return None
    limit = (today or _date.today()) + timedelta(days=366)
    dates = set()
    for start, end, when in _dates_with_spans(text):
        if when > limit:
            continue
        if _MACHINE_TIME_RE.match(text[end:]) or _NOT_THIS_DATE_RE.search(text[:start]):
            return None
        dates.add(when)
    if not dates:
        for match in _COMPACT_RE.finditer(text):
            when = _compact_date(match.group(1))
            if (
                when
                and when <= limit
                and not _NUMBER_WORD_RE.search(text[: match.start()])
            ):
                dates.add(when)
    if not dates:
        for match in _SPACED_RE.finditer(text):
            before = text[: match.start()]
            if _NOT_THIS_DATE_RE.search(before):
                return None
            month, day, year = (int(n) for n in match.groups() if n)
            in_a_row = (day, year) == (month + 1, month + 2)
            try:
                when = _date(year + 2000 if year < 100 else year, month, day)
            except ValueError:
                when = None
            if (
                when
                and 2005 <= when.year
                and when <= limit
                and not in_a_row
                and not _NUMBER_WORD_RE.search(before)
                and not _LIST_WORD_RE.search(before)
            ):
                dates.add(when)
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
        if _NOT_THIS_DATE_RE.search(text[: match.start()]):
            return None
        for year in (known.year - 1, known.year, known.year + 1):
            when = _make(match, year)
            if when and abs((when - known).days) <= 10:
                close.add(when)
    return close.pop().isoformat() if len(close) == 1 else None


_VIDEO_FILE_RE = re.compile(r"\.(?:mp4|m4v|mov|wmv|webm|mp3|m4a|wav|m3u8)$", re.I)


def file_name_date(url: Optional[str]) -> Optional[str]:
    """The one date in the last part of a link ("PC-Recording-09092026",
    "M&C_Meeting_7-20-26.mp4"), else None. Folders are never read: a
    WordPress "/uploads/2026/05/" is the month of the upload."""
    name = unquote(urlparse(url or "").path).rstrip("/").rsplit("/", 1)[-1]
    name = _VIDEO_FILE_RE.sub("", name)
    if not re.search(r"[A-Za-z]", name):
        # Digits alone are as likely to be the host's own id.
        return None
    return title_date(
        re.sub(r"[_+]+", lambda m: "_" if m.group(0) == "_" else " ", name)
    )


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
      |\b(?:welcome\s+to|call(?:ed|ing)?\s+to\s+order|(?<!\ba\s)call(?:ing)?(?!\s+for\b)|open(?:ing)?|convene)
         \s+(?:[\w'&-]+\s+){{0,16}}?
         (?:meeting|session|hearing|workshop)
         (?:\s+(?:of|for|on|to\s+order)
           |\s+of\s+(?:[\w'&-]+\s+){{1,12}}?(?:for|on))*
      |\b(?:welcome\s+to|call(?:ed|ing)?\s+to\s+order|(?<!\ba\s)call(?:ing)?(?!\s+for\b)|this\s+is
         |open(?:ing)?|convene)(?:\s+(?:the|our|this))?
    )
    [\s,.]*(?:(?:on|for|of|the|is)\s+)*(?:{_WEEKDAY}[\s,.]*)?(?:the\s+)?$""",
    re.I | re.X,
)
# A weekday right before the date ("Thursday, September 17th, 2026").
_WEEKDAY_BEFORE_RE = re.compile(rf"\b({_WEEKDAY})[\s,.]*(?:the\s+)?$", re.I)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# With no cue words, a weekday and its full date count only this early.
_FIRST_WORDS_CHARS = 1500
# Words that say the date belongs to another meeting or document.
_OTHER_MEETING_RE = re.compile(
    r"\b(?:minutes|motion|consent|agenda\s+item|invoice|approv\w*|previous|prior|last|next|upcoming|continued|"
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
    have happened, for example the day its page was made; a later date is
    refused. Speech-to-text mishears dates, so three more checks apply, each
    from a real wrong answer in the 2026-12-28 check:

    - a weekday said with the date must be that date's weekday ("Monday,
      December 27th, 2024" was a Friday);
    - the year 2020 is refused: "2026" is often written as "2020";
    - two different stated dates give None.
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
    for start, end, when in _dates_with_spans(text):
        before = text[max(0, start - 220) : start]
        weekday = _WEEKDAY_BEFORE_RE.search(before)
        if weekday:
            if _WEEKDAYS[when.weekday()] != weekday.group(1)[:3].lower():
                continue
        cue = _CUE_RE.search(before)
        if not cue:
            # "Thursday, September 17th, 2026, for our agenda meeting", but
            # not "the vote on Tuesday, May 19th, 2026" or a list of dates.
            if not weekday or start > _FIRST_WORDS_CHARS:
                continue
            lead = before[: weekday.start()]
            if re.search(r"\b(?:on|from|for|and|or|by)[\s,]*$", lead, re.I):
                continue
            if _dates_with_spans(before[-120:]) or _dates_with_spans(
                text[end : end + 60]
            ):
                continue
        if _OTHER_MEETING_RE.search(before[-90:]):
            continue
        stated.add(when)
    if len(stated) != 1:
        return None
    when = stated.pop()
    if when.year == 2020 or when > limit:
        return None
    return when.isoformat()


# Platforms whose own date is, or can be, the day the video was uploaded or
# scheduled to air, so the date typed in the title wins. Every other
# platform's date comes from the government's meeting calendar, where the
# title is the weaker source ("RESCHEDULED FROM JUNE 3", King William VA),
# so there the title only fills a blank.
TITLE_DATE_WINS = frozenset(
    {
        "archiveorg",
        "avcaptureall",
        "boxcast",
        "cablecast",
        "castus",
        "civicmedia",
        "direct_file",
        "granicus",
        "telvue",
        "viebit",
        "vimeo",
        "wistia",
        "youtube",
    }
)
# Platforms whose links end in a file name a person typed. Elsewhere the last
# part of a link is an id, and an id can hold digits that look like a date.
_FILE_NAME_PLATFORMS = frozenset({"direct_file", "unknown"})
# Of the title-first platforms, the ones whose date is always the upload day. A video cannot be
# uploaded before its meeting, so a title date after it is a typing mistake
# (Houston County GA: "July 21st, 2026", uploaded July 7).
_UPLOAD_DAY_PLATFORMS = frozenset({"archiveorg", "vimeo"})


def best_meeting_date(
    *,
    platform: Optional[str],
    found: Optional[str],
    title: Optional[str] = None,
    source_url: Optional[str] = None,
    video_url: Optional[str] = None,
    segments: Iterable[Any] = (),
    latest: Optional[str] = None,
) -> Optional[str]:
    """The meeting's date, from the best source that states one.

    `found` is the date the platform's adapter gave. Order: the title (when
    `TITLE_DATE_WINS`), `found`, the title, the file name, then the opening
    of the transcript. None when nothing states a date.

    `latest` (YYYY-MM-DD, default today) is the last day the meeting can have
    happened. A title or file name with a later date is a typing mistake
    ("July 13 2027" on a recording of July 13, 2026) and is not used.
    """
    found = found or None
    try:
        last_day = _date.fromisoformat((latest or "")[:10])
    except ValueError:
        last_day = _date.today()
    # One day of room: the server's clock is UTC.
    last = (last_day + timedelta(days=1)).isoformat()

    def not_future(when: Optional[str]) -> Optional[str]:
        return when if when and when <= last else None

    from_title = not_future(title_date(title, near=found))
    if found:
        if not from_title or platform not in TITLE_DATE_WINS:
            return found
        if platform in _UPLOAD_DAY_PLATFORMS:
            try:
                day_after = _date.fromisoformat(found[:10]) + timedelta(days=1)
            except ValueError:
                return from_title
            if from_title > day_after.isoformat():
                return found
        return from_title
    if from_title:
        return from_title
    if platform in _FILE_NAME_PLATFORMS:
        from_name = not_future(file_name_date(video_url)) or not_future(
            file_name_date(source_url)
        )
        if from_name:
            return from_name
    return spoken_date(segments, latest=latest)

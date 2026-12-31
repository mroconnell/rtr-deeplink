"""One label for why a meeting did not become a transcript, and how long to
wait before the next try (WO-2091, Ryan 2026-12-31).

Shared by the Archive (archive/db/crud.py's retry wait), the Render worker
(worker/main.py) and the GitHub tier-3 feed
(scripts/feed_tier3_auto_transcription.py), so the same failure means the
same thing in all three. Pure text in, label out: no network, no database.

A stored reason may start with its label, "[Not posted] No usable audio...".
`label_of()` trusts that label. Older rows have none, so it reads the text.
A text it does not recognise is "Unknown", never a guess.
"""

import re
from datetime import date, datetime, timedelta
from typing import Optional

TRY_LATER = "Try later"
TOO_SLOW = "Too slow"
WRONG_LANE = "Wrong lane"
ROBOTS_TXT = "Robots.txt"
HUMAN_CHECK = "Human check"
NOT_POSTED = "Not posted"
VIDEO_GONE = "Video gone"
BAD_RECORDING = "Bad recording"
UNKNOWN = "Unknown"

DEFINITIONS = {
    TRY_LATER: "Site was down or limiting our requests",
    TOO_SLOW: "Video works but downloads slower than we allow",
    WRONG_LANE: "A different machine of ours can read it",
    ROBOTS_TXT: "Site's robots.txt forbids automated access to its video",
    HUMAN_CHECK: "Site asks visitors to prove they're human",
    NOT_POSTED: "Recent meeting, and no video is up yet",
    VIDEO_GONE: "Site said the video was not found",
    BAD_RECORDING: "Silent, cut off, or only seconds long",
    UNKNOWN: "None of the other labels fit",
}

# The wait after the last step: the 180 days a page marked "no sound" or
# "source no longer available" already waits (WO-2042).
FINAL_WAIT_DAYS = 180

# Ryan's "stop": the site said no, so asking again is not our call. Long
# enough to be never in practice, and a person can still request the page.
STOP_WAIT_DAYS = 3650
_STOP_LABELS = frozenset({ROBOTS_TXT, HUMAN_CHECK})

# Days to wait after the 1st, 2nd, ... failure in a row. After the last one
# listed, FINAL_WAIT_DAYS. "Video gone" and "Bad recording" get one second
# look a few days on, because a "not found" or a cut-off file can be a file
# being moved or still uploading.
RETRY_DAYS = {
    TRY_LATER: (1, 3, 7),
    TOO_SLOW: (1, 3, 7),
    UNKNOWN: (1, 3, 7),
    NOT_POSTED: (7, 7, 7, 7),
    VIDEO_GONE: (3,),
    BAD_RECORDING: (3,),
    WRONG_LANE: (),
    ROBOTS_TXT: (),
    HUMAN_CHECK: (),
}

# A meeting with no video counts as "Not posted" this long after its date.
NOT_POSTED_DAYS = 31

_PREFIX_RE = re.compile(
    r"^\[(" + "|".join(re.escape(label) for label in DEFINITIONS) + r")\]"
)

_NO_VIDEO_RE = re.compile(
    r"no usable audio or video source was found|no video found on re-resolve", re.I
)

# Order matters: the first match wins.
_RULES = (
    (ROBOTS_TXT, re.compile(r"robots\.txt (disallows|forbids|blocks)", re.I)),
    (
        HUMAN_CHECK,
        re.compile(
            r"verify (that )?you('re| are) (a )?human|human check|captcha"
            r"|sign in to confirm",
            re.I,
        ),
    ),
    (
        BAD_RECORDING,
        re.compile(
            r"doesn't look like a full meeting|\breject-short\b"
            r"|output is only \d+s of the \d+s"
            r"|matches no streams|does not contain any stream"
            r"|no sound at the source|moov atom not found",
            re.I,
        ),
    ),
    # ffmpeg and ffprobe are the two programs that download the video.
    (
        TOO_SLOW,
        re.compile(
            r"(ffmpeg|ffprobe|full-audio download)[^\n]{0,40}timed out"
            r"|source likely slow",
            re.I,
        ),
    ),
    (
        VIDEO_GONE,
        re.compile(
            r"\b(http|error|status|returned)\W{0,3}(error )?(404|410)\b"
            r"|\b(404|410),? (message=)?'?(not found|gone)"
            r"|does not exist \(http 404\)",
            re.I,
        ),
    ),
    (
        TRY_LATER,
        re.compile(
            r"\b(http|error|status|returned)\W{0,3}(error )?(401|403|408|429|5\d\d)\b"
            r"|\b(401|403|408|429|5\d\d),? message="
            r"|internal server error|too many requests|forbidden"
            r"|timed out|timeout|connection (refused|reset|closed)"
            r"|cannot connect to host|server disconnected|network is unreachable"
            r"|temporary failure|input/output error|did not serve",
            re.I,
        ),
    ),
)


def _as_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def label_of(
    reason: Optional[str], *, meeting_date=None, today: Optional[date] = None
) -> str:
    """The label for a stored or fresh failure reason. `meeting_date` (a
    date or "YYYY-MM-DD") is what tells "no video yet" from "no video": with
    no date we cannot say, so it stays Unknown."""
    text = reason or ""
    prefix = _PREFIX_RE.match(text)
    if prefix:
        return prefix.group(1)
    if _NO_VIDEO_RE.search(text):
        held = _as_date(meeting_date)
        if held is not None:
            age = ((today or date.today()) - held).days
            if age <= NOT_POSTED_DAYS:
                return NOT_POSTED
        return UNKNOWN
    if re.match(r"wrong lane\b", text, re.I):
        return WRONG_LANE
    for label, pattern in _RULES:
        if pattern.search(text):
            return label
    return UNKNOWN


def with_label(reason: str, *, meeting_date=None) -> str:
    """`reason` with its label in front, once."""
    if _PREFIX_RE.match(reason or ""):
        return reason
    return f"[{label_of(reason, meeting_date=meeting_date)}] {reason}"


def retry_wait(label: str, failures_in_a_row: int) -> timedelta:
    """How long to wait after the `failures_in_a_row`-th failure (1 = the
    first). Never shorter than a day and never endless monthly tries: past
    the listed steps it is FINAL_WAIT_DAYS."""
    steps = RETRY_DAYS.get(label, RETRY_DAYS[UNKNOWN])
    n = max(1, failures_in_a_row)
    if label in _STOP_LABELS:
        return timedelta(days=STOP_WAIT_DAYS)
    return timedelta(days=steps[n - 1] if n <= len(steps) else FINAL_WAIT_DAYS)


def tries_used_up(label: str, failures_in_a_row: int) -> bool:
    """True once only the FINAL_WAIT_DAYS check is left."""
    return failures_in_a_row > len(RETRY_DAYS.get(label, RETRY_DAYS[UNKNOWN]))

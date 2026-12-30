"""Fetch missing YouTube transcripts from a residential IP and push them
into the Archive.

Why this exists (confirmed live 2026-08-10): YouTube blocks caption
requests from cloud-provider IPs -- yt-dlp gets "Sign in to confirm you're
not a bot" from Render's shell, plain timedtext requests return 200 OK with
0 bytes, and youtube-transcript-api (a different InnerTube recipe) raises
IpBlocked from Render while working perfectly from a home connection
(1556 real segments for the same video that fails server-side, including
the human-typed CC1 track with real ">>" speaker markers, not just
auto-captions). So the server can't fetch these itself; this script runs
on a residential connection instead, consuming the Archive's own
"transcript wanted" queue (GET /internal/transcript-wanted: every
YouTube-backed page with no *good* default transcript -- missing
entirely, or present but flagged bad/garbled, see
list_youtube_pages_missing_transcripts()'s docstring) and pushing results
back through the same POST /internal/ingest every other transcript
already goes through -- idempotent, deduped by content hash, and matched
to the existing page by the identity fields the queue returns. When the
page already had a (bad) default transcript, a fresh push doesn't
automatically become the new default (archive/db/crud.py's
_is_real_improvement() is deliberately narrow), so this script always
follows up with POST /internal/transcript-version/promote -- a real
YouTube caption track is unconditionally more trustworthy than whatever
was already flagged bad, unlike scripts/transcribe_backlog_locally.py's
opt-in --promote for its own Whisper-based re-transcriptions.

Usage (from the repo root, with the venv active):
    python scripts/fetch_youtube_transcripts.py
    python scripts/fetch_youtube_transcripts.py --dry-run
    python scripts/fetch_youtube_transcripts.py --limit 5

Requires ARCHIVE_BASE_URL and ARCHIVE_INGEST_TOKEN in the repo's local
.env (same as scripts/bulk_ingest.py), plus `pip install -r
requirements-dev.txt` for youtube-transcript-api -- deliberately a dev
requirement, not a deploy one, since it's useless from the server's own
blocked IP.

Permanent failures are recorded and never re-queued (WO-135, 2026-09-09).
Before this, a page whose channel disables captions, or whose video has
been removed/made private, was re-queued and re-attempted every single
day forever -- confirmed live the day this was built: 8 TranscriptsDisabled,
4 VideoUnplayable, 3 VideoUnavailable in the first 15 real failures of one
run, none of which will ever succeed no matter how many times this script
retries them, plus (see docs/investigations/youtube_429_block.md) a real
risk that burning through a whole queue of doomed requests earns the
IP-level block this script otherwise carefully paces around. Now, for each
page: (1) a metadata-only yt-dlp check
(YouTubeAssetFinder.check_permanent_failure(), zero rate-limit cost) runs
BEFORE any real transcript request; if it already confirms the failure,
the request is skipped entirely; (2) if the check comes back clean but the
real youtube-transcript-api fetch itself still raises TranscriptsDisabled/
VideoUnavailable/VideoUnplayable, that's treated the same way. Either path
writes a permanent marker onto the page via POST
/internal/pages/{slug}/video-status (archive/db/crud.py's
record_youtube_video_status() -- see that docstring for why this can't go
through the ordinary /internal/ingest path) and the page is excluded from
future runs by list_youtube_pages_missing_transcripts()'s own queue logic
from then on. A real rate-limit/IP-block signal is NOT treated as
permanent -- see RATE_LIMIT_BACKOFF_SECONDS below, unchanged: that still
aborts the whole run rather than marking anything.

On every real (non-dry-run) completion, emails a report to
YOUTUBE_FETCH_REPORT_EMAIL (default ryan@how-to-adu.com) via the
Archive's existing Resend integration (archive/utils/email.py) --
RESEND_API_KEY/RESEND_FROM_ADDRESS, same env vars the Archive service
already uses. Lists every transcript actually added, even an empty
report, so silence is itself a signal the daily launchd job stopped
firing rather than being indistinguishable from "nothing new today".
A run that fails to complete at all (an IP-level block, or any
unhandled exception) sends a different, explicitly-flagged failure
email instead of the routine report.
"""

import argparse
import asyncio
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Set, Tuple

import certifi

# Must run before `import aiohttp` -- see scripts/transcribe_backlog_
# locally.py's own longer comment on this same fix (confirmed live
# 2026-08-21: a fresh Homebrew-Python venv has an empty default SSL trust
# store, and aiohttp caches its default SSLContext at import time).
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

import aiohttp  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms.youtube import (  # noqa: E402
    TARGET_LANGUAGE,
    YOUTUBE_CAPTIONS_DISABLED_MARKER,
    YOUTUBE_VIDEO_UNAVAILABLE_MARKER,
    YouTubeAssetFinder,
)
from app.utils.gov_registry import (  # noqa: E402
    TIER_PINNED,
    page_hints_for,
    resolve_government,
)
from app.utils.vtt_parser import normalize_shouting_caption, unescape_caption_entities  # noqa: E402
from archive.utils.email import (
    send_youtube_transcript_failure,
    send_youtube_transcript_report,
)  # noqa: E402

# Gentler than bulk_ingest.py's 1.5s -- every request here hits YouTube
# from the operator's own home IP, and youtube-transcript-api's docs warn
# that too many requests get even residential IPs temporarily blocked.
# Jittered (see _jittered_delay()) rather than a flat sleep -- a perfectly
# uniform cadence is itself a bot signal; a small random spread is free
# politeness on top of the delay itself.
REQUEST_DELAY_SECONDS = 6.0
REQUEST_DELAY_JITTER_SECONDS = 2.0
INGEST_TIMEOUT = aiohttp.ClientTimeout(
    total=65
)  # matches archive_client.PUSH_TIMEOUT -- tolerates a Render cold start

# --- Rate-limit / IP-block backoff -----------------------------------------
# See docs/investigations/youtube_429_block.md (open as of 2026-08-31) before
# changing any of this. That investigation found something materially
# different from an ordinary rate limit: a burst of YouTube caption-fetch
# calls earned a *sustained* IP-level block that outlived at least 9 minutes
# of idling in one case, and took over a week to clear in another -- with a
# separate isolated, cold, unhurried single request also 429ing on a
# different day. In other words, this is not confirmed to be "wait a few
# minutes and it clears" -- it might be, but nobody has verified that, and
# the same doc explicitly warns: "Do not re-run a bulk YouTube sweep to test
# this... running more only risks extending whatever is causing it."
#
# So the backoff here is deliberately short and bounded, not a long
# retry-forever cooldown loop: two escalating retries of the *same* page
# (30s, then 120s -- roughly 5x and 20x the base per-request delay), and if
# a real block signal (see _is_rate_limit_signal() below) is still happening
# after that, this stops the ENTIRE run and sends the existing failure-email
# alert rather than parking on what might be a multi-day block. A human
# checking that alert can decide whether/when to re-run -- this script
# deliberately does not try to self-heal past this point, since more
# automatic retrying is exactly the behavior the investigation above warns
# against.
#
# Note this is a different code path (youtube-transcript-api, run from a
# residential IP) than the yt-dlp-based 429s the investigation doc's
# original 2026-08-22 finding hit (app/platforms/youtube.py's video
# resolve()) -- this script's own module docstring already establishes that
# youtube-transcript-api has worked reliably from a home connection since
# 2026-08-10. But both ultimately talk to the same YouTube backend, so an
# IP-level block triggered one way plausibly affects the other -- worth
# real caution here even though no block has been confirmed via this
# specific script yet.
RATE_LIMIT_BACKOFF_SECONDS = [30.0, 120.0]

# Not the Archive's own internal ARCHIVE_BASE_URL (its Render URL) --
# emailed links need the real public domain, same distinction
# archive/main.py's own PUBLIC_BASE_URL usage makes for confirm/canonical
# links. Reuses the Archive's existing Resend integration
# (archive/utils/email.py) rather than a second one-off implementation --
# same RESEND_API_KEY/RESEND_FROM_ADDRESS already in the repo's local
# .env for other dev-time email testing.
PUBLIC_BASE_URL = os.environ.get(
    "PUBLIC_BASE_URL", "https://redtaperecordings.com"
).rstrip("/")
REPORT_EMAIL_TO = os.environ.get("YOUTUBE_FETCH_REPORT_EMAIL", "ryan@how-to-adu.com")


def _base_url() -> str:
    return os.environ.get("ARCHIVE_BASE_URL", "").rstrip("/")


def _headers() -> dict:
    token = os.environ.get("ARCHIVE_INGEST_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _jittered_delay(base: float = REQUEST_DELAY_SECONDS) -> float:
    """`base` plus up to REQUEST_DELAY_JITTER_SECONDS of random spread, so
    consecutive requests don't land at a perfectly uniform cadence."""
    return base + random.uniform(0.0, REQUEST_DELAY_JITTER_SECONDS)


def _progress_note(results: List[dict]) -> str:
    """Short 'N ingested, M skipped, K failed so far' string for the abort
    email when a rate-limit backoff exhausts mid-run -- so the alert says
    how much of the run actually completed before it had to stop, not just
    that it stopped."""
    if not results:
        return "No pages were processed before this."
    ingested = sum(1 for r in results if r["status"] == "ingested")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    failed = sum(1 for r in results if r["status"] == "failed")
    return (
        f"{ingested} ingested, {skipped} skipped, {failed} failed "
        f"({len(results)} page(s) processed before stopping)."
    )


def _is_rate_limit_signal(exc: BaseException) -> bool:
    """True for a real YouTube rate-limit/block signal, not an ordinary
    per-video failure (private video, live-not-started, disabled captions,
    removed) -- those are expected noise this queue surfaces regardless and
    must NOT trigger backoff.

    youtube-transcript-api's own `RequestBlocked` (parent of `IpBlocked`)
    already covers every real case confirmed in its source
    (_transcripts.py, this venv's installed copy): an HTTP 429 from
    YouTube's own InnerTube endpoint, a recaptcha challenge page, and the
    "Sign in to confirm you're not a bot" playability status all raise one
    of these two -- so isinstance is a precise check here, not a guess, and
    no separate string-matching (e.g. on "429" or "too many requests") is
    needed on top of it. Matched by class name rather than a top-level
    import so this module stays importable (and its pure functions
    testable, per this file's own __main__ guard comment) without
    youtube-transcript-api installed.
    """
    exc_type = type(exc)
    return any(c.__name__ in ("RequestBlocked", "IpBlocked") for c in exc_type.__mro__)


def snippets_to_segments(snippets) -> List[dict]:
    """Convert youtube-transcript-api snippets (.text/.start/.duration) to
    this app's segment dicts. Pure function, no library import needed --
    also what the tests exercise.

    - Blank/whitespace-only snippets are dropped (real CC1 tracks contain
      them as timing padding, confirmed on a real Minneapolis video).
    - A leading ">>" (a real character here, unlike the literal
      "&gt;&gt;" text normalize_speaker_change_marker() handles in raw
      VTT files) becomes the same "»" marker the rest of the site
      uses for speaker changes.
    - The whole track is then de-shouted via the existing
      normalize_shouting_caption() -- human-typed CC tracks are commonly
      ALL CAPS, same as the Granicus case that function was built for.
    """
    cues = []
    for snippet in snippets:
        text = (snippet.text or "").strip()
        if not text:
            continue
        if text.startswith(">>"):
            text = "» " + text[2:].lstrip()
        cues.append(
            {
                "start": float(snippet.start),
                "end": float(snippet.start) + float(snippet.duration or 0),
                "text": text,
            }
        )
    normalize_shouting_caption(cues)
    # Real gap fixed 2026-08-12: this conversion bypasses parse_vtt()
    # entirely (works from youtube-transcript-api snippets, not raw VTT
    # text), so it never picked up unescape_caption_entities() when that
    # was added there -- if a fetched snippet ever legitimately contains a
    # pre-escaped entity, this closes that gap here too. See its
    # docstring in app/utils/vtt_parser.py for why this is safe to run
    # unconditionally.
    unescape_caption_entities(cues)
    # normalize_shouting_caption()'s sentence-casing only capitalizes at
    # the start of the string or after sentence punctuation -- a leading
    # "» " marker hides the first letter from both. A speaker change
    # genuinely starts a new utterance, so capitalize it explicitly.
    for cue in cues:
        if cue["text"].startswith("» ") and len(cue["text"]) > 2:
            cue["text"] = "» " + cue["text"][2].upper() + cue["text"][3:]
    return cues


# WO-2029 (2026-12-16): which non-English caption languages a government's
# meetings are expected to be in. WO-2005 took a track in ANY language when
# a video had no English one. On 2026-12-14 that saved 7 junk transcripts:
# English meetings whose YouTube auto-captions misheard the speech as Dutch,
# Spanish or Thai (Fridley MN "nl", Dickinson ND "th", ...). A non-English
# track is now kept only when the government is one whose meetings really
# are held in that language; otherwise the page goes to the audio lane
# (Whisper), which hears the audio itself.
#
# Keyed on gov_id (app/utils/gov_registry). Province and state codes are the
# Statistics Canada / Census FIPS codes the ids carry.
_FRENCH_PROVINCES = ("24", "13")  # Quebec, New Brunswick (officially bilingual)
_FRENCH_PROVINCE_ABBRS = ("qc", "nb")
# Ontario is mostly English, so only its French-majority areas: the United
# Counties of Prescott and Russell (census division 3502, every member
# municipality), plus the French-majority northern towns below. Ids checked
# against app/utils/jurisdiction_data/ca_csd.csv. Alfred and Plantagenet
# (ca:csd:3502023) is a real case: two Archive pages with real French
# YouTube captions on 2026-12-16.
_FRENCH_ONTARIO_DIVISIONS = ("3502",)
_FRENCH_ONTARIO_CSDS = frozenset(
    {
        "3548055",  # West Nipissing
        "3556048",  # Smooth Rock Falls
        "3556052",  # Fauquier-Strickland
        "3556056",  # Moonbeam
        "3556066",  # Kapuskasing
        "3556070",  # Val Rita-Harty
        "3556073",  # Opasatika
        "3556076",  # Hearst
        "3556077",  # Mattice-Val Côté
        "3557079",  # Dubreuilville
    }
)
_PUERTO_RICO_FIPS = "72"

# Text in process_one()'s "skipped" detail for such a page. The drip's
# CAPTION_REASON_RULES matches it to send the page to Whisper; a test pins
# the two together. It must not contain "NoTranscriptFound" (that reason
# goes back to the captions lane, not to Whisper).
UNEXPECTED_LANGUAGE_DETAIL = "not a language expected for this government"


def base_language(code: Optional[str]) -> str:
    """ "en-US" -> "en", "fr-CA" -> "fr", None -> ""."""
    return (code or "").replace("_", "-").split("-", 1)[0].strip().lower()


def expected_caption_languages(gov_id: Optional[str]) -> frozenset:
    """The non-English languages a caption track may be in for this
    government (WO-2029). English is always accepted and is not listed.
    An unknown or missing gov_id expects none: a non-English track on a
    page we cannot place goes to Whisper, which costs a download but never
    saves a misheard transcript."""
    parts = (gov_id or "").strip().lower().split(":")
    if len(parts) < 3:
        return frozenset()
    if parts[0] == "ca" and parts[1] in ("csd", "cd", "pr"):
        code = parts[2]
        if code[:2] in _FRENCH_PROVINCES:
            return frozenset({"fr"})
        if code[:2] == "35" and (
            code[:4] in _FRENCH_ONTARIO_DIVISIONS or code in _FRENCH_ONTARIO_CSDS
        ):
            return frozenset({"fr"})
        return frozenset()
    if parts[0] == "us" and parts[1] in ("place", "county", "cousub", "state", "sd"):
        return frozenset({"es"}) if parts[2][:2] == _PUERTO_RICO_FIPS else frozenset()
    # Minted ids: rtr:ca:qc:<name>, rtr:us:pr:<name>.
    if parts[0] == "rtr" and parts[1] == "ca" and parts[2] in _FRENCH_PROVINCE_ABBRS:
        return frozenset({"fr"})
    if parts[0] == "rtr" and parts[1] == "us" and parts[2] == "pr":
        return frozenset({"es"})
    return frozenset()


class UnexpectedCaptionLanguage(Exception):
    """Every caption track on the video is in a language this government's
    meetings are not held in (WO-2029). `languages` lists their codes;
    `tracks` holds the track objects, in the library's order (human-made
    first), so the caller can read the first one's text."""

    def __init__(self, languages: List[str], tracks: Optional[list] = None):
        self.languages = languages
        self.tracks = tracks or []
        super().__init__(", ".join(languages))


# WO-2029 follow-up (2026-12-16): YouTube's language label can be wrong.
# Two real pages had readable English text under a "ru" label (Clinton
# County's meeting-c9c769, rochelle-park-township-nj): the only Cyrillic in
# them was sound tags such as "[откашливается]" ("clears throat"). So when
# the label is unexpected, the text of that one track is read before the
# page goes to Whisper.
#
# The test: drop [bracketed] sound tags, then count what share of the words
# are common English function words. The list leaves out words that are
# also common in Spanish, French, Dutch or Italian ("a", "no", "in", "is",
# "de", "me"), so a real Spanish track does not score. Measured on the
# real stored segments of the 10 WO-2029 pages, whole track (2026-12-16;
# tests/fixtures/youtube_drip/wo2029_caption_text_samples.json keeps a
# 60-segment sample of each):
#   English under a "ru" label: 0.372 and 0.379 (6,300 and 6,533 words)
#   Misheard "nl"/"es"/"th" tracks: Fridley's Dutch-English mix 0.155;
#     the other six 0.000-0.005, three of them under 50 words
#   Real Spanish (Astoria School District): 0.045
# Every 60-segment window keeps the same split (English 0.355-0.408, the
# rest 0.181 at most), so 0.25 sits between them with room on both sides.
# ENGLISH_TEXT_MIN_WORDS keeps a track of a few sound tags and stray
# letters from passing.
ENGLISH_FUNCTION_WORDS = frozenset(
    (
        "the and of to that this with it for you we are was were have has had "
        "be been not they will would our your what there can all if from about "
        "which their them these those because just going here do did does "
        "should could my he she his her its"
    ).split()
)
ENGLISH_TEXT_MIN_SHARE = 0.25
ENGLISH_TEXT_MIN_WORDS = 50
_SOUND_TAG = re.compile(r"\[[^\]]*\]")
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def english_word_share(segments: List[dict]) -> Tuple[float, int]:
    """(share of words that are ENGLISH_FUNCTION_WORDS, word count), after
    dropping [bracketed] sound tags. Pure, no request."""
    text = _SOUND_TAG.sub(" ", " ".join(s.get("text") or "" for s in segments))
    words = _WORD.findall(text.lower())
    if not words:
        return 0.0, 0
    hits = sum(1 for w in words if w in ENGLISH_FUNCTION_WORDS)
    return hits / len(words), len(words)


def looks_like_english(segments: List[dict]) -> bool:
    share, count = english_word_share(segments)
    return count >= ENGLISH_TEXT_MIN_WORDS and share >= ENGLISH_TEXT_MIN_SHARE


def pick_transcript(transcript_list, expected_languages=frozenset()):
    """The track to fetch from a youtube-transcript-api TranscriptList.

    In order, human-made before generated within each step (the library
    lists manual tracks first):
      1. `find_transcript(("en",))`, exactly as before WO-2005.
      2. Any English variant ("en-US", "en-CA", "en-GB").
      3. WO-2005/WO-2029: a track whose language is in
         `expected_languages` (see expected_caption_languages()). WO-2005
         took any language here; 51 of 84 stuck pages on 2026-12-14 were
         mostly Quebec meetings with French tracks, which this still takes.
    Raises UnexpectedCaptionLanguage when tracks exist but none passes,
    and re-raises NoTranscriptFound when the list is empty.

    Picking makes no request; the caller's `.fetch()` makes the one it
    always made."""
    try:
        return transcript_list.find_transcript((TARGET_LANGUAGE,))
    except Exception as e:
        if type(e).__name__ != "NoTranscriptFound":
            raise
        tracks = list(transcript_list)
        for transcript in tracks:
            if base_language(transcript.language_code) == TARGET_LANGUAGE:
                return transcript
        for transcript in tracks:
            if base_language(transcript.language_code) in expected_languages:
                return transcript
        if tracks:
            raise UnexpectedCaptionLanguage(
                [t.language_code for t in tracks], tracks
            ) from None
        raise


def fetch_transcript(video_id: str, expected_languages=frozenset()):
    """Returns (segments, language_code). Lazy-imports the library so the
    conversion logic above stays testable without it installed. Same
    requests as the library's own fetch(): list, then one track.

    WO-2029 follow-up: when every track's label is unexpected, the first
    track (human-made first) is fetched anyway -- the one fetch WO-2005's
    code made -- and its text decides (looks_like_english()). English text
    is kept with language "en"; anything else raises UnexpectedCaptionLanguage
    and the page goes to Whisper. Never more than one track is fetched."""
    from youtube_transcript_api import YouTubeTranscriptApi

    return pick_and_fetch(YouTubeTranscriptApi().list(video_id), expected_languages)


def pick_and_fetch(transcript_list, expected_languages=frozenset()):
    """fetch_transcript() after the list request. Split out so tests can
    drive it with a fake list; makes exactly one `.fetch()` call."""
    try:
        track = pick_transcript(transcript_list, expected_languages)
    except UnexpectedCaptionLanguage as e:
        if not e.tracks:
            raise
        segments = snippets_to_segments(e.tracks[0].fetch().snippets)
        if looks_like_english(segments):
            return segments, TARGET_LANGUAGE
        raise
    transcript = track.fetch()
    return snippets_to_segments(transcript.snippets), transcript.language_code


# WO-2029: GET /internal/transcript-wanted sends no gov_id for YouTube pages
# (its YouTube shape is kept unchanged on purpose, see crud.py), but
# GET /internal/transcription-backlog does, for every page missing a good
# transcript. Read it at most once per GOV_ID_CACHE_SECONDS, plus once more
# for a slug it did not have (a page the feed lane just created), at most
# every GOV_ID_MISS_REFRESH_SECONDS. No YouTube request.
#
# WO-2075 (2026-12-29): a slug missing from the read is NOT a page with no
# gov_id. The drip's feed lane makes a page and its captions lane checks it
# about 4 minutes later; with a 15-minute miss refresh the new slug was not
# in the cache yet, so a Quebec page's French track was judged against no
# government and sent to Whisper (41 pages by 2026-12-28, e.g.
# carignan-qc-2026-08-05-...). Now a miss re-reads at most once a minute,
# then uses the page's `fed_gov_id` (the drip's own record of the Archive's
# gov_id when it fed the page), then defers the page (GovIdPending). Only a
# slug the read lists with a null gov_id, or one still missing after
# GOV_ID_WAIT_MAX_SECONDS, counts as truly unknown.
GOV_ID_CACHE_SECONDS = 6 * 3600
GOV_ID_MISS_REFRESH_SECONDS = 60
GOV_ID_WAIT_MAX_SECONDS = 6 * 3600
GOV_ID_PENDING_DETAIL = "gov_id not in the transcription backlog yet"
_gov_id_cache: dict = {"at": 0.0, "by_slug": {}}
# slug -> when its first miss was seen, for a caller that does not keep its
# own record in page["gov_id_wait_since"] (the standalone run).
_gov_id_waiting: dict = {}


class GovIdPending(Exception):
    """The page's slug is not in the transcription-backlog read yet (WO-2075).
    `since` is when the first miss was seen."""

    def __init__(self, slug: str, since: float):
        super().__init__(f"{slug}: {GOV_ID_PENDING_DETAIL}")
        self.slug = slug
        self.since = since


async def _fetch_gov_ids(session: aiohttp.ClientSession) -> dict:
    async with session.get(
        f"{_base_url()}/internal/transcription-backlog",
        headers=_headers(),
        params={"include_resting": "true"},
        timeout=aiohttp.ClientTimeout(total=600),
    ) as response:
        if response.status != 200:
            text = await response.text()
            raise RuntimeError(
                f"transcription-backlog failed ({response.status}): {text[:300]}"
            )
        data = await response.json()
    return {
        p["slug"]: p.get("gov_id") for p in data.get("pages") or [] if p.get("slug")
    }


async def page_gov_id(session: aiohttp.ClientSession, page: dict) -> Optional[str]:
    """The page's gov_id: from the page itself when it carries the key,
    else from the cached transcription-backlog read above. A read failure
    raises, so the caller retries later rather than judging a French
    Quebec track without knowing the page is in Quebec.

    WO-2075: a slug the read does not list falls back to page["fed_gov_id"]
    if set, else raises GovIdPending until GOV_ID_WAIT_MAX_SECONDS after its
    first miss (page["gov_id_wait_since"], else this module's own record),
    and only then returns None."""
    if "gov_id" in page:
        return page.get("gov_id")
    slug = page.get("slug")
    now = time.time()
    age = now - _gov_id_cache["at"]
    stale = age > GOV_ID_CACHE_SECONDS
    missing = slug not in _gov_id_cache["by_slug"] and age > GOV_ID_MISS_REFRESH_SECONDS
    if stale or missing:
        _gov_id_cache["by_slug"] = await _fetch_gov_ids(session)
        _gov_id_cache["at"] = now
    if slug in _gov_id_cache["by_slug"]:
        _gov_id_waiting.pop(slug, None)
        return _gov_id_cache["by_slug"][slug]
    if page.get("fed_gov_id"):
        _gov_id_waiting.pop(slug, None)
        return page["fed_gov_id"]
    since = page.get("gov_id_wait_since") or _gov_id_waiting.setdefault(slug, now)
    if now - since >= GOV_ID_WAIT_MAX_SECONDS:
        _gov_id_waiting.pop(slug, None)
        return None
    raise GovIdPending(slug, since)


def _classify_transcript_api_failure(exc: BaseException) -> Optional[str]:
    """Returns the transcript_warnings PERMANENT-failure marker to record
    for a real youtube-transcript-api failure, or None if `exc` isn't one
    of the confirmed-permanent exception types below (WO-135, 2026-09-09).
    A rate-limit/block signal (_is_rate_limit_signal() above) is handled
    entirely separately, before this is ever reached -- see process_one().

    Matched by class name (not isinstance/import) for the same reason
    _is_rate_limit_signal() is: this module stays importable, and its
    pure functions stay testable, without youtube-transcript-api
    installed. Confirmed live against youtube_transcript_api._errors (this
    venv's installed copy) -- all three are real, distinct subclasses of
    its shared `CouldNotRetrieveTranscript`, not made up:

      * TranscriptsDisabled -- "Subtitles are disabled for this video."
        Real, observed count: 8 of the first 15 permanent failures the
        day this was built (see this module's own top docstring).
      * VideoUnavailable -- "The video is no longer available." 3 of 15.
      * VideoUnplayable -- "The video is unplayable for the following
        reason: {reason}", 4 of 15. `reason` uses this library's own
        vocabulary, not yt-dlp's (a different InnerTube recipe -- see
        this module's top docstring) -- checked for the one confirmed
        transient shape (a scheduled stream that hasn't started, same
        "will begin in" phrasing app/platforms/youtube.py's
        _is_permanently_gone() already guards against for the separate
        yt-dlp error vocabulary) before treating it as permanent.

    NoTranscriptFound (a real language-mismatch case, not covered here)
    is deliberately excluded: it means captions exist in some OTHER
    language, which is a different, already-handled outcome (see
    snippets_to_segments()'s docstring), not a permanent "never fetchable"
    one.
    """
    name = type(exc).__name__
    if name == "TranscriptsDisabled":
        return YOUTUBE_CAPTIONS_DISABLED_MARKER
    if name in ("VideoUnavailable", "VideoUnplayable"):
        reason = f"{getattr(exc, 'reason', '') or ''} {exc}".lower()
        if "will begin in" in reason:
            return None
        return YOUTUBE_VIDEO_UNAVAILABLE_MARKER
    return None


def _restrict_to_slugs(pages: List[dict], slugs_file: Optional[Path]) -> List[dict]:
    """Narrow the transcript-wanted queue to --slugs-file, if given.

    Filters the queue the Archive already returned rather than asking for
    those slugs directly -- there's no per-slug lookup on
    /internal/transcript-wanted, and this keeps the same "still surveyed,
    paced and reported exactly like a full run" property scripts/
    backfill_meeting_cards.py's own --slugs-file established. A slug in
    the file that isn't in the queue (already has a good transcript, not
    YouTube, or just a typo) is reported rather than silently ignored.
    """
    if not slugs_file:
        return pages
    wanted: Set[str] = {
        line.strip()
        for line in slugs_file.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    kept = [p for p in pages if p.get("slug") in wanted]
    missing = wanted - {p.get("slug") for p in kept}
    print(
        f"--slugs-file {slugs_file}: {len(wanted)} slug(s) requested, {len(kept)} found in the queue."
    )
    if missing:
        print(
            f"  not in transcript-wanted queue ({len(missing)}): {', '.join(sorted(missing))}"
        )
    return kept


async def _get_wanted(session: aiohttp.ClientSession) -> List[dict]:
    async with session.get(
        f"{_base_url()}/internal/transcript-wanted",
        headers=_headers(),
        timeout=INGEST_TIMEOUT,
    ) as response:
        if response.status != 200:
            text = await response.text()
            raise RuntimeError(
                f"transcript-wanted failed ({response.status}): {text[:300]}"
            )
        data = await response.json()
        return data.get("pages", [])


async def _ingest(
    session: aiohttp.ClientSession, payload: dict, input_url_normalized: str
) -> Optional[dict]:
    body = dict(payload)
    body["input_url_normalized"] = input_url_normalized
    async with session.post(
        f"{_base_url()}/internal/ingest",
        json=body,
        headers=_headers(),
        timeout=INGEST_TIMEOUT,
    ) as response:
        if response.status == 200:
            return await response.json()
        text = await response.text()
        raise RuntimeError(f"ingest failed ({response.status}): {text[:300]}")


async def _record_video_status(
    session: aiohttp.ClientSession,
    slug: str,
    *,
    transcript_marker: Optional[str] = None,
    video_marker: Optional[str] = None,
) -> bool:
    """POST /internal/pages/{slug}/video-status -- WO-135, 2026-09-09. See
    archive/db/crud.py's record_youtube_video_status() docstring for why
    this exists as its own write instead of going through POST
    /internal/ingest (that path only ever touches a TranscriptVersion `if
    segments:`, and a permanent failure has none).

    Best-effort: unlike a real rate-limit/block signal (which aborts the
    whole run -- see _is_rate_limit_signal()'s own reasoning), a failure
    writing this bookkeeping marker is logged and the run continues --
    the page simply gets re-checked (and, if still permanently failing,
    re-attempted to record) on tomorrow's run instead. Returns True on a
    confirmed write, False otherwise, so the caller's own report line can
    say honestly whether this page will actually stop being re-queued.
    """
    body = {}
    if transcript_marker:
        body["transcript_marker"] = transcript_marker
    if video_marker:
        body["video_marker"] = video_marker
    if not body:
        return True
    try:
        async with session.post(
            f"{_base_url()}/internal/pages/{slug}/video-status",
            json=body,
            headers=_headers(),
            timeout=INGEST_TIMEOUT,
        ) as response:
            if response.status == 200:
                return True
            text = await response.text()
            print(
                f"  WARNING: video-status write failed for {slug} "
                f"({response.status}): {text[:200]}",
                file=sys.stderr,
            )
            return False
    except Exception as e:
        print(
            f"  WARNING: video-status write raised for {slug}: {type(e).__name__}: {e}",
            file=sys.stderr,
        )
        return False


async def _promote(session: aiohttp.ClientSession, slug: str, version_id: int) -> dict:
    """POST /internal/transcript-version/promote -- makes `version_id` the
    page's default TranscriptVersion. Real gap fixed 2026-08-16 (WO-15,
    BACKLOG.md): since the transcript-wanted queue now also surfaces pages
    whose default is present-but-garbled (not just missing entirely -- see
    list_youtube_pages_missing_transcripts()'s docstring), a fresh push for
    those does NOT automatically become the page's default -- the current
    default already has segments+language, so archive/db/crud.py's
    _is_real_improvement() declines to auto-promote (deliberately narrow,
    to avoid unpredictably flip-flopping the default). Unlike
    scripts/transcribe_backlog_locally.py's opt-in --promote (a Whisper
    audio re-transcription, quality varies, worth a human's say-so), a
    genuinely-fetched real YouTube caption track is unconditionally more
    trustworthy than whatever's already flagged bad, so this script always
    promotes rather than gating it behind a flag. Never demotes the old
    version out of existence -- promote_transcript_version()'s own
    docstring: it stays reachable via `?version=`, this only flips which
    one is_default. A no-op (not an error) when the pushed version was
    already the default (e.g. the original "no transcript at all" case,
    where ingest_resolution() already made it the default at creation).

    Passes clear_warnings=True: real gap fixed 2026-08-20 -- ingest_resolution()
    dedupes by content hash, so when this script re-fetches the same
    underlying caption track (via youtube-transcript-api, a different
    library than whatever originally resolved the page), it reuses the
    existing version row rather than creating a fresh one -- meaning any
    stale garbled/hallucination warning on it survived promotion until
    now, despite that being exactly the "trust this over whatever's
    already there" case described above. See
    manually_promote_transcript_version()'s docstring for the confirmed
    example (nashua-2025-05-28-committee-on-infrastructure).
    """
    async with session.post(
        f"{_base_url()}/internal/transcript-version/promote",
        json={"slug": slug, "version_id": version_id, "clear_warnings": True},
        headers=_headers(),
        timeout=INGEST_TIMEOUT,
    ) as response:
        if response.status == 200:
            return await response.json()
        text = await response.text()
        raise RuntimeError(f"promote failed ({response.status}): {text[:300]}")


def details_payload(page: dict, details: dict, gov_id: Optional[str]) -> dict:
    """WO-2084: the ingest body that names an unnamed page. A page that has a
    real government keeps it. Otherwise a filing rule for the channel sends
    its gov_id; with no rule, only the channel's own name goes, and the
    Archive decides as it does for any YouTube page."""
    payload = {
        "platform": page["platform"],
        "source_url": page["source_url_normalized"],
        "external_id": page.get("external_id"),
        "video_url": page.get("video_url"),
        "video_format": "youtube",
        **details,
    }
    if gov_id and not gov_id.startswith("rtr:unknown:"):
        payload.pop("jurisdiction", None)
        return payload
    match = resolve_government(
        details.get("jurisdiction"),
        tenant_host="www.youtube.com",
        page_hints=page_hints_for(
            page["platform"],
            page.get("external_id"),
            channel=details.get("video_channel"),
        ),
    )
    if match.tier == TIER_PINNED and match.gov_id:
        payload["gov_id"] = match.gov_id
    return payload


async def _fill_page_details(
    session: aiohttp.ClientSession,
    page: dict,
    details: dict,
    gov_id: Optional[str],
    *,
    dry_run: bool,
) -> None:
    """Best effort: a refusal is printed, and the captions still go on."""
    payload = details_payload(page, details, gov_id)
    shown = {k: payload.get(k) for k in ("title", "date", "gov_id", "video_channel")}
    if dry_run:
        print(f"  [dry-run] would name {page.get('slug')}: {shown}")
        return
    try:
        await _ingest(session, payload, page["source_url_normalized"])
    except Exception as e:
        print(
            f"  WARNING: could not name {page.get('slug')}: {type(e).__name__}: {e}",
            file=sys.stderr,
        )
        return
    page["title"] = details["title"]
    print(f"  named {page.get('slug')}: {shown}")


async def process_one(
    session: aiohttp.ClientSession, page: dict, *, dry_run: bool
) -> dict:
    """Returns {"slug", "status": "ingested"|"skipped"|"failed", "detail"}."""
    slug = page.get("slug", "?")
    video_id = YouTubeAssetFinder.extract_video_id(page.get("video_url") or "")
    if not video_id:
        return {
            "slug": slug,
            "status": "failed",
            "detail": f"no video id in video_url={page.get('video_url')!r}",
        }

    # WO-2029: read before any YouTube request (the precheck below is one),
    # so a failure here costs none.
    try:
        gov_id = await page_gov_id(session, page)
    except GovIdPending as e:
        # WO-2075: no YouTube request, no Archive write. The caller tries
        # this page again later; the drip keeps it on the captions list.
        waited = max(0, int((time.time() - e.since) / 60))
        return {
            "slug": slug,
            "status": "deferred",
            "detail": (
                f"{GOV_ID_PENDING_DETAIL} (waited {waited} min of "
                f"{GOV_ID_WAIT_MAX_SECONDS // 3600} h); will try again"
            ),
            "wait_since": e.since,
        }

    # WO-135, 2026-09-09: one metadata-only yt-dlp call -- zero
    # rate-limit/request cost against youtube-transcript-api's own budget,
    # since no captions are actually downloaded here (see
    # YouTubeAssetFinder.check_permanent_failure()'s own docstring) --
    # BEFORE ever attempting a real transcript fetch below. Catches the
    # common case up front so a page already confirmed permanently broken
    # never even reaches the rate-limited request that would just fail
    # identically (and did, every day, before this existed -- see this
    # module's top docstring for the real counts that motivated this).
    # A row without the key says nothing about the title, so it is left alone.
    if "title" not in page or (page["title"] or "").strip():
        precheck_transcript_marker, precheck_video_marker = (
            YouTubeAssetFinder.check_permanent_failure(video_id)
        )
    else:
        # WO-2084: someone added this link on the site, and YouTube blocked
        # our server, so the page has no title, date or government. This
        # same check holds all three.
        details: dict = {}
        precheck_transcript_marker, precheck_video_marker = (
            YouTubeAssetFinder.check_permanent_failure(video_id, details)
        )
        if details.get("title"):
            await _fill_page_details(session, page, details, gov_id, dry_run=dry_run)
    # Real, confirmed-live case found probing all 96 real no-transcript
    # pages 2026-09-09 (video id 5IoXmnqr72Y): embedding disabled and
    # captions disabled are INDEPENDENT facts -- that page has real
    # automatic_captions available despite playable_in_embed being False.
    # So a video_marker alone (no transcript_marker) is recorded for
    # visibility but must NOT skip the real transcript attempt below --
    # only a confirmed transcript_marker means there is nothing left to
    # fetch.
    if precheck_video_marker and not dry_run:
        await _record_video_status(session, slug, video_marker=precheck_video_marker)
    if precheck_transcript_marker:
        recorded = True
        if not dry_run:
            recorded = await _record_video_status(
                session,
                slug,
                transcript_marker=precheck_transcript_marker,
            )
        outcome = (
            "will never be re-queued"
            if recorded
            else "FAILED TO RECORD marker, will be retried tomorrow"
        )
        prefix = "[dry-run] would record" if dry_run else "recorded"
        return {
            "slug": slug,
            "status": "skipped",
            "detail": (
                f"{prefix} permanent failure via yt-dlp metadata "
                f"({precheck_transcript_marker}) -- {outcome}"
            ),
        }

    try:
        # fetch_transcript is synchronous (the library has no async API);
        # fine for a sequential local batch script.
        segments, language = fetch_transcript(
            video_id, expected_caption_languages(gov_id)
        )
    except UnexpectedCaptionLanguage as e:
        # Nothing is written to the Archive: the page stays on the
        # transcript-wanted list for the audio lane (Whisper), and the
        # drip's captions_done keeps the captions lane from asking again.
        return {
            "slug": slug,
            "status": "skipped",
            "detail": (
                f"captions only in {', '.join(e.languages)} and the text is "
                f"not English, {UNEXPECTED_LANGUAGE_DETAIL} (gov_id={gov_id}); "
                "left for the audio lane"
            ),
        }
    except Exception as e:
        # IpBlocked/RequestBlocked mean every further request will fail
        # too -- let the caller abort the whole run rather than burning
        # through the queue generating identical failures.
        if type(e).__name__ in ("IpBlocked", "RequestBlocked"):
            raise
        permanent_marker = _classify_transcript_api_failure(e)
        if permanent_marker:
            recorded = True
            if not dry_run:
                recorded = await _record_video_status(
                    session, slug, transcript_marker=permanent_marker
                )
            outcome = (
                "will never be re-queued"
                if recorded
                else "FAILED TO RECORD marker, will be retried tomorrow"
            )
            prefix = "[dry-run] would record" if dry_run else "recorded"
            return {
                "slug": slug,
                "status": "skipped",
                "detail": (
                    f"{prefix} permanent failure via youtube-transcript-api "
                    f"({type(e).__name__}: {str(e)[:150]}) -- {outcome}"
                ),
            }
        return {
            "slug": slug,
            "status": "failed",
            "detail": f"{type(e).__name__}: {str(e)[:200]}",
        }

    if not segments:
        return {
            "slug": slug,
            "status": "skipped",
            "detail": "transcript fetch returned no usable segments",
        }

    if dry_run:
        return {
            "slug": slug,
            "status": "skipped",
            "detail": f"[dry-run] would push {len(segments)} segments (language={language}) for video {video_id}",
        }

    payload = {
        # Identity fields exactly as the queue returned them, so
        # _find_or_create_page() matches the existing page instead of
        # creating a duplicate. title/date/jurisdiction/agenda_items are
        # deliberately omitted -- ingest keeps the page's existing values
        # for anything the payload doesn't provide.
        "platform": page["platform"],
        "source_url": page["source_url_normalized"],
        "external_id": page.get("external_id"),
        "video_url": page.get("video_url"),
        "video_format": "youtube",
        "segments": segments,
        "transcript_language": language,
    }
    response = await _ingest(session, payload, page["source_url_normalized"])
    page_url = response.get("url", "")
    version_id = response.get("version_id")
    promote_detail = ""
    if version_id is not None:
        await _promote(session, response.get("slug", slug), version_id)
        promote_detail = " (promoted to default)"
    return {
        "slug": slug,
        "status": "ingested",
        "detail": f"{len(segments)} segments (language={language}) -> {page_url}{promote_detail}",
        # Only meaningful for status=="ingested" -- consumed by
        # send_youtube_transcript_report() to build the email's list,
        # kept out of "detail" (the console/log string) since a plain
        # string is all that needs.
        "title": page.get("title") or slug,
        "page_url": f"{PUBLIC_BASE_URL}{page_url}" if page_url else PUBLIC_BASE_URL,
        "segment_count": len(segments),
    }


async def _notify_failure(dry_run: bool, error_message: str) -> None:
    print(f"\nABORTING: {error_message}", file=sys.stderr)
    if dry_run:
        return
    # Best-effort -- send_youtube_transcript_failure() already catches and
    # logs its own errors rather than raising (see archive/utils/email.py's
    # _send()), so a Resend outage on top of everything else still just
    # falls through to the log file, not a second crash.
    await send_youtube_transcript_failure(REPORT_EMAIL_TO, error_message=error_message)


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and report, but don't actually push",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Process at most this many pages"
    )
    parser.add_argument(
        "--slugs-file",
        type=Path,
        default=None,
        help="Process only the slugs listed in this file, one per line "
        "(blank lines and '#' comments ignored), instead of the full "
        "transcript-wanted queue. For a targeted run (e.g. a pre-vetted "
        "identity-checked list) without touching the selection logic "
        "that builds the queue itself.",
    )
    args = parser.parse_args()

    if not _base_url():
        await _notify_failure(
            args.dry_run, "ARCHIVE_BASE_URL is not set (check the repo's .env)."
        )
        sys.exit(1)
    if not os.environ.get("ARCHIVE_INGEST_TOKEN"):
        await _notify_failure(
            args.dry_run, "ARCHIVE_INGEST_TOKEN is not set (check the repo's .env)."
        )
        sys.exit(1)

    # Everything past this point can fail in ways worth a real alert --
    # the Archive being unreachable, an unexpected exception, or (via the
    # `raise` in process_one() below) an IP-level block -- so the whole
    # body runs under one try/except rather than letting any of those
    # surface only as a silent non-zero exit in a log file nobody's
    # watching live.
    try:
        async with aiohttp.ClientSession() as session:
            pages = await _get_wanted(session)
            pages = _restrict_to_slugs(pages, args.slugs_file)
            if args.limit is not None:
                pages = pages[: args.limit]
            if not pages:
                print("Transcript-wanted queue is empty -- nothing to do.")
                if not args.dry_run:
                    await send_youtube_transcript_report(
                        REPORT_EMAIL_TO, ingested=[], skipped=[], failed=[]
                    )
                return

            print(
                f"{'[DRY RUN] ' if args.dry_run else ''}{len(pages)} page(s) wanting transcripts on {_base_url()}...\n"
            )

            # Wall-clock timestamps on each line matter here specifically
            # because this is meant to run unattended (see the launchd job
            # in scripts/com.redtaperecordings.fetch-youtube-transcripts.plist)
            # -- the only way to see *when* something happened is the log
            # file, not someone watching the terminal live. Per-item timing
            # exists to answer a real question asked before this was
            # built: fetching an already-generated caption track is one
            # API call, not audio processing, so run time is independent
            # of the meeting's actual length -- these numbers are the
            # actual proof of that, not an estimate.
            run_start = time.monotonic()
            results = []
            backoff_events = 0
            for i, page in enumerate(pages):
                item_start = time.monotonic()
                # Bounded retry of THIS SAME page on a real rate-limit/block
                # signal -- see RATE_LIMIT_BACKOFF_SECONDS's own comment for
                # why this is short and bounded rather than a long
                # retry-forever cooldown loop (docs/investigations/
                # youtube_429_block.md). block_attempt indexes into
                # RATE_LIMIT_BACKOFF_SECONDS; once it runs out, the whole
                # run stops (same as the previous unconditional-abort
                # behavior this replaces), it just isn't the FIRST block
                # signal that triggers it anymore.
                block_attempt = 0
                while True:
                    try:
                        result = await process_one(session, page, dry_run=args.dry_run)
                        break
                    except Exception as e:
                        if not _is_rate_limit_signal(e):
                            await _notify_failure(
                                args.dry_run,
                                f"{type(e).__name__}: {str(e)[:300]} "
                                "(not a recognized rate-limit signal -- aborting rather than "
                                "guessing at a backoff)",
                            )
                            sys.exit(1)
                        if block_attempt >= len(RATE_LIMIT_BACKOFF_SECONDS):
                            await _notify_failure(
                                args.dry_run,
                                f"{type(e).__name__}: {str(e)[:300]} -- still hitting a YouTube "
                                f"rate-limit/block signal after {block_attempt} backoff retr"
                                f"{'y' if block_attempt == 1 else 'ies'} on {page.get('slug', '?')}. "
                                "Stopping the whole run here rather than continuing to retry -- "
                                "see docs/investigations/youtube_429_block.md, this may be a "
                                "sustained IP-level block that outlasts minutes (one confirmed "
                                "case took over a week to clear), so keeping this run alive to "
                                "poll it would itself be the kind of repeated hammering that "
                                f"investigation warns against. {_progress_note(results)}",
                            )
                            sys.exit(1)
                        delay = RATE_LIMIT_BACKOFF_SECONDS[block_attempt]
                        block_attempt += 1
                        backoff_events += 1
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] [BACKOFF ] "
                            f"{page.get('slug', '?')}: {type(e).__name__} looks like a real "
                            f"YouTube rate-limit/block signal (not an ordinary per-video "
                            f"failure) -- backing off {delay:.0f}s before retrying this same "
                            f"page (attempt {block_attempt}/{len(RATE_LIMIT_BACKOFF_SECONDS)})"
                        )
                        await asyncio.sleep(delay)
                elapsed = time.monotonic() - item_start
                results.append(result)
                timestamp = datetime.now().strftime("%H:%M:%S")
                print(
                    f"[{timestamp}] [{result['status'].upper():8}] {result['slug']} ({elapsed:.1f}s)\n"
                    f"           {result['detail']}"
                )
                if i < len(pages) - 1:
                    await asyncio.sleep(_jittered_delay())

            total_elapsed = time.monotonic() - run_start
            if backoff_events:
                print(
                    f"\n{backoff_events} rate-limit backoff event(s) occurred during this run "
                    "(see BACKOFF lines above) -- the run still completed, but this is worth "
                    "noting in docs/investigations/youtube_429_block.md if it happens again."
                )
            ingested = [r for r in results if r["status"] == "ingested"]
            skipped = [r for r in results if r["status"] == "skipped"]
            failed = [r for r in results if r["status"] == "failed"]
            deferred = [r for r in results if r["status"] == "deferred"]
            avg = (
                f", {total_elapsed / len(results):.1f}s/page average" if results else ""
            )
            print(
                f"\n{len(ingested)} ingested, {len(skipped)} skipped, {len(failed)} failed, "
                f"{len(deferred)} deferred (of {len(pages)} queued) "
                f"in {total_elapsed:.1f}s{avg}."
            )

            if not args.dry_run:
                await send_youtube_transcript_report(
                    REPORT_EMAIL_TO, ingested=ingested, skipped=skipped, failed=failed
                )
    except Exception as e:
        await _notify_failure(args.dry_run, f"{type(e).__name__}: {str(e)[:300]}")
        sys.exit(1)


if __name__ == "__main__":
    # Deliberately not called at module level -- this file is also
    # imported for snippets_to_segments() alone (tests/test_fetch_
    # youtube_transcripts.py), and load_dotenv() firing as an import side
    # effect raced against other test files' own os.environ.setdefault()
    # calls for ARCHIVE_INGEST_TOKEN, depending on pytest's collection
    # order -- a real, confirmed flake (see BACKLOG_DONE.md).
    load_dotenv()
    asyncio.run(main())

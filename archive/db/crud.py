import asyncio
import csv
import hashlib
import logging
import math
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Set
from urllib.parse import parse_qsl, urlparse

from sqlalchemy import (
    Text,
    and_,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from app.utils.gov_registry import (
    TIER_BLANK,
    TIER_PINNED,
    TIER_UNRESOLVED,
    TIER_UNVERIFIED,
    GovernmentMatch,
    is_multi_gov_host,
    page_hints_for,
    resolve_government,
    state_suffix_from_text,
)
from app.utils.gov_registry.classify import NON_PLACE_TYPES
from app.utils.gov_registry import display_name as gov_display_name
from app.utils.gov_registry import government_for_id as registry_government_for_id
from app.utils.gov_registry.registry import consolidated as registry_consolidated
from app.utils.gov_registry import governments as registry_governments
from app.utils.gov_registry import hub_slug as gov_hub_slug
from app.utils.gov_registry import state_gov_id
from app.utils.jurisdiction_enrich import finalize_jurisdiction
from app.utils.meeting_dates import best_meeting_date
from app.utils.school_body_check import council_body_in_school_meeting
from app.utils.video_titles import is_file_name_title, page_title_for_video
from app.platforms.youtube_ids import extract_video_id as _extract_youtube_video_id

# WO-1065: the substring app/platforms/embedded_captions.py's resolve-time
# probe writes into transcript_warnings when a video has real captions
# baked into its own stream (CEA-608) that haven't been extracted yet.
# Only the constant is imported here -- extract_embedded_captions() itself
# (ffmpeg/aiohttp work) is never called from archive/, only duck-typed and
# invoked by worker/main.py, so importing this name doesn't pull any heavy
# per-request work into the Archive process.
from app.platforms.embedded_captions import EMBEDDED_CAPTIONS_MARKER
from app.platforms.failure_labels import (
    HUMAN_CHECK,
    ROBOTS_TXT,
    TOO_SLOW,
    TRY_LATER,
    UNKNOWN,
    WRONG_LANE,
    label_of,
    retry_wait,
)
from app.platforms.lanes import RENDER, lane_for
from app.utils.vtt_parser import caption_text_is_sparse

from ..utils.date_status import (
    iso_meeting_date,
    meeting_date_html,
    meeting_date_status,
)
from ..utils.jurisdiction_format import (
    US_50_STATE_ABBRS,
    US_STATE_ABBR_TO_NAME,
    format_jurisdiction_display,
    is_canadian_abbr,
    jurisdiction_hub_slug,
    jurisdiction_search_terms,
    match_us_state_or_province,
    normalize_state_suffix,
    state_abbr_from_jurisdiction,
    state_abbrs_from_jurisdiction,
    state_slug_from_abbr,
)
from ..utils.gov_groups import GROUP_LABELS, GROUP_ORDER, group_for_page
from ..utils.language import detect_language_from_texts
from ..utils.search import (
    _fuzzy_threshold,
    _levenshtein,
    compute_search_corpus,
    find_matching_segment,
    find_snippet,
    matches,
    parse_query,
    tokenize,
)
from ..utils.slugify import build_base_slug, random_suffix
from ..utils.suspicious_source import suspicious_source_reason
from ..utils.transcript_export import to_srt
from ..utils.video_formats import AUDIO_ONLY_VIDEO_FORMATS, IFRAME_EMBED_VIDEO_FORMATS
from ..utils.highlights import compute_highlight_payload, display_text
from ..topics import (
    TOPICS,
    TOPICS_BY_SLUG,
    TOPICS_VERSION,
    any_topic_pattern,
)
from ..utils.highlights import highlight_html
from ..utils.transcription_quality import (
    detect_hallucination_warnings,
    trim_short_repetition_loops,
)
from ..utils.url_normalize import normalize_url
from ..utils.context_links import (
    CONTEXT_SUMMARY_MAX,
    CONTEXT_TITLE_MAX,
    MATCH_KINDS,
    NETWORK_LABELS,
    SocialRef,
)
from ..utils.context_links import context_permalink as _context_permalink
from ..utils.context_links import embed_for as _context_embed_for
from ..utils.video_thumbnail import target_offset_seconds, youtube_thumbnail_url
from . import hub_groups_cache, hub_slugs
from .engine import async_session
from .models import (
    ContextEntry,
    MeetingHighlight,
    MeetingPage,
    MeetingPageThumbnail,
    MeetingPageUrlAlias,
    SavedItem,
    SearchQuery,
    SearchVocabulary,
    SocialPost,
    Tier3QueueState,
    TranscriptionJob,
    TranscriptVersion,
    WorkerReportSnapshot,
    TranscriptNotice,
    YoutubeAudioRequest,
)


def _content_hash(segments: list) -> str:
    joined = "\n".join(seg.get("text", "") for seg in segments)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# Substring shared with app/db/outcomes.py's _GARBLED_MARKER -- keep them
# matching if either message ever changes (see CLAUDE.md's note on that
# file about why this isn't accidental duplication).
_GARBLED_MARKER = "looks garbled at the source"
# Substring of archive/utils/transcription_quality.py's HALLUCINATION_WARNING
# -- a Whisper-produced transcript is a genuinely different failure mode
# than a garbled *scraped* caption (model hallucination on our own extracted
# audio, not corruption at the government source -- see that module's own
# docstring), kept as its own distinct, honestly-worded warning rather than
# folded into _GARBLED_MARKER's wording. Still needs to count as "not a
# good transcript" everywhere _GARBLED_MARKER does (re-transcription
# eligibility, the /coverage and /meetings "✓ Transcript" badges), so every
# call site below checks both markers, not just _GARBLED_MARKER alone.
_HALLUCINATION_MARKER = "hallucinated by the transcription model"
# Substring of app/platforms/granicus.py's own 36,000-cue scraped-caption
# truncation warning -- added 2026-08-23 after confirming that warning had
# never been wired into any "is this transcript good enough" check: a page
# stuck at that cap counted as permanently "done" and could never become a
# real re-transcription candidate, even though real content is genuinely
# missing past the cut-off point -- the same reader-facing problem
# _GARBLED_MARKER/_HALLUCINATION_MARKER exist to catch, just a different
# root cause (a third-party vendor's own truncation, not our own
# extraction/model failure).
_GRANICUS_TRUNCATION_MARKER = "36,000 lines, a known limit"
# WO-1181 (2026-10-04): a sourced (station-caption) default transcript that
# holds almost no words for the meeting's length (Caroline County MD: 501
# words over 104 minutes). It is NOT a truncation (content is missing, but
# the text is not cut off) and not garbled, so it has its own marker and
# its own `sparse_captions` bucket. The marker is NOT written by any
# adapter: Swagit/Cablecast now drop such captions at resolve time with
# "...so they were not used." wording. It exists for EXISTING stored pages,
# set by hand via POST /internal/transcript-version/correct-warnings, so the
# page stops counting as having a good transcript and Whisper can pick it up.
_SPARSE_CAPTIONS_MARKER = "near-empty at the source"
# A transcription job that exhausted its retries partway through, whose
# already-finished chunks are published rather than discarded (2026-08-24,
# see _publish_partial_transcript()). Before that, such a job wrote no
# TranscriptVersion at all: eighteen chunks of real, correctly-timed
# transcript sat unreachable in TranscriptionJob.partial_segments while
# the page it belonged to read as having nothing at all. A reader who
# *asked* for a transcript and got "failed" would rather have the
# eighteen.
_PARTIAL_TRANSCRIPTION_MARKER = "the transcription was interrupted"
# A scraped caption file (or an older Whisper pass) that stops well
# before the video's own real (ffprobed) duration, with no round-number
# tell -- the one truncation shape the comment below used to say nothing
# could detect. Only checkable at the moment a fresh
# TranscriptionJob.probed_duration_seconds becomes known for a page (see
# _flag_default_transcript_if_truncated_early() below, called from
# create_transcription_job()) -- there's no ffprobe on the ordinary
# ingest path, so this is opportunistic, not a full-corpus scan: most
# pages never request a transcription job at all, so most never get this
# check.
#
# WO-923 (2026-09-20): the same marker is now also added at RESOLVE time,
# for every platform, by app/platforms/coverage_check.py, whenever the
# video's duration is known and the last cue stops well short of it (under
# 90% of the video AND a gap of 10+ minutes). The two writers share this
# one substring on purpose -- it is already wired into every place a
# quality marker needs to be -- and tests/test_partial_transcript_marker.py
# fails if the resolver's copy and this one ever differ.
_EARLY_TRUNCATION_MARKER = "may end before the meeting did"
# Deliberately tight (Ryan's explicit call, 2026-08-29) rather than the
# "tens of minutes" a longer measurement-first rollout would have used --
# meant to be tuned by watching how many real pages this actually flags,
# not guessed conservatively blind. One known, real false-positive risk
# this doesn't account for: FasterWhisperEngine's default
# `vad_filter=True` skips transcribing trailing silence after the last
# real speech, so a meeting whose recording keeps rolling for several
# minutes after adjournment will legitimately look "short" by this
# measure even though nothing was truncated. If this turns out noisy in
# practice, loosen back toward "tens of minutes," don't tighten further.
_EARLY_TRUNCATION_SHORTFALL_SECONDS = 600

# YouTube-specific PERMANENT-FAILURE markers (WO-135, 2026-09-09) -- a
# different kind of marker than every one above: those are all about
# transcript QUALITY (a version that has real content, just bad/short
# content). These three mean "there is no content, and there never will
# be, for a specific known reason" -- confirmed via a yt-dlp metadata
# check (app/platforms/youtube.py's resolve_video_id(), and the same
# check scripts/fetch_youtube_transcripts.py runs before ever attempting
# a transcript fetch). Exact strings, used verbatim so WO-136 (the page
# treatment for these pages) and a human reading transcript_warnings/
# video_warnings can key on them; do not reword without updating both
# that work order and every place these constants are checked below.
#
# Recorded via crud.record_youtube_video_status() -- see that function's
# docstring for why this can't go through ordinary ingest_resolution()
# (segments is empty, and that function only ever creates/updates a
# TranscriptVersion `if segments:`).
_YOUTUBE_CAPTIONS_DISABLED_MARKER = "YouTube: captions are disabled by the channel"
_YOUTUBE_EMBED_DISABLED_MARKER = (
    "YouTube: embedding is disabled by the channel; watch on YouTube"
)
_YOUTUBE_VIDEO_UNAVAILABLE_MARKER = "YouTube: video is unavailable (removed or private)"
# The two TRANSCRIPT-side markers above (embed-disabled is a video_warnings
# marker, not a transcript one -- a video can still be transcribable even
# when our own iframe can't play it). Grouped so every call site that needs
# "does this page have a YouTube permanent-failure marker" can iterate one
# tuple instead of naming both markers separately and risking a drift.
_YOUTUBE_PERMANENT_TRANSCRIPT_FAILURE_MARKERS = (
    _YOUTUBE_CAPTIONS_DISABLED_MARKER,
    _YOUTUBE_VIDEO_UNAVAILABLE_MARKER,
)

# Vimeo's own PERMANENT-FAILURE marker (WO-1147, 2026-09-27) -- same shape
# as the YouTube markers just above: this one means "a real, direct check
# (scripts/fetch_vimeo_transcripts.py, run from a residential/office IP,
# never Render's -- see BACKLOG.md's "Vimeo blocks Render" entry) confirmed
# this video genuinely has no captions", not "we couldn't reach Vimeo
# today". A separate PRIVATE constant, not an import of
# app.platforms.vimeo.VIMEO_NO_CAPTIONS_CONFIRMED_MARKER: this file already
# keeps its own copies of the YouTube markers in sync with
# app/platforms/youtube.py's public ones BY CONVENTION, not by import (see
# that module's constants and this file's own comment above them), and this
# follows the same established pattern rather than inventing a new one.
# Keep this string byte-identical to app/platforms/vimeo.py's
# VIMEO_NO_CAPTIONS_CONFIRMED_MARKER -- there is no import to enforce it,
# tests/test_transcript_wanted.py checks both sides don't drift.
_VIMEO_NO_CAPTIONS_CONFIRMED_MARKER = (
    "Vimeo: no captions found from a direct check (not a Render challenge)"
)
_VIMEO_PERMANENT_TRANSCRIPT_FAILURE_MARKERS = (_VIMEO_NO_CAPTIONS_CONFIRMED_MARKER,)

# WO-2042 (2026-12-18): two reader-facing notes for a page whose SOURCE has
# nothing we can transcribe, and the rule that stops retrying it. Found by
# WO-2040: 13 recordings that are silent on every track at the source
# (-82 to -91 dB in every sampled slice), 9 iQM2 pages whose video host now
# refuses the connection, and 8 other dead sources (TikiLive audio that
# answers with 0 bytes, 40-second Granicus placeholder files, a Hyland page
# with no video, a Cablecast record with no file name). Each was re-run
# every 30 days and the reader saw no explanation.
#
# These are not quality markers: the page has no transcript (an empty
# default version), so it is already "not good" without them, and they are
# deliberately NOT in _NOT_GOOD_MARKERS. What they change is how often the
# page is tried (_source_gone_waiting() and its SQL twin), and the report
# bucket (`source_gone`).
#
# Written by hand, via POST /internal/pages/{slug}/video-status
# (transcript_marker), only after the source was checked. Use the full
# warning text below so readers see a sentence, not a fragment. Since
# WO-2051 the "no sound" note is also added by both transcription paths,
# when coverage_check.recording_is_silent() finds every sample silent
# (app/platforms/coverage_check.py holds a copy of its text; a test checks
# the two match).
_NO_SOUND_MARKER = "recording has no sound at the source"
_SOURCE_UNAVAILABLE_MARKER = "video source is no longer available"
NO_SOUND_WARNING = (
    "This recording has no sound at the source: every part we checked is "
    "silent, so there is nothing to transcribe."
)
SOURCE_UNAVAILABLE_WARNING = (
    "The video source is no longer available: the government's video host "
    "no longer serves this recording, so there is no transcript."
)
_SOURCE_GONE_MARKERS = (_NO_SOUND_MARKER, _SOURCE_UNAVAILABLE_MARKER)
# The re-check rule (WO-2042): a marked page is tried again once 180 days
# have passed since the later of the marking and its newest job -- one try
# every six months instead of every 30 days. A page whose stored video
# address changes (a new file, not just a fresh signature on the same one)
# loses the marker at ingest and is a normal candidate again at once
# (_find_or_create_page()).
SOURCE_GONE_RECHECK_AFTER = timedelta(days=180)

# Every warning substring meaning "the transcript we have stops before the
# meeting did". A tuple, so a newly-detected form of truncation is one
# line here rather than a parallel bucket (see _OUTCOME_LABELS below).
# Being listed here does two things at once: the page reports as
# `truncated_transcript`, AND it stays eligible for a real transcription
# attempt (_has_real_warning_free_transcript below). Wire a new marker
# into one without the other and you get the worst available outcome --
# a page that reports as a known problem and can never be fixed.
_TRUNCATION_MARKERS = (
    _GRANICUS_TRUNCATION_MARKER,
    _PARTIAL_TRANSCRIPTION_MARKER,
    _EARLY_TRUNCATION_MARKER,
)


# Every marker that makes a default version "not a good transcript". Both the
# Python helper and the raw-SQL twin below read this one tuple.
_NOT_GOOD_MARKERS = (
    _GARBLED_MARKER,
    _HALLUCINATION_MARKER,
    _SPARSE_CAPTIONS_MARKER,
    *_TRUNCATION_MARKERS,
)


def _has_real_warning_free_transcript(warnings: Optional[list]) -> bool:
    """True if none of `warnings` mark this version as garbled-at-source,
    likely-hallucinated, or a truncated Granicus scraped caption -- the
    shared "is this actually a good transcript" check every call site
    below needs, factored out so a new quality marker never again needs
    updating in four separate places."""
    return not any(
        marker in w for w in (warnings or []) for marker in _NOT_GOOD_MARKERS
    )


# sha256 of the empty string: what _content_hash() yields for a version
# whose segments are [] or all-empty-text. Both paths that create a
# TranscriptVersion (ingest_resolution(), report_chunk_result()) set
# content_hash via _content_hash(), so "has real content" is decidable
# from this indexed 64-char column without ever reading `segments` --
# which matters: segments is the full transcript JSON (102MB across
# prod's default versions, 2026-08-17), and reading it just to test
# emptiness was what made _has_good_transcript()'s callers the #1
# consumer of production DB time (see BACKLOG_DONE.md).
#
# An empty default version is common, not an edge case: it is where
# record_youtube_video_status() keeps a note such as "captions are disabled
# by the channel". So a list that marks a page "✓ Transcript" must check this
# hash, never only that a default version exists (WO-2086).
_EMPTY_CONTENT_HASH = _content_hash([])


def _good_default_transcript_exists():
    """SQL `EXISTS` for "this MeetingPage has a real, non-garbled,
    non-truncated default transcript" -- the same decision _has_good_
    transcript() makes, as a correlated subquery usable in a WHERE clause,
    and touching only is_default / content_hash / transcript_warnings,
    never `segments`. transcript_warnings is a small JSON list; all three
    quality markers are plain ASCII substrings so a text-cast LIKE is
    exact on both Postgres (json::text is the stored text verbatim) and
    SQLite. NULL warnings means "no warnings", i.e. good -- guarded
    explicitly, since `NOT (NULL LIKE ...)` is NULL and would silently
    drop those rows."""
    warnings_text = cast(TranscriptVersion.transcript_warnings, Text)
    return exists().where(
        TranscriptVersion.meeting_page_id == MeetingPage.id,
        TranscriptVersion.is_default.is_(True),
        TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
        or_(
            TranscriptVersion.transcript_warnings.is_(None),
            # Built from the same tuple the Python twin
            # (_has_real_warning_free_transcript) reads, so the two can
            # no longer drift. WO-923 found they already had: this list
            # was hand-written and lacked _PARTIAL_TRANSCRIPTION_MARKER,
            # so a page marked "the transcription was interrupted" was
            # correctly "not good" in Python and wrongly "good" here.
            and_(*(~warnings_text.like(f"%{marker}%") for marker in _NOT_GOOD_MARKERS)),
        ),
    )


def _youtube_permanent_transcript_failure_exists():
    """SQL `EXISTS` for "this MeetingPage's default TranscriptVersion
    carries a confirmed-permanent YouTube transcript-failure marker" --
    used only by find_auto_transcription_candidate() (WO-135, 2026-09-09)
    to keep the cloud worker (running on Render, a server IP YouTube
    blocks -- see CLAUDE.md's yt-dlp bullet) from repeatedly trying, and
    re-resolving via yt-dlp, a page a real metadata check has already
    confirmed will never succeed that way. `record_youtube_video_status()`
    is the only writer of these markers.

    Deliberately NOT folded into `_good_default_transcript_exists()`
    itself: that predicate answers "does this page already have a good
    transcript" for every other reader (page badges, /meetings filtering,
    /coverage, the daily fetch script's own transcript-wanted queue) and
    must keep saying No for these pages -- they genuinely have no
    transcript, and a local Whisper run (WO-136) may still be able to fix
    that from a residential IP where YouTube isn't blocked. This is a
    narrower, additional exclusion specific to cloud auto-transcription
    candidate selection.
    """
    warnings_text = cast(TranscriptVersion.transcript_warnings, Text)
    return exists().where(
        TranscriptVersion.meeting_page_id == MeetingPage.id,
        TranscriptVersion.is_default.is_(True),
        or_(
            *[
                warnings_text.like(f"%{marker}%")
                for marker in _YOUTUBE_PERMANENT_TRANSCRIPT_FAILURE_MARKERS
            ]
        ),
    )


def _source_gone_waiting_exists(now: datetime):
    """SQL `EXISTS` for "this page carries a WO-2042 source-gone marker and
    is still inside its 180-day wait" -- the raw-SQL twin of
    _source_gone_waiting(), used by the cloud candidate searches. The wait
    runs from the later of the marked version's created_at and the page's
    newest job activity."""
    cutoff = now - SOURCE_GONE_RECHECK_AFTER
    warnings_text = cast(TranscriptVersion.transcript_warnings, Text)
    recent_job = exists().where(
        TranscriptionJob.meeting_page_id == MeetingPage.id,
        TranscriptionJob.updated_at >= cutoff,
    )
    return exists().where(
        TranscriptVersion.meeting_page_id == MeetingPage.id,
        TranscriptVersion.is_default.is_(True),
        or_(*[warnings_text.like(f"%{marker}%") for marker in _SOURCE_GONE_MARKERS]),
        or_(TranscriptVersion.created_at >= cutoff, recent_job),
    )


def _source_gone_waiting(
    warnings: Optional[list],
    marked_at: Optional[datetime],
    newest_job_at: Optional[datetime],
    now: datetime,
) -> bool:
    """The Python twin of _source_gone_waiting_exists() (WO-2042): True
    while a page whose default version carries a source-gone marker is
    inside its 180-day wait."""
    if not any(m in w for w in (warnings or []) for m in _SOURCE_GONE_MARKERS):
        return False
    times = [_aware(t) for t in (marked_at, newest_job_at) if t is not None]
    if not times:
        return True
    return now < max(times) + SOURCE_GONE_RECHECK_AFTER


async def _default_version_warnings_and_time(session, meeting_page_id: int):
    """(transcript_warnings, created_at) of the page's default version, or
    (None, None). Reads no `segments`."""
    row = (
        await session.execute(
            select(
                TranscriptVersion.transcript_warnings, TranscriptVersion.created_at
            ).where(
                TranscriptVersion.meeting_page_id == meeting_page_id,
                TranscriptVersion.is_default.is_(True),
            )
        )
    ).first()
    return (row[0], row[1]) if row else (None, None)


def _embedded_captions_marker_exists():
    """SQL `EXISTS` for "this MeetingPage's default TranscriptVersion
    carries the EMBEDDED_CAPTIONS_MARKER warning" -- used only by
    find_auto_transcription_candidate() (WO-1065, 2026-09-25) to order
    such a page ahead of the ordinary oldest-first queue. NOT a quality
    marker like _GARBLED_MARKER/_HALLUCINATION_MARKER/_TRUNCATION_MARKERS
    above -- a page with this marker has NO segments yet (the probe found
    real caption words but nothing has extracted them into text), so it
    already fails _good_default_transcript_exists() on its own and is
    already a candidate; this only changes the ORDER candidates are tried
    in, never whether one is eligible. Extraction is comparatively cheap
    (no Whisper model run, just ffmpeg reading a track that's already
    there) and the captions are the government's own real words, so
    trying these first is strictly better than picking an arbitrary older
    page and running a multi-minute transcription job on it instead."""
    warnings_text = cast(TranscriptVersion.transcript_warnings, Text)
    return exists().where(
        TranscriptVersion.meeting_page_id == MeetingPage.id,
        TranscriptVersion.is_default.is_(True),
        warnings_text.like(f"%{EMBEDDED_CAPTIONS_MARKER}%"),
    )


async def _has_good_transcript(session, meeting_page_id: int) -> bool:
    """True if this page's default TranscriptVersion has real, non-garbled
    content -- used to pick the Archive recheck cadence (see
    ARCHIVE_RECHECK_AFTER's has_transcript branch in app/main.py): a page
    missing a real transcript benefits from being rechecked often, since
    the government source's own captions may catch up at any time; a page
    that already has a good one doesn't. Reads only content_hash +
    transcript_warnings -- see _EMPTY_CONTENT_HASH for why not segments;
    keep this and _good_default_transcript_exists() making the same
    decision."""
    row = (
        await session.execute(
            select(
                TranscriptVersion.content_hash, TranscriptVersion.transcript_warnings
            ).where(
                and_(
                    TranscriptVersion.meeting_page_id == meeting_page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        )
    ).first()
    if row is None or row[0] == _EMPTY_CONTENT_HASH:
        return False
    return _has_real_warning_free_transcript(row[1])


async def _has_permanent_transcript_failure_marker(
    session, meeting_page_id: int, markers: tuple
) -> bool:
    """True if this page's default TranscriptVersion carries any marker in
    `markers` -- the shared check behind both
    _has_youtube_permanent_transcript_failure() and
    _has_vimeo_permanent_transcript_failure() (WO-1147, 2026-09-27),
    factored out so a platform's own permanent-failure marker tuple is the
    only thing each caller needs to supply."""
    row = (
        await session.execute(
            select(TranscriptVersion.transcript_warnings).where(
                TranscriptVersion.meeting_page_id == meeting_page_id,
                TranscriptVersion.is_default.is_(True),
            )
        )
    ).first()
    if row is None:
        return False
    warnings = row[0] or []
    return any(marker in w for w in warnings for marker in markers)


async def _has_youtube_permanent_transcript_failure(
    session, meeting_page_id: int
) -> bool:
    """True if this page's default TranscriptVersion carries a confirmed
    YouTube permanent-failure transcript marker (WO-135, 2026-09-09) --
    see record_youtube_video_status(), the only writer of these markers.
    Used by list_youtube_pages_missing_transcripts() to actually stop
    handing a known-permanent page back to scripts/
    fetch_youtube_transcripts.py every day; the SQL-EXISTS sibling of this
    is _youtube_permanent_transcript_failure_exists(), used instead by
    find_auto_transcription_candidate() (a single WHERE clause over many
    pages, rather than one page at a time inside an existing Python loop
    the way this function's one caller already works)."""
    return await _has_permanent_transcript_failure_marker(
        session, meeting_page_id, _YOUTUBE_PERMANENT_TRANSCRIPT_FAILURE_MARKERS
    )


async def _has_vimeo_permanent_transcript_failure(
    session, meeting_page_id: int
) -> bool:
    """True if this page's default TranscriptVersion carries a confirmed
    Vimeo permanent-failure transcript marker (WO-1147, 2026-09-27) -- the
    Vimeo sibling of _has_youtube_permanent_transcript_failure() above,
    used by list_youtube_pages_missing_transcripts(platform="vimeo") to stop
    re-queuing a page scripts/fetch_vimeo_transcripts.py has already
    confirmed has no captions."""
    return await _has_permanent_transcript_failure_marker(
        session, meeting_page_id, _VIMEO_PERMANENT_TRANSCRIPT_FAILURE_MARKERS
    )


async def lookup_page_for_url(url_normalized: str) -> Optional[dict]:
    """Used by GET /internal/lookup -- the resolver only has the raw pasted
    URL at this point, not yet a platform/external_id, so this can only key
    off what's already recorded as an alias (every ingest records its
    input_url_normalized as an alias, including the very first one -- see
    ingest_resolution). Falls back to a direct source_url_normalized match
    for robustness, though in practice the alias table should already cover
    that case.
    """
    async with async_session() as session:
        alias = (
            (
                await session.execute(
                    select(MeetingPageUrlAlias).where(
                        MeetingPageUrlAlias.url_normalized == url_normalized
                    )
                )
            )
            .scalars()
            .first()
        )
        if alias:
            page = await session.get(MeetingPage, alias.meeting_page_id)
            if page:
                return {
                    "slug": page.slug,
                    "url": f"/m/{page.slug}",
                    "updated_at": page.updated_at.isoformat(),
                    "has_transcript": await _has_good_transcript(session, page.id),
                }

        page = (
            (
                await session.execute(
                    select(MeetingPage).where(
                        MeetingPage.source_url_normalized == url_normalized
                    )
                )
            )
            .scalars()
            .first()
        )
        if page:
            return {
                "slug": page.slug,
                "url": f"/m/{page.slug}",
                "updated_at": page.updated_at.isoformat(),
                "has_transcript": await _has_good_transcript(session, page.id),
            }

    return None


async def _find_existing_page(
    session,
    *,
    platform: str,
    external_id: Optional[str],
    source_url_normalized: str,
    input_url_normalized: str,
) -> tuple[Optional[MeetingPage], bool]:
    """(page, by_source_only). `by_source_only` is True when nothing tied the
    push to the page except a shared `source_url`: no alias for the submitted
    link and no matching external_id. See _shared_listing_split() (WO-2092)."""
    alias = (
        (
            await session.execute(
                select(MeetingPageUrlAlias).where(
                    MeetingPageUrlAlias.url_normalized == input_url_normalized
                )
            )
        )
        .scalars()
        .first()
    )
    if alias:
        page = await session.get(MeetingPage, alias.meeting_page_id)
        if page:
            return page, False

    if external_id:
        # NOTE: external_id is trusted as-is for this match -- it must
        # already be globally unique across every real source it can come
        # from, not just unique within one adapter's own output. A bare
        # per-customer clip/event number on a multi-tenant platform (e.g.
        # civicclerk.py's/granicus.py's own event/clip IDs, which restart
        # near 1 for every separate customer) is NOT globally unique and
        # must be host-namespaced by the adapter itself -- see those two
        # files' own external_id comments for the real, confirmed-live
        # 2026-08-18 incident this describes (multiple unrelated cities
        # silently merged onto one row, each overwriting the other's
        # title/date/jurisdiction, see BACKLOG.md).
        #
        # A netloc cross-check was tried here as a second line of defense
        # and reverted: `source_url` is *deliberately* set to a different
        # host than the real content for two legitimate existing cases --
        # legistar.py's `fallback.source_url = url` keeps the original
        # Legistar URL while platform/external_id point at the real
        # Granicus host, and primegov.py's
        # `YouTubeAssetFinder.resolve_video_id(video_id, source_url=url)`
        # does the same for the original PrimeGov URL vs. youtube.com. A
        # netloc check would have silently broken both of those intended
        # cross-host merges into duplicate pages instead. Globally-unique
        # external_id at the adapter level is the real fix; there's no
        # cheap, generic way to also verify it here.
        page = (
            (
                await session.execute(
                    select(MeetingPage).where(
                        MeetingPage.platform == platform,
                        MeetingPage.external_id == external_id,
                    )
                )
            )
            .scalars()
            .first()
        )
        if page:
            return page, False

    page = (
        (
            await session.execute(
                select(MeetingPage).where(
                    MeetingPage.source_url_normalized == source_url_normalized
                )
            )
        )
        .scalars()
        .first()
    )
    return page, page is not None


# Query parameters that sign or time-limit a link without naming the file.
_LINK_SIGNATURE_PARAM_RE = re.compile(
    r"^(x-(amz|goog|ms)-.*|signature|sig|se|sp|sv|sr|st|expires?|exp|policy"
    r"|key-pair-id|awsaccesskeyid|token|hdnts|hdnea|confirm)$",
    re.I,
)


def _media_file_key(url: str) -> tuple:
    """What names the file in a media address. Unlike _media_address_changed()
    this keeps the query, minus signatures: every Google Drive file has the
    same host and path, and only `?id=` tells two of them apart."""
    parts = urlparse(url)
    params = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _LINK_SIGNATURE_PARAM_RE.match(k)
    )
    return parts.netloc.lower(), parts.path, tuple(params)


def _is_different_recording(page: MeetingPage, payload: dict[str, Any]) -> bool:
    """True when the push names a recording other than the page's own. A page
    or push with no video names none, so it is never "different"."""
    external_id = payload.get("external_id")
    if external_id and page.external_id and page.platform == payload["platform"]:
        return page.external_id != external_id
    old, new = page.video_url, payload.get("video_url")
    return bool(old and new) and not _shows_the_same_video(old, new)


def _shows_the_same_video(old: Optional[str], new: Optional[str]) -> bool:
    """True when two stored video addresses name one video. False when either
    is missing."""
    if not old or not new:
        return False
    old_yt, new_yt = _extract_youtube_video_id(old), _extract_youtube_video_id(new)
    if old_yt and new_yt:
        return old_yt == new_yt
    return _media_file_key(old) == _media_file_key(new)


def _pushed_date(payload: dict[str, Any]) -> Optional[str]:
    """The meeting date a push states, by the same rule that stores it."""
    return iso_meeting_date(
        best_meeting_date(
            platform=payload["platform"],
            found=payload.get("date"),
            title=payload.get("title"),
            source_url=payload.get("source_url"),
            video_url=payload.get("video_url"),
            segments=payload.get("segments") or [],
        )
    )


# An address detect_platform() gives one of these is usually a list of
# meetings or a plain web page, not one meeting. On it, a different recording
# with no date is not trusted to be the same meeting. "unknown" is the generic
# fallback: a government's home page, or its own list of videos.
_LISTING_ADDRESS_PLATFORMS = frozenset({"civicplus", "unknown"})


def _refuse_moved_on_listing(
    page: MeetingPage, payload: dict[str, Any], *, input_url_normalized: str
) -> None:
    """WO-2094: a page saved under the address of a LIST of meetings.

    Sending that address again resolves to whichever video the list shows
    now, and the push used to overwrite the page with it. The first
    transcript stayed, so the page mixed two meetings (Sussex County NJ,
    Orange County NY and Yamhill County OR, all on 2026-09-01, when a bulk
    import re-sent their AgendaCenter addresses).

    Raises SharedListingConflict, and changes nothing, when all of these hold:

    - the sender did not say `repoint` (scripts/repoint_page.py does). The
      addresses alone cannot tell: CivicPlus and Legistar results carry the
      VIDEO's address as `source_url`, exactly like a repoint;
    - the submitted address is not a meeting page on the platform that hosts
      the video (a Granicus clip, a Swagit video). That names one recording,
      so a re-ingest of it is a refresh;
    - the recording is neither the page's first one (`external_id`, which a
      re-ingest never changes) nor the one it shows now (`video_url`);
    - the two dates differ. On a list address a missing date counts too: the
      Jackson County NC page kept its old date when it was overwritten.

    Two recordings with the SAME date are let through: that is what a
    re-uploaded video looks like.
    """
    from app.platforms.base import detect_platform
    from app.platforms.queue_probe import BARE_VIDEO_LINK_PLATFORMS

    if payload.get("repoint"):
        return
    address_platform = detect_platform(input_url_normalized)
    if (
        address_platform == payload["platform"]
        and address_platform != "unknown"
        # A bare video link that is an alias of another recording's page, left
        # there by an overwrite before WO-2092.
        and address_platform not in BARE_VIDEO_LINK_PLATFORMS
    ):
        return
    external_id = payload.get("external_id")
    if (
        (external_id and external_id == page.external_id)
        or _shows_the_same_video(page.video_url, payload.get("video_url"))
        or not _is_different_recording(page, payload)
    ):
        return
    old_date, new_date = iso_meeting_date(page.date), _pushed_date(payload)
    if old_date and new_date:
        if old_date == new_date:
            return
    elif address_platform not in _LISTING_ADDRESS_PLATFORMS:
        return
    logging.getLogger(__name__).warning(
        "Refused %s: it gives a different recording (%s) from the one on "
        "page %s (%s, %s)",
        input_url_normalized,
        new_date,
        page.id,
        page.slug,
        old_date,
    )
    raise SharedListingConflict(
        page.id,
        page.slug,
        old_date,
        new_date,
        detail="this address gives a different recording from the page's own",
    )


async def _shared_listing_split(
    session,
    page: MeetingPage,
    payload: dict[str, Any],
    *,
    source_url_normalized: str,
    input_url_normalized: str,
) -> tuple[Optional[MeetingPage], bool]:
    """WO-2092: two recordings listed on one page of a government's site.

    The feeder sends a bare video link with that listing page as its
    `source_url`, so the second recording used to match the first one's page
    and overwrite it (Howard Lake-Waverly-Winsted schools, MN, 2026-12-30).

    Called only for a source_url-only match. Returns (page, split): the page
    unchanged when this is not that case, or (None, True) when the recording
    needs a page of its own. That page must store the recording's OWN link as
    its source_url: worker/main.py starts a job by sending the stored
    source_url back through this lookup, so a second page holding the listing
    address would have its job land on the first page.

    Raises SharedListingConflict when the dates cannot tell the two apart.
    """
    # Imported here, not at module level: both pull in adapter code that no
    # Archive page view needs.
    from app.platforms.base import detect_platform
    from app.platforms.queue_probe import BARE_VIDEO_LINK_PLATFORMS

    if (
        input_url_normalized == source_url_normalized
        or payload["platform"] not in BARE_VIDEO_LINK_PLATFORMS
        # The submitted link itself, too: a CivicClerk or PrimeGov page that
        # embeds YouTube also has platform "youtube", and a re-ingest of it
        # must keep refreshing its own page.
        or detect_platform(input_url_normalized) not in BARE_VIDEO_LINK_PLATFORMS
        or not _is_different_recording(page, payload)
    ):
        return page, False

    # The same file under another spelling of its link (Drive has three) may
    # already have its own page, which the listing address cannot find.
    if payload.get("video_url"):
        own = (
            (
                await session.execute(
                    select(MeetingPage).where(
                        MeetingPage.platform == payload["platform"],
                        MeetingPage.video_url == payload["video_url"],
                    )
                )
            )
            .scalars()
            .first()
        )
        if own is not None:
            return own, False

    old_date, new_date = iso_meeting_date(page.date), _pushed_date(payload)
    if old_date and new_date and old_date != new_date:
        return None, True
    logging.getLogger(__name__).warning(
        "Refused %s: page %s (%s) has a different recording from the same "
        "listing page %s, and the dates do not tell them apart (%s, %s)",
        input_url_normalized,
        page.id,
        page.slug,
        source_url_normalized,
        old_date,
        new_date,
    )
    raise SharedListingConflict(page.id, page.slug, old_date, new_date)


async def _ensure_alias(session, url_normalized: str, meeting_page_id: int) -> None:
    existing = (
        (
            await session.execute(
                select(MeetingPageUrlAlias).where(
                    MeetingPageUrlAlias.url_normalized == url_normalized
                )
            )
        )
        .scalars()
        .first()
    )
    if not existing:
        session.add(
            MeetingPageUrlAlias(
                url_normalized=url_normalized, meeting_page_id=meeting_page_id
            )
        )


# --- best_effort column feature-detect -----------------------------------
#
# meeting_pages.best_effort is a real, mapped column (unlike search_tsv),
# but it's brand new as of 2026-08-21 and every reference to it -- the
# ingest write below and list_low_trust_pages()'s read -- goes through
# this gate, so the code and its Alembic migration are safe to deploy in
# either order. Byte-for-byte the same caching/TTL shape as
# _fts_available() above; see MeetingPage.best_effort's own comment for
# the two other halves of that safety (server_default + deferred=True).

_BEST_EFFORT_CHECK_TTL = timedelta(seconds=60)
_best_effort_state: dict[str, Any] = {"available": None, "checked_at": None}
_reviewed_at_state: dict[str, Any] = {"available": None, "checked_at": None}
_no_video_stream_confirmed_state: dict[str, Any] = {
    "available": None,
    "checked_at": None,
}


async def _meeting_pages_column_available(session, column: str, state: dict) -> bool:
    """True when `meeting_pages.<column>` really exists on the connected
    database. Shared body for the ordinary-column feature-detects below.

    Inverted relative to _fts_available() on the SQLite branch, and
    deliberately so: search_tsv is a Postgres-only generated column that
    SQLite can never have, whereas these are ordinary cross-dialect
    columns that dev/CI's SQLite gets from create_all() built straight off
    today's model -- so on SQLite they are always present by construction
    and there's nothing to detect. Only Postgres, where the schema is
    migration-driven and can genuinely lag the code by one deploy, needs
    the information_schema lookup. Cached per-column for
    _BEST_EFFORT_CHECK_TTL so running the migration against a live service
    flips it on within a minute with no restart.
    """
    if session.bind.dialect.name != "postgresql":
        return True
    now = datetime.now(timezone.utc)
    checked_at = state["checked_at"]
    if checked_at is not None and now - checked_at < _BEST_EFFORT_CHECK_TTL:
        return bool(state["available"])
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'meeting_pages' AND column_name = :column"
            ),
            {"column": column},
        )
    ).first()
    state["available"] = row is not None
    state["checked_at"] = now
    return bool(state["available"])


async def _best_effort_available(session) -> bool:
    """True when meeting_pages.best_effort really exists (2026-08-21,
    WO-21). See MeetingPage.best_effort's comment for the two other halves
    of the deploy safety this gate is one third of."""
    return await _meeting_pages_column_available(
        session, "best_effort", _best_effort_state
    )


def _changed_since_review(
    reviewed_at: Optional[datetime], updated_at: Optional[datetime]
) -> bool:
    """True when a reviewed page changed after its review stamp. SQLite
    (tests) hands back naive datetimes; both sides are UTC."""
    if reviewed_at is None or updated_at is None:
        return False
    if reviewed_at.tzinfo is None:
        reviewed_at = reviewed_at.replace(tzinfo=timezone.utc)
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return updated_at > reviewed_at


async def _reviewed_at_available(session) -> bool:
    """True when meeting_pages.reviewed_at really exists (2026-08-21,
    WO-38). Same gate, one migration later: list_low_trust_pages()'s read
    and mark_low_trust_pages_reviewed()'s write both go through it, so
    that code and its migration are safe to deploy in either order."""
    return await _meeting_pages_column_available(
        session, "reviewed_at", _reviewed_at_state
    )


async def _no_video_stream_confirmed_available(session) -> bool:
    """True when meeting_pages.no_video_stream_confirmed_at really exists
    (2026-08-30, WO-85). Same gate: list_pages_missing_default_thumbnail()'s
    read and mark_no_video_stream_confirmed()'s write both go through it,
    so that code and its migration are safe to deploy in either order."""
    return await _meeting_pages_column_available(
        session, "no_video_stream_confirmed_at", _no_video_stream_confirmed_state
    )


async def mark_no_video_stream_confirmed(page_id: int) -> None:
    """Stamp MeetingPage.no_video_stream_confirmed_at with now(), once.

    Called by video_thumbnail.extract_and_store() the first time ffprobe
    confirms a page's video_url has no video stream at all (WO-85, see
    that column's own comment on the model). A no-op if the migration
    hasn't run yet on this database -- a card thumbnail is decoration, so
    a missed write here just costs one more doomed extraction attempt
    next sweep, never something worth failing the caller over.

    Idempotent: the WHERE clause only touches rows still NULL, so a
    second confirmation (a race between two concurrent extraction
    attempts for the same page) leaves the original timestamp alone
    rather than re-dating it.
    """
    async with async_session() as session:
        if not await _no_video_stream_confirmed_available(session):
            return
        await session.execute(
            update(MeetingPage)
            .where(
                MeetingPage.id == page_id,
                MeetingPage.no_video_stream_confirmed_at.is_(None),
            )
            .values(no_video_stream_confirmed_at=func.now())
        )
        await session.commit()


async def is_no_video_stream_confirmed(page_id: int) -> bool:
    """True when mark_no_video_stream_confirmed() already ran for this
    page. extract_and_store() checks this first, before doing any ffmpeg
    work, so a page already known audio-only costs one indexed read
    instead of another doomed subprocess call."""
    async with async_session() as session:
        if not await _no_video_stream_confirmed_available(session):
            return False
        row = (
            await session.execute(
                select(MeetingPage.no_video_stream_confirmed_at).where(
                    MeetingPage.id == page_id
                )
            )
        ).first()
        return row is not None and row[0] is not None


async def _unique_slug(session, base: str) -> str:
    slug = base
    for _ in range(5):
        existing = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if not existing:
            return slug
        slug = f"{base}-{random_suffix()}"
    # Exhausted retries (astronomically unlikely) -- fall back to a longer
    # random suffix rather than looping forever.
    return f"{base}-{random_suffix(12)}"


# Tiers whose `gov_id` is evidence about a tenant rather than the
# resolver's own earlier guess. A minted or inferred id must never vote in
# `_tenant_dominant_gov_id()` below -- letting it would be the same
# self-reinforcement `gov_registry.registry.curated_aliases()` refuses for
# aliases, and it is how the unguarded Phase 1b pass filed a "City of
# Dallas" bleed page under Duncanville.
_GOV_EVIDENCE_TIERS = ("registry", "pinned", "manual_override")


async def _tenant_dominant_gov_id(session, host: str) -> Optional[str]:
    """The `gov_id` most of this tenant's already-resolved pages carry, or
    None -- the input to `resolve_government()`'s same-tenant consistency
    rung, which the resolver cannot compute itself because it is pure and
    cannot see a page's siblings.

    `scripts/score_gov_registry.py::_tenant_consensus()` is the offline
    counterpart and the two must agree on what "dominant" means: the most
    common such id, and nothing at all when two are tied. Adopting it is
    still gated on the names agreeing (`resolver._tenant_consistency()`),
    so this only ever supplies a candidate.

    There is no `tenant_host` column, so the host is matched against
    `source_url_normalized` with a leading wildcard and no index. That is
    why this is called ONLY for a page the ladder has already declined to
    key -- ~12% of ingests in the 2026-09-02 run -- rather than on every
    push. At 5,053 rows the scan is milliseconds; if the archive reaches
    the point where it is not, the fix is a real `tenant_host` column
    populated at ingest, not a cache that can go stale against a table
    this same call is writing to.
    """
    if not host:
        return None
    like = _escape_like(host)
    rows = (
        await session.execute(
            select(MeetingPage.gov_id, func.count())
            .where(
                MeetingPage.gov_id.is_not(None),
                MeetingPage.gov_id != "",
                ~MeetingPage.gov_id.like("rtr:%"),
                MeetingPage.jurisdiction_confidence.in_(_GOV_EVIDENCE_TIERS),
                or_(
                    MeetingPage.source_url_normalized.like(f"%//{like}/%", escape="\\"),
                    MeetingPage.source_url_normalized.like(f"%//{like}", escape="\\"),
                ),
            )
            .group_by(MeetingPage.gov_id)
            .order_by(func.count().desc())
            .limit(2)
        )
    ).all()
    if not rows:
        return None
    if len(rows) > 1 and rows[0][1] == rows[1][1]:
        return None
    return rows[0][0]


def _display_from_registry(gov) -> bool:
    """True when this page's display name and hub come from the registry
    row rather than from the adapter's string -- every tier that keyed a
    real government. `rtr:unknown:<host>` is a real, distinguishable id
    (the page has an identity: "nothing was extracted on this host") but
    not a government anyone can name, so it renders nothing rather than
    a placeholder -- see `_hub_identity()`."""
    return bool(
        gov.gov_id and gov.gov_name and not gov.gov_id.startswith("rtr:unknown:")
    )


def _resolved_meeting_body(gov, jx_result) -> Optional[str]:
    """The body to store alongside a display name: the resolver's own
    split when the display came from the registry, else
    `finalize_jurisdiction()`'s -- see the create path's comment."""
    return gov.meeting_body if _display_from_registry(gov) else jx_result.meeting_body


def _display_jurisdiction(gov, finalized: Optional[str]) -> Optional[str]:
    """What goes in `MeetingPage.jurisdiction` -- which is the DISPLAY
    NAME now that `gov_id` is the identity.

    The registry's name for every page that keyed a real government:
    `pinned` and `registry` (a human or a national table said so), and
    since the gov-id audit (2026-09-10) `unverified` and `inferred` too.
    Before that only the first two were rewritten, on the argument that a
    minted government's name IS the cleaned string and an inferred row's
    raw text is the evidence a reviewer needs. Both were true and both
    were the wrong fix: the Housing Authority of the County of Santa
    Clara stored "County of Santa Clara, CA" with body "Housing
    Authority" while its own hub read "Housing Authority of the County of
    Santa Clara, CA" (BACKLOG's minted-display entry, 479 rows in that
    shape), and the evidence argument is answered by `jurisdiction_raw`,
    which keeps the adapter's string on every page now. One rule for
    every keyed page is what lets a meeting page and its hub never
    disagree.

    Every other tier -- `unresolved`, `blank` -- keeps the string the
    adapter and `finalize_jurisdiction()` produced (empty for a blank
    page, and the page then shows no government at all rather than an
    "Unidentified government (host)" placeholder).
    """
    if _display_from_registry(gov):
        return gov.gov_name
    return finalized


class UnknownGovernmentId(ValueError):
    """An ingest payload named a `gov_id` the registry cannot render --
    neither a national id derivable from the tables nor a committed
    minted row. Refused loudly (HTTP 400) rather than ignored: a caller
    asserting an identity we cannot look up is a bug on the caller's
    side, and silently falling back to the name ladder would hide it."""

    def __init__(self, gov_id: str):
        super().__init__(gov_id)
        self.gov_id = gov_id


class GovernmentMismatch(ValueError):
    """The page a push matched already carries a DIFFERENT real
    government from the one the caller supplied. Refused (HTTP 409)
    rather than overwritten in either direction: the existing id may be
    a human's manual override, or the two may be unrelated governments
    that share a generic embed id (`youtube:videoseries`,
    `youtube:live_stream` -- ENUMERATION_METHODS.md §98 found four such
    collisions, nine governments, on one push run)."""

    def __init__(self, page_id: int, slug: str, existing: str, supplied: str):
        super().__init__(f"page {page_id} is {existing}, push says {supplied}")
        self.page_id = page_id
        self.slug = slug
        self.existing_gov_id = existing
        self.supplied_gov_id = supplied


class SchoolIdCouncilMeeting(ValueError):
    """A push names a school district, but the meeting's own title or body
    names a council, a board of supervisors or similar. Refused (HTTP 409)
    before a page is made (WO-2060; see app/utils/school_body_check.py)."""

    def __init__(self, supplied: str, body: str, title: Optional[str]):
        super().__init__(f"push says {supplied}, but the meeting names {body!r}")
        self.supplied_gov_id = supplied
        self.body = body
        self.title = title


def _refuse_other_government(
    page: Optional[MeetingPage], caller_gov_id: Optional[str]
) -> None:
    """Raise GovernmentMismatch when `page` already carries a different real
    government from the caller's."""
    if (
        page is not None
        and caller_gov_id
        and page.gov_id
        and not page.gov_id.startswith("rtr:unknown:")
        and page.gov_id != caller_gov_id
    ):
        raise GovernmentMismatch(page.id, page.slug, page.gov_id, caller_gov_id)


class SharedListingConflict(ValueError):
    """A second recording from one listing page, refused (HTTP 409) rather than
    overwriting the first. Either its own link was sent and the dates cannot
    tell the two apart (WO-2092, _shared_listing_split()), or the list's
    address was sent again and now gives another recording (WO-2094,
    _refuse_moved_on_listing()). `detail` says which."""

    def __init__(
        self,
        page_id: int,
        slug: str,
        existing_date: Optional[str],
        supplied_date: Optional[str],
        detail: str = (
            "different recording from the same listing page, with the same "
            "date or no date"
        ),
    ):
        super().__init__(
            f"{detail} (page {page_id}, {slug}: {existing_date}; push: {supplied_date})"
        )
        self.detail = detail
        self.page_id = page_id
        self.slug = slug
        self.existing_date = existing_date
        self.supplied_date = supplied_date


def _canonical_gov_id(gov_id: Optional[str]) -> Optional[str]:
    """A caller-supplied gov_id, redirected through
    `consolidated_governments.csv` when it names the second Census row of a
    consolidated city-county (WO-1181, 2026-10-05). The resolver already
    does this for every id it derives (`resolver._as_government()`), but a
    caller's id skipped it: seven pages landed under the county id
    (Davidson County TN for Nashville's Metropolitan Council, Marion County
    IN for Indianapolis, ...), and a later ingest naming the county for a
    page already under the city was refused with a 409."""
    gov_id = (gov_id or "").strip()
    if not gov_id:
        return None
    return registry_consolidated().get(gov_id, gov_id)


def _caller_pinned_match(gov_id: str, split_body: Optional[str]) -> GovernmentMatch:
    """A `pinned`-tier match for an id the ingest caller supplied -- the
    same shape the ladder's rung 1 produces for a `tenant_overrides.csv`
    row, with the registry row rendering the display name. The body is
    `finalize_jurisdiction()`'s split for a place government and None for
    a non-place one, exactly as the ladder decides it."""
    gov = registry_government_for_id(gov_id)
    if gov is None:
        raise UnknownGovernmentId(gov_id)
    return GovernmentMatch(
        gov_id=gov.gov_id,
        gov_name=gov_display_name(gov),
        gov_type=gov.gov_type,
        tier=TIER_PINNED,
        evidence="gov_id supplied by the ingest caller",
        meeting_body=None if gov.gov_type in NON_PLACE_TYPES else split_body,
        country=gov.country,
        state=gov.state,
        government=gov,
    )


async def _resolve_page_government(
    session,
    raw_jurisdiction,
    source_url_normalized,
    platform=None,
    external_id=None,
    meeting_location=None,
    title=None,
    video_channel=None,
    caller_gov_id=None,
    split_body=None,
    origin_host=None,
):
    """`resolve_government()` for one page, with the one input it cannot
    see for itself.

    `caller_gov_id` (gov-id audit, 2026-09-10) short-circuits the whole
    thing: an ingest payload that names the government is a pin, and
    the ladder is not consulted. `video_channel` rides into `page_hints`
    so a `match=channel=...` row can fire for a bare YouTube/Vimeo paste.

    Two calls at most. The first resolves the page on its own evidence;
    only if that lands on a tier the tenant could improve -- `unverified`
    (a minted id) or `unresolved` -- is the tenant's dominant government
    looked up and the resolve repeated. A page that already keyed to a
    national table or a pin is never re-resolved, so the common path
    costs exactly one pure, in-process call and no extra query.

    `platform`/`external_id` -- WO-105: before this, nothing anywhere
    ever built a `page_hints` dict, so `resolve_government()`'s `match=
    key=value` discriminator was unreachable in production regardless of
    what any `tenant_overrides.csv` row said (BACKLOG.md's "`page_hints`
    argument is never passed by anything" entry). Both are already real
    `MeetingPage` columns, so `page_hints_for()` builds the dict with no
    schema change and no extra query.

    `meeting_location` -- a first-time tenant (no dominant gov_id yet, the
    common case for a brand-new tenant) previously had nothing to recover
    a missing state from and landed on `unresolved`/`unverified` even when
    the page handed us the answer directly: Legistar's "Meeting location"
    field is often a real street address with a zip
    (`ResolvedMeeting.meeting_location`'s own docstring -- confirmed live
    on Santa Clara and Alameda). `resolve_government()` already has safe
    zip-derived state recovery via its `signals` param
    (`_signals_recover_state()`, which validates the recovered state
    against the government's own name before accepting it -- the same
    "impossible pairing" guard as `jurisdiction_enrich.resolve_state()`'s
    ZIP fallback), but no production caller has ever passed `signals`.

    Deliberately NOT `jurisdiction_enrich.find_zip_addresses()`: that
    requires a comma before the state (`"Oaks, CA 91362"`, its own
    PrimeGov-derived shape), but Legistar's real field has no comma
    (confirmed live: "...3rd Floor, Alameda CA 94501") and silently
    matched nothing. `meeting_location` is already validated as
    address-shaped before this function ever sees it
    (`legistar.py`'s `_looks_like_street_address()`), so a bare zip
    pull is enough -- `_signals_recover_state()`'s own name/state
    validation is what actually guards against a wrong match, not the
    shape of this extraction.

    `title` -- same gap, different field: a Legistar meeting delegated to
    its video platform gets a `title` like "City of Appleton, WI - Live
    Video" while `raw_jurisdiction` for the very same meeting is just
    "City of Appleton" (confirmed live) -- the state is on the page, the
    adapter just doesn't carry it into the field this function reads.
    `state_suffix_from_text()` pulls it back out, validated the same way
    as the zip/postal signals above before `resolve_government()` will
    ever accept it.

    `origin_host` (WO-214) -- `ResolvedMeeting.origin_host`, when the
    payload carries one: the CivicPlus/Legistar tenant's own host, for a
    page whose `source_url`/`platform` are a DELEGATED platform's own
    (the "known quirk" CLAUDE.md's platform-wrapper bullet documents).
    Threaded straight through to `resolve_government()`'s own
    `origin_host` param, which only ever consults it as a fallback when
    `host` (below) is a multi-government host with no matching pin -- see
    that function's own docstring and rung 1b's comment for the full
    reasoning. None for every other platform's payload.
    """
    parsed = urlparse(source_url_normalized)
    host = (parsed.netloc or "").lower().split(":")[0]
    # Path AND query: a tenant that serves several governments is
    # discriminated by a path prefix or a query parameter (`view_id=5`),
    # and `_match_override()` looks for either inside this string.
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    if caller_gov_id:
        return _caller_pinned_match(caller_gov_id, split_body)
    hints = page_hints_for(platform, external_id, channel=video_channel)
    zip_codes = (
        re.findall(r"\b\d{5}(?:-\d{4})?\b", meeting_location)
        if meeting_location
        else []
    )
    title_state = state_suffix_from_text(title)
    signals = None
    if zip_codes or title_state:
        signals = {
            "zip_codes": zip_codes,
            "state_hints": [title_state] if title_state else [],
        }
    match = resolve_government(
        raw_jurisdiction,
        tenant_host=host,
        path=path,
        page_hints=hints,
        origin_host=origin_host,
        signals=signals,
    )
    if match.tier in (TIER_UNVERIFIED, TIER_UNRESOLVED):
        dominant = await _tenant_dominant_gov_id(session, host)
        if dominant:
            match = resolve_government(
                raw_jurisdiction,
                tenant_host=host,
                path=path,
                page_hints=hints,
                tenant_gov_id=dominant,
                origin_host=origin_host,
                signals=signals,
            )
    return match


async def _find_or_create_page(
    session, payload: dict[str, Any], input_url_normalized: str
) -> tuple[MeetingPage, bool]:
    """Shared by ingest_resolution() and create_transcription_job() -- both
    need "find this meeting's permanent page, or create one if this is the
    first thing that's ever landed for it" from the same resolver-payload
    shape. Extracted 2026-08-08 when the transcription feature needed the
    exact same logic ingest_resolution() already had inline.

    Returns (page, created) -- `created` is True only when this call
    built a brand-new page rather than matching an existing one. The
    social auto-posting hook (archive/utils/social.py) keys off this so
    re-ingests (the resolver's push-retry sweep, the backfill script
    re-resolving the whole corpus) can never announce an old page again.
    """
    platform = payload["platform"]
    external_id = payload.get("external_id")
    source_url_normalized = normalize_url(payload["source_url"])
    # WO-215: the tenant host, for the blank_downgrade guard on the
    # existing-page path below -- same derivation
    # `_resolve_page_government()` uses on its own copy of this URL.
    host = (urlparse(source_url_normalized).netloc or "").lower().split(":")[0]
    jurisdiction = normalize_state_suffix(payload.get("jurisdiction"))
    # finalize_jurisdiction() runs AFTER normalize_state_suffix() on
    # purpose -- it expects an already-2-letter state suffix (e.g. "City
    # of Boston, MA"), not a full state name ("Massachusetts"), so
    # validation/repair/split has a clean value to work with. See
    # JURISDICTION_METADATA_PLAN.md for the design and BACKLOG.md's
    # "Census-table baseline validation" entry for the real data this was
    # tuned against. Cross-package import (archive/ -> app/) mirrors the
    # same boundary worker/main.py already crosses -- jurisdiction_enrich
    # is a pure utility module (stdlib + CSV data only), not FastAPI/
    # app-server-specific.
    jx_result = finalize_jurisdiction(
        jurisdiction, netloc=urlparse(source_url_normalized).netloc
    )
    jurisdiction = jx_result.jurisdiction

    # WO-99: the government's IDENTITY, resolved right after the string
    # repair above and from the same inputs. Deliberately fed the
    # pre-finalize name, not `jurisdiction`: the resolver calls
    # finalize_jurisdiction() itself, and its type-classification rung
    # needs the RAW name -- by the time the repair is done, "Los Angeles
    # Department of Water and Power" has become "Los Angeles" and the
    # evidence that this is a special district rather than a city is
    # gone. That ordering is the whole §1.3 fix; see
    # app/utils/gov_registry/resolver.py's rung 3.
    gov = await _resolve_page_government(
        session,
        normalize_state_suffix(payload.get("jurisdiction")),
        source_url_normalized,
        platform=platform,
        external_id=external_id,
        meeting_location=payload.get("meeting_location"),
        title=payload.get("title"),
        video_channel=payload.get("video_channel"),
        caller_gov_id=_canonical_gov_id(payload.get("gov_id")),
        split_body=jx_result.meeting_body,
        origin_host=payload.get("origin_host"),
    )
    caller_gov_id = _canonical_gov_id(payload.get("gov_id"))
    # A caller-supplied id counts as "identity supplied" for the update
    # gates below, exactly like a jurisdiction string does (WO-102's
    # truthy gate exists so a transcript-only push, which carries
    # neither, can never wipe or rewrite an identity).
    identity_supplied = bool(jurisdiction) or bool(caller_gov_id)

    page, by_source_only = await _find_existing_page(
        session,
        platform=platform,
        external_id=external_id,
        source_url_normalized=source_url_normalized,
        input_url_normalized=input_url_normalized,
    )
    _refuse_other_government(page, caller_gov_id)

    # After the government check on purpose: two governments on one listing
    # page is still refused, whatever the dates say.
    if by_source_only:
        page, split = await _shared_listing_split(
            session,
            page,
            payload,
            source_url_normalized=source_url_normalized,
            input_url_normalized=input_url_normalized,
        )
        if split:
            source_url_normalized = input_url_normalized
        # The split can land on another existing page (same file, other link).
        _refuse_other_government(page, caller_gov_id)
    if page is not None:
        _refuse_moved_on_listing(
            page, payload, input_url_normalized=input_url_normalized
        )

    # WO-2060: a school district's id on a council's meeting. Not checked on
    # a page that already carries this id, so a caption run or a re-ingest
    # of an existing page is never refused.
    if (
        caller_gov_id
        and gov.gov_type == "school_district"
        and (page is None or page.gov_id != caller_gov_id)
    ):
        council_body = council_body_in_school_meeting(
            payload.get("title"), payload.get("meeting_body")
        )
        if council_body:
            raise SchoolIdCouncilMeeting(
                caller_gov_id, council_body, payload.get("title")
            )

    created = page is None
    # A video whose own title is a camera or file name ("video1516165031",
    # "20251021", "CC20260908.mp4") gets "<government> archive video[,
    # Month YYYY]" instead, on every platform (Ryan, 2026-09-21; WO-931).
    # One shared rule in `app/utils/video_titles.py`; with no government
    # name the source title is kept as it is.
    source_title = payload.get("title")
    title_is_file_name = is_file_name_title(source_title)
    # WO-2068: the one rule for the meeting's date, for every sender. A
    # push with no date never blanks, or guesses over, a stored one.
    meeting_date = best_meeting_date(
        platform=platform,
        found=payload.get("date") or (page.date if page is not None else None),
        title=source_title,
        source_url=payload.get("source_url"),
        video_url=payload.get("video_url"),
        segments=payload.get("segments") or [],
    )
    page_title = page_title_for_video(
        source_title,
        _display_jurisdiction(gov, jurisdiction),
        meeting_date,
    )
    if page is None:
        # The display name, so a new page's slug matches the government
        # its hub is filed under -- "fresno-county-ca-..." whichever
        # spelling the adapter happened to extract.
        base_slug = build_base_slug(
            _display_jurisdiction(gov, jurisdiction) or "",
            meeting_date or "",
            page_title or "",
        )
        slug = await _unique_slug(session, base_slug)
        page = MeetingPage(
            slug=slug,
            platform=platform,
            external_id=external_id,
            source_url_normalized=source_url_normalized,
            title=page_title,
            date=meeting_date,
            jurisdiction=_display_jurisdiction(gov, jurisdiction),
            jurisdiction_raw=payload.get("jurisdiction") or None,
            video_channel=payload.get("video_channel") or None,
            video_channel_id=payload.get("video_channel_id") or None,
            # An adapter that names the governing body itself (Granicus's
            # RSS channel title, 2026-08-23) beats the split-from-
            # jurisdiction fallback finalize_jurisdiction() produces.
            # When the display name came from the registry, the body is
            # the RESOLVER's split, not finalize_jurisdiction()'s: they
            # agree everywhere except a non-place government, where the
            # resolver's is None on purpose ("the entity IS the
            # government") and the split would put "Housing Authority"
            # beside "Housing Authority of the County of Santa Clara, CA".
            meeting_body=payload.get("meeting_body")
            or _resolved_meeting_body(gov, jx_result),
            # The RESOLUTION TIER now, not finalize_jurisdiction()'s
            # confidence -- see MeetingPage.jurisdiction_confidence's own
            # comment. Its "plain string, not an enum" decision is what
            # makes this a value change rather than a migration.
            jurisdiction_confidence=gov.tier,
            gov_id=gov.gov_id or None,
            gov_type=gov.gov_type or None,
            meeting_kind=payload.get("meeting_kind") or None,
            video_url=payload.get("video_url"),
            video_format=payload.get("video_format"),
            video_parts=normalize_video_parts(payload.get("video_segments")),
            agenda_items=payload.get("agenda_items") or [],
            video_warnings=payload.get("video_warnings") or [],
            agenda_link=payload.get("agenda_link"),
            packet_link=payload.get("packet_link"),
        )
        # Set only when both true, never as a constructor kwarg: an
        # unset attribute is omitted from the INSERT and the column's
        # server_default supplies False, so an ingest against a database
        # where the migration hasn't landed yet still succeeds (see
        # MeetingPage.best_effort's comment).
        if payload.get("best_effort") and await _best_effort_available(session):
            page.best_effort = True
        session.add(page)
        await session.flush()  # assigns page.id
    else:
        # Keep page-level fields fresh (title/video/agenda can improve
        # on a later, better resolve) without touching the slug.
        #
        # Real bug fixed 2026-08-16: `platform` was never in this list --
        # every other content field refreshed on re-ingest, but a page
        # created before its adapter existed (or before an adapter fix
        # landed, e.g. escribe.py's/civicclerk.py's YouTube-delegation
        # fix) stayed frozen at whatever platform value it had on first
        # creation forever, even once the content itself was demonstrably
        # fixed by a later re-ingest. Confirmed live: 3 TelVue pages kept
        # showing platform="unknown" after building telvue.py and
        # re-ingesting them, despite real segments/agenda_items/video_url
        # all having updated correctly. Safe to always trust the fresh
        # payload's platform (not truthy-gated like the others) --
        # `payload["platform"]` is never blank, and confirmed every
        # partial-push caller (scripts/fetch_youtube_transcripts.py)
        # already echoes the page's own current platform back rather
        # than hardcoding something else, so this can't regress an
        # already-correct page.
        page.platform = payload.get("platform") or page.platform
        # A file-name title never overwrites a page's existing title (a
        # hand fix like page 10200's, WO-925, must survive a re-ingest);
        # stored pages are not rewritten here either way.
        if title_is_file_name and page.title:
            pass
        else:
            page.title = page_title or page.title
        page.date = meeting_date
        # WO-215: rung 1b (WO-210, `MULTI_GOV_HOSTS`) answers `blank` --
        # gov_id `rtr:unknown:<host>` -- for EVERY re-ingest on a shared
        # host (YouTube, Vimeo, ClerkHQ, ...) that has no matching
        # per-video/channel/external-id pin, regardless of what identity
        # the page already carries. That answer means "no matching pin
        # on THIS re-ingest," not "this page has no government" -- a
        # page that already keyed to a real national or curated id (its
        # CURRENT `gov_id` isn't itself `rtr:unknown:*`) must keep its
        # whole identity (gov_id, gov_type, jurisdiction, tier) exactly
        # as it was, the same way a `manual_override` row already does
        # below. Without this, a routine re-ingest of an already-keyed,
        # unpinned page -- a caption run, a re-resolve, anything that
        # supplies a jurisdiction string -- would blank a correct id the
        # moment rung 1b shipped. Confirmed live: a DRY RUN of
        # `scripts/backfill_gov_id.py` against production proposed
        # exactly this downgrade on 825 YouTube-host rows before that
        # script got the matching guard (BACKLOG_DONE.md, WO-215).
        blank_downgrade = (
            gov.tier == TIER_BLANK
            and host
            and is_multi_gov_host(host)
            and page.gov_id
            and not page.gov_id.startswith("rtr:unknown:")
        )
        # A manual override (POST /internal/jurisdiction/override) is
        # deliberately never overwritten by a passive re-ingest -- a
        # human already looked at this specific row, and an ordinary
        # re-resolve's recomputed jurisdiction is exactly the guess the
        # override was written to correct. Only another explicit
        # override call can move it off this tier.
        # Truthy-gated on the INCOMING `jurisdiction`, not on the value
        # this computes -- WO-102. Before WO-99 this line read
        # `jurisdiction or page.jurisdiction`, so a payload with no
        # jurisdiction left the column alone. `_display_jurisdiction()`
        # returns the registry name whenever the tier is pinned or
        # registry, and that is non-empty even when the payload was
        # empty, so the `or` no longer protected anything: a
        # transcript-only push on a host with a fallback pin rewrote the
        # page's name to the PIN's government. Caught by
        # test_a_transcript_only_push_cannot_wipe_a_gov_id --
        # `napa.granicus.com` is pinned to Napa COUNTY, so the City of
        # Napa's pages were renamed "Napa County, CA" by a caption run.
        if (
            identity_supplied
            and page.jurisdiction_confidence != _MANUAL_OVERRIDE_CONFIDENCE
            and not blank_downgrade
        ):
            page.jurisdiction = (
                _display_jurisdiction(gov, jurisdiction) or page.jurisdiction
            )
        # meeting_body/jurisdiction_confidence only refresh alongside a
        # real new jurisdiction value -- same truthy-gated pattern as
        # jurisdiction itself just above, so a later resolve with no
        # jurisdiction at all can't silently wipe a previously-split body.
        if (
            identity_supplied
            and page.jurisdiction_confidence != _MANUAL_OVERRIDE_CONFIDENCE
            and not blank_downgrade
        ):
            page.meeting_body = payload.get("meeting_body") or _resolved_meeting_body(
                gov, jx_result
            )
            page.jurisdiction_confidence = gov.tier
            # The raw string is evidence, not a decision, so it is kept
            # even on a manual_override row -- but only when the payload
            # actually carried one (a transcript-only push has nothing
            # to record).
        if payload.get("jurisdiction"):
            page.jurisdiction_raw = payload["jurisdiction"]
        # The identity, on the same manual_override guard as the display
        # name above and for the same reason: POST
        # /internal/jurisdiction/override sets `gov_id` directly now, so a
        # human's answer here is exactly the thing a passive re-resolve
        # would overwrite with the guess it was written to correct. Only
        # another explicit override moves it.
        #
        # Truthy-gated on `jurisdiction`, exactly like the display name
        # and `meeting_body` above -- WO-102.
        #
        # This was NOT gated, on the stated grounds that "every caller
        # passes the page's jurisdiction through, so `gov` is recomputed
        # from the same inputs every time". That was never checked and it
        # is false: `scripts/fetch_youtube_transcripts.py` deliberately
        # omits title/date/jurisdiction/agenda_items, and says so in its
        # own comment -- "ingest keeps the page's existing values for
        # anything the payload doesn't provide". So a transcript-only
        # push resolved an EMPTY name, got tier `blank`, and overwrote a
        # correct `us:place:...` with `rtr:unknown:<host>`. Every routine
        # YouTube caption run would have degraded the rows it touched.
        #
        # An id can still go back to NULL, which is the honest "not
        # resolved yet" state -- it just takes a payload that actually
        # carries a jurisdiction, i.e. a real re-resolve rather than a
        # partial push. That is the same contract the columns beside it
        # have always had.
        #
        # EXCEPT `blank_downgrade` (WO-215, see above): on a
        # `MULTI_GOV_HOSTS` host, tier `blank` means "no matching pin,"
        # never "not resolved yet," so an id that was already keyed to a
        # real government does NOT go back to NULL (or to
        # `rtr:unknown:<host>`) on this path -- only an explicit
        # override, or a resolve that lands on a different real tier,
        # can move it.
        if (
            identity_supplied
            and page.jurisdiction_confidence != _MANUAL_OVERRIDE_CONFIDENCE
            and not blank_downgrade
        ):
            page.gov_id = gov.gov_id or None
            page.gov_type = gov.gov_type or None
        # Channel columns: truthy-gated and never cleared, like
        # meeting_kind below -- a transcript-only push carries neither.
        if payload.get("video_channel"):
            page.video_channel = payload["video_channel"]
        if payload.get("video_channel_id"):
            page.video_channel_id = payload["video_channel_id"]
        # Truthy-gated and never cleared: no adapter sets this today, so
        # an ingest that omits it must not wipe a kind an override wrote
        # (decision D2a -- NULL means `meeting`, and a press conference
        # marked by hand should survive the next re-ingest).
        if payload.get("meeting_kind"):
            page.meeting_kind = payload["meeting_kind"]
        # Truthy-gated like every other refresh field above: an adapter
        # that names the governing body itself overrides both the stored
        # value and the jurisdiction-split fallback just applied, but a
        # payload that omits it (every partial transcript-only pusher)
        # can never clear one.
        if payload.get("meeting_body"):
            page.meeting_body = payload["meeting_body"]
        # WO-2042: a different video file (not just a fresh signature on
        # the same one) means a "no sound" / "source gone" note no longer
        # describes it, so the note is dropped and the page is tried again.
        if _media_address_changed(page.video_url, payload.get("video_url")):
            await _clear_source_gone_markers(session, page.id)
        page.video_url = payload.get("video_url") or page.video_url
        page.video_format = payload.get("video_format") or page.video_format
        # Truthy-gated like agenda_items below: a payload without parts
        # (every partial pusher) never clears a stored list.
        incoming_parts = normalize_video_parts(payload.get("video_segments"))
        if incoming_parts:
            page.video_parts = merge_video_parts(incoming_parts, page.video_parts)
        if payload.get("agenda_items"):
            page.agenda_items = payload["agenda_items"]
        # Same truthy-gated pattern as agenda_items just above, not an
        # unconditional overwrite -- a partial ingest payload that omits
        # these fields entirely (e.g. scripts/fetch_youtube_transcripts.py's
        # transcript-only push) defaults to []/None via Pydantic, and an
        # unconditional overwrite would silently wipe a real warning/link
        # a fuller earlier resolve had found. Same accepted tradeoff
        # agenda_items already has: a warning that's since been resolved
        # won't auto-clear until a fuller re-resolve explicitly says so.
        if payload.get("video_warnings"):
            page.video_warnings = payload["video_warnings"]
        page.agenda_link = payload.get("agenda_link") or page.agenda_link
        page.packet_link = payload.get("packet_link") or page.packet_link
        # Truthy-gated, i.e. this flag can be *set* by a re-ingest but
        # never cleared by one -- same shape as agenda_items /
        # video_warnings just above, and for the same concrete reason,
        # sharpened by what this particular field means. Every
        # transcript-only pusher (scripts/fetch_youtube_transcripts.py,
        # transcribe_backlog_locally.py, retranscribe_first_chunk.py)
        # sends a partial payload with no best_effort key at all, which
        # IngestRequest defaults to False; an unconditional overwrite
        # would let any of them silently un-flag a genuinely unverified
        # page. For a trust signal specifically, erring toward
        # still-flagged is the safe direction -- a stale True costs one
        # extra row in the /internal/low-trust-pages review queue, while
        # a wrongly-cleared True is exactly the blind spot this whole
        # column exists to close. Accepted residual (logged in
        # BACKLOG.md): a page later re-resolved by a real adapter keeps
        # the flag until a human clears it, so the queue needs pruning by
        # hand rather than draining itself.
        if payload.get("best_effort") and await _best_effort_available(session):
            page.best_effort = True
        # Reassigning a column to its *current* value doesn't dirty it
        # for SQLAlchemy's purposes, so `onupdate=func.now()` silently
        # never fires on a re-ingest whose content is byte-identical to
        # what's already stored -- the common case for a re-check that
        # finds nothing new. That left `updated_at` permanently stuck on
        # a stale page (confirmed live: a backdated page stayed "stale"
        # forever, re-triggering the opportunistic re-check in
        # app/main.py on every single hit instead of once per
        # ARCHIVE_RECHECK_AFTER window). Touch it explicitly so
        # `updated_at` always means "last time this page was actually
        # checked," independent of whether anything changed.
        page.updated_at = datetime.now(timezone.utc)

    await _ensure_alias(session, input_url_normalized, page.id)
    await _ensure_alias(session, source_url_normalized, page.id)
    # WO-256: this government's hub slug, stored rather than left to be
    # recomputed from whatever its name is on the day a reader arrives.
    # `page.gov_id`, not `gov.gov_id`: the guards above can decline to
    # write a resolved id (a manual override, WO-215's blank_downgrade),
    # and the slug must follow the identity the page actually CARRIES.
    # Flushed first so a brand-new page is counted by the gate's own
    # page-count query in this same transaction.
    await session.flush()
    await hub_slugs.record_government(
        session, page.gov_id, live_hub_slug(page.gov_id, page.jurisdiction)
    )
    # WO-1083: a new or freshly-identified page changes _hub_groups()'s
    # page counts (and, for a newly-keyed government, its group entirely)
    # -- invalidate rather than waiting out the cache's TTL, so ingest
    # shows up on its hub immediately. See hub_groups_cache.py.
    hub_groups_cache.invalidate()
    return page, created


def _is_real_improvement(
    current_default: TranscriptVersion,
    new_language: Optional[str],
    new_segments: Optional[list] = None,
) -> bool:
    """True if a freshly-created TranscriptVersion (which always has real
    segments -- ingest_resolution() only creates one `if segments:`) is a
    genuine improvement over the page's current default, and should be
    promoted over it. Narrowly scoped to three cases (see
    BACKLOG_DONE.md): an English version over a non-English default
    (2026-09-29, Ryan's "default to English" call), and the two confirmed
    real bugs: the default had no real segments at all, or it
    had segments but no detected language and the fresh one has one
    (exactly the Dublin, CA bug -- a Swagit page ingested before language
    detection was wired up for that adapter). Deliberately *not* a
    blanket "always promote the newest" rule -- if the current default
    already has both real segments and a language, a fresh duplicate-ish
    version isn't confidently better, so it's left alone rather than
    flip-flopping the default unpredictably.
    """
    if not current_default.segments:
        return True
    # Ryan, 2026-10-03: a default that holds only speaker tags and almost no
    # words (label-only captions from a station feed, 50 Cablecast pages found
    # 2026-10-02) has "segments" but no real transcript. It counts as no
    # transcript here, so a fresh push with real words replaces it. A fresh
    # push that is itself sparse does not.
    sparse_default = caption_text_is_sparse(list(current_default.segments or []))[0]
    if sparse_default and not (
        new_segments is not None and caption_text_is_sparse(list(new_segments or []))[0]
    ):
        return True
    # 2026-09-29 (Ryan): English is the default on an Archive page. A
    # fresh English version replaces a default in another known language
    # -- e.g. a Spanish TelVue track that was the only one stored. The
    # reverse never happens: a non-English push never unseats English.
    if new_language == "en" and current_default.language not in (None, "en"):
        return True
    return not current_default.language and bool(new_language)


async def _store_alternate_transcripts(
    session,
    page_id: int,
    alternates: list,
    primary_language: Optional[str],
    source: str,
) -> None:
    """Store each extra caption track from a push (ResolvedMeeting.
    alternate_transcripts) as a non-default TranscriptVersion, so the
    page's version picker can offer it. Added 2026-09-29 for TelVue pages
    with an English and a Spanish track (Tahoe Truckee Media, Fitchburg
    Access TV); every adapter that fills alternate_transcripts benefits.

    Kept narrow so the picker never shows a wrong or confusing label:
    - a track with no detected language is skipped (never guessed);
    - a track in the primary track's own language is skipped (two
      "English (sourced)" entries would be indistinguishable);
    - only the first track per language is kept;
    - an identical version already on the page (same language, source and
      content) is not stored twice;
    - never is_default: the primary track's own rules pick the default.
    """
    seen = {primary_language} if primary_language else set()
    for alt in alternates:
        language = alt.get("language")
        alt_segments = alt.get("segments") or []
        if not language or not alt_segments or language in seen:
            continue
        seen.add(language)
        content_hash = _content_hash(alt_segments)
        exists = (
            (
                await session.execute(
                    select(TranscriptVersion.id).where(
                        TranscriptVersion.meeting_page_id == page_id,
                        TranscriptVersion.language == language,
                        TranscriptVersion.source == source,
                        TranscriptVersion.content_hash == content_hash,
                    )
                )
            )
            .scalars()
            .first()
        )
        if exists is not None:
            continue
        session.add(
            TranscriptVersion(
                meeting_page_id=page_id,
                language=language,
                source=source,
                is_default=False,
                segments=alt_segments,
                transcript_warnings=[],
                content_hash=content_hash,
            )
        )
    await session.flush()


# WO-925: two caption sets count as "the same source recording" when their
# last cues end within this many seconds of each other.
_SAME_SOURCE_END_TOLERANCE_SECONDS = 120


def _last_cue_end(segments) -> Optional[float]:
    ends = [
        seg.get("end")
        for seg in (segments or [])
        if isinstance(seg, dict) and isinstance(seg.get("end"), (int, float))
    ]
    return max(ends) if ends else None


def _copy_early_marker_to_default(
    current_default: TranscriptVersion,
    new_segments: list,
    new_warnings,
    new_language: Optional[str],
    new_source: str,
) -> bool:
    """Attach the partial-coverage warning from a freshly pushed, not
    promoted version to the page's default version, when both hold the
    same language and source and their last cues end within
    `_SAME_SOURCE_END_TOLERANCE_SECONDS`. Returns True when it changed
    the default. Touches only the one marker, like the identical re-push
    path in ingest_resolution()."""
    early = next(
        (w for w in (new_warnings or []) if _EARLY_TRUNCATION_MARKER in w), None
    )
    if early is None:
        return False
    if current_default.language != new_language or current_default.source != new_source:
        return False
    already = current_default.transcript_warnings or []
    if any(_EARLY_TRUNCATION_MARKER in w for w in already):
        return False
    old_end = _last_cue_end(current_default.segments)
    new_end = _last_cue_end(new_segments)
    if old_end is None or new_end is None:
        return False
    if abs(old_end - new_end) > _SAME_SOURCE_END_TOLERANCE_SECONDS:
        return False
    current_default.transcript_warnings = [*already, early]
    return True


def _default_looks_like_copied_agenda(
    current_default: TranscriptVersion, agenda_items: list
) -> bool:
    """True if the page's current default TranscriptVersion is actually
    just a copy of the meeting's agenda items, not a genuine transcript --
    a real, confirmed historical bug (see BACKLOG_DONE.md's Yountville
    entry) from a since-removed code path that briefly folded
    `agenda_items` into `segments`. Detected structurally (same count,
    identical text in the same order) against the *freshly resolved*
    agenda_items in this ingest's own payload, rather than by matching
    old warning-message text -- a structural check generalizes to any
    page with the same underlying data shape, not just the one page this
    bug was first found on.
    """
    seg_texts = [s.get("text") for s in (current_default.segments or [])]
    agenda_texts = [a.get("text") for a in (agenda_items or [])]
    return bool(seg_texts) and seg_texts == agenda_texts


# Real incident, 2026-08-18: scripts/backfill_search_vocabulary.py passed
# an entire 200-page batch's *union* of distinct words -- 62,000+ of them
# -- to one call, which built one INSERT with one bound parameter per
# word and hit PostgreSQL's hard 65535-bound-parameters-per-statement
# protocol limit. A single ingest_resolution() call (one page's words,
# a few hundred to a couple thousand) never came close, so this had never
# been exercised before the backfill script's batch-sized calls existed.
# Chunked here, in the shared helper, so every caller is protected, not
# just the one that happened to trigger it -- 2000 is comfortably under
# the hard limit with room for other statements on the same connection,
# not tuned against any real measured ceiling.
_VOCAB_UPSERT_CHUNK_SIZE = 2000


async def _upsert_vocabulary_words(session, words: set) -> None:
    """Inserts any of `words` not already in `search_vocabulary`, ignoring
    duplicates -- many pages share common words, and the table is a
    distinct, page-agnostic set (see SearchVocabulary's docstring for
    why no page association is needed). Dialect-dispatched because
    `ON CONFLICT DO NOTHING` needs the dialect-specific `insert()`
    construct; runs on both SQLite and Postgres so the write path stays
    dialect-agnostic and testable without a live Postgres, same
    principle as search_corpus itself -- only the *query* side
    (crud._vocab_available()) is Postgres-only.
    """
    # No real English word or plausible transcription token is anywhere
    # near this long -- guards against a pathological run (a pasted URL,
    # an ID string with no whitespace) exceeding the word column's
    # String(255) and failing the whole ingest transaction on Postgres.
    words = sorted({w for w in words if len(w) <= 255})
    if not words:
        return
    if session.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    for start in range(0, len(words), _VOCAB_UPSERT_CHUNK_SIZE):
        chunk = words[start : start + _VOCAB_UPSERT_CHUNK_SIZE]
        stmt = (
            dialect_insert(SearchVocabulary)
            .values([{"word": w} for w in chunk])
            .on_conflict_do_nothing()
        )
        await session.execute(stmt)


async def _refresh_search_corpus(session, page: MeetingPage) -> None:
    """Recompute `page.search_corpus` from the page's current metadata +
    every linked TranscriptVersion's segments (flushed, not necessarily
    committed -- runs inside the caller's session). Must be called from
    every path that creates a TranscriptVersion or changes title/
    jurisdiction/agenda_items -- as of 2026-08-17 that's
    ingest_resolution() and the worker's transcription-completion path in
    report_chunk_result(). The latter was a real gap found the same day
    the SQL-side search shipped: a Whisper transcript that finished after
    a page's last ingest never made it into the corpus, so on Postgres
    (where the corpus is the authoritative match, see list_pages()) that
    meeting's transcript text was silently unsearchable until something
    re-ingested the page.

    Also upserts the corpus's distinct real words into `search_vocabulary`
    (Search Step 2b) -- the same choke point that keeps search_corpus
    itself in sync is the natural place to keep the vocabulary in sync
    too, rather than duplicating this call at both real call sites.
    """
    all_segments = await _page_segment_texts(session, page.id)
    page.search_corpus = compute_search_corpus(
        page.title, page.jurisdiction, page.agenda_items, all_segments
    )
    await _upsert_vocabulary_words(session, tokenize(page.search_corpus))
    await _refresh_meeting_highlight(session, page, all_segments)


# The only segment fields the search corpus and the highlight read.
_CORPUS_SEGMENT_KEYS = ("start", "end", "text")

# Most versions whose text goes into a page's search corpus and highlight.
# Hamilton OH's 2026-08-12 council page had 1,197 versions, nearly all
# re-transcriptions of the same meeting (WO-1996); reading them all is what
# ran the workers out of memory, and the 11th near-copy adds nothing a
# search would miss.
MAX_CORPUS_VERSIONS = 10


async def _page_segment_texts(session, page_id: int) -> list:
    """Segments for a page's search corpus and highlight, cut down to
    `_CORPUS_SEGMENT_KEYS`, from at most `MAX_CORPUS_VERSIONS` versions,
    read one version at a time.

    Which versions: the default first, then any not made by our own
    transcription (a government's captions keep their place, since their
    wording differs from ours), then the newest. `list_pages()` still
    wants a demoted version's text to count; this keeps that for every
    page with up to 10 versions, which is nearly all of them.

    Why (WO-1996, 2026-12-13): the earlier single SELECT held every
    version's full segment JSON at once, and `promote_transcript_version()`
    loaded the same rows again. On the Hamilton page that was ~1.2 million
    segments, and both 2 GB transcription workers were killed on the last
    chunk every try, while transcribing that chunk peaked at 0.45 GB.
    """
    version_ids = (
        (
            await session.execute(
                select(TranscriptVersion.id)
                .where(TranscriptVersion.meeting_page_id == page_id)
                .order_by(
                    TranscriptVersion.is_default.desc(),
                    (TranscriptVersion.source != "transcribed").desc(),
                    TranscriptVersion.created_at.desc(),
                    TranscriptVersion.id.desc(),
                )
                .limit(MAX_CORPUS_VERSIONS)
            )
        )
        .scalars()
        .all()
    )
    out = []
    for version_id in version_ids:
        segments = (
            await session.execute(
                select(TranscriptVersion.segments).where(
                    TranscriptVersion.id == version_id
                )
            )
        ).scalar_one_or_none()
        out.append(
            [
                {k: seg.get(k) for k in _CORPUS_SEGMENT_KEYS if k in seg}
                for seg in (segments or [])
                if isinstance(seg, dict)
            ]
        )
        del segments
    return out


async def _refresh_meeting_highlight(session, page: MeetingPage, all_segments) -> None:
    """Recompute this page's stored `meeting_highlights` row from the
    segments `_refresh_search_corpus()` just gathered.

    Same choke-point argument as the vocabulary upsert above, and folded
    into the same call for the same reason: every path that creates a
    TranscriptVersion already reaches here, so a page cannot end up with
    a transcript and no highlight (or, worse, a highlight quoting a
    transcript that has since been replaced).

    **Non-fatal by construction, including the database write.** A
    highlight is page *decoration* -- the state/hub pages render fine
    without one, and the backfill script picks up anything missing --
    while this function runs inside the *ingest* transaction. Letting it
    fail an ingest would trade a missing snippet for a lost transcript,
    which is a strictly worse outcome.

    That guarantee needs a SAVEPOINT, not just a `try`. On Postgres a
    failed statement poisons the surrounding transaction until it is
    rolled back, so catching the exception here and continuing would
    still fail at the caller's `commit()` -- the transcript would be lost
    anyway, just with a more confusing traceback. `begin_nested()` scopes
    the damage: the savepoint rolls back, the outer ingest transaction
    survives intact, and the page simply has no highlight until the next
    ingest or backfill run.
    """
    logger = logging.getLogger(__name__)
    try:
        payload = compute_highlight_payload(all_segments)
    except Exception:  # pragma: no cover - defensive, see docstring
        logger.exception("highlight computation failed for page id=%s", page.id)
        return

    highlight = payload["highlight"]
    if highlight is None:
        # Nothing quotable (empty/short/all-procedural transcript). Drop
        # any previous row rather than leaving a stale quote behind -- a
        # re-transcription that got *worse* must not keep showing the
        # old text as if it were current.
        try:
            async with session.begin_nested():
                await session.execute(
                    delete(MeetingHighlight).where(
                        MeetingHighlight.meeting_page_id == page.id
                    )
                )
        except Exception:  # pragma: no cover - defensive, see docstring
            logger.exception("highlight delete failed for page id=%s", page.id)
        return

    values = {
        "meeting_page_id": page.id,
        "start_seconds": highlight["start"],
        "text": highlight["text"],
        "topics": highlight["topics"],
        "topic_moments": payload["topic_moments"],
        "topics_version": TOPICS_VERSION,
        "computed_at": datetime.now(timezone.utc),
    }
    if session.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    stmt = dialect_insert(MeetingHighlight).values(**values)
    try:
        async with session.begin_nested():
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[MeetingHighlight.meeting_page_id],
                    set_={k: v for k, v in values.items() if k != "meeting_page_id"},
                )
            )
    except Exception:  # pragma: no cover - defensive, see docstring
        logger.exception("highlight write failed for page id=%s", page.id)


async def _record_embedded_captions_note(session, page_id: int, note: str) -> None:
    """WO-1065: keep the "captions are embedded" note on a page that has no
    caption text yet. Creates an empty default version to carry it (as
    record_youtube_video_status() does) or adds it to an empty default.
    Never touches a default that has segments."""
    default_version = (
        (
            await session.execute(
                select(TranscriptVersion).where(
                    TranscriptVersion.meeting_page_id == page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        )
        .scalars()
        .first()
    )
    if default_version is None:
        session.add(
            TranscriptVersion(
                meeting_page_id=page_id,
                language=None,
                source="sourced",
                is_default=True,
                segments=[],
                transcript_warnings=[note],
                content_hash=_EMPTY_CONTENT_HASH,
            )
        )
        await session.flush()
        return
    if default_version.segments:
        return
    existing = default_version.transcript_warnings or []
    if not any(EMBEDDED_CAPTIONS_MARKER in w for w in existing):
        default_version.transcript_warnings = [*existing, note]


async def ingest_resolution(payload: dict[str, Any], input_url_normalized: str) -> dict:
    """Create a MeetingPage (or attach a new TranscriptVersion to an
    existing one) from a resolver push. `payload` is the resolver's
    ResolvedMeeting.model_dump() shape: platform, source_url, external_id,
    title, date, jurisdiction, video_url, video_format, segments,
    agenda_items, transcript_language, transcript_warnings, best_effort.
    `source` is an
    optional extra key (not part of ResolvedMeeting itself -- Archive-only)
    defaulting to "sourced" when absent, same as every existing caller
    (the resolver's own push, bulk_ingest.py, fetch_youtube_transcripts.py
    all omit it). scripts/transcribe_backlog_locally.py is the one real
    caller that sets it to "transcribed" explicitly -- without this,
    locally-Whisper-transcribed content pushed through this same endpoint
    would silently get labeled "sourced" (a real government caption),
    losing the meeting_page.html disclaimer and other source=="transcribed"
    -gated behavior real self-transcribed content already gets when the
    worker writes it directly (see report_chunk_result() below) -- a
    hallucination-risk mislabeling this repo has already flagged as a real
    reputational concern (BACKLOG.md's "tiny" quality findings), not a
    cosmetic one.

    Also handles promoting/demoting the page's default TranscriptVersion
    when warranted -- see _is_real_improvement() and
    _default_looks_like_copied_agenda() above, and BACKLOG_DONE.md for
    the two real bugs (Dublin, Yountville) this closes. Only ever touches
    an *existing* default; a brand-new page's first version is already
    is_default=True from creation, nothing more to do.
    """
    segments = payload.get("segments") or []
    agenda_items = payload.get("agenda_items") or []
    source = payload.get("source") or "sourced"

    # Systemic backstop for a real, confirmed-twice failure shape (see
    # suspicious_source.py's own module docstring): a vendor's own
    # staging/UAT tenant or shared demo content getting ingested with
    # full trust. Forces the existing low-trust-queue treatment rather
    # than rejecting outright -- a false positive here costs one human
    # review, a false negative ships fabricated content as if real.
    suspicious_reason = suspicious_source_reason(
        payload.get("source_url") or input_url_normalized
    )
    if suspicious_reason:
        payload = {**payload, "best_effort": True}
        logging.getLogger(__name__).warning(
            "Suspicious source flagged for review (forced best_effort): %s -- %s",
            input_url_normalized,
            suspicious_reason,
        )

    async with async_session() as session:
        page, page_created = await _find_or_create_page(
            session, payload, input_url_normalized
        )

        current_default = (
            (
                await session.execute(
                    select(TranscriptVersion).where(
                        TranscriptVersion.meeting_page_id == page.id,
                        TranscriptVersion.is_default.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )

        new_version_id = None
        # Tracks whichever TranscriptVersion this push's content actually
        # corresponds to -- either the id of one freshly created here, or
        # (when a content-hash duplicate already exists, e.g. re-running
        # this same transcription a second time) that existing version's
        # id. Kept as a separate variable from new_version_id on purpose:
        # the auto-promotion check right below must still only ever fire
        # for a genuinely *new* version (new_version_id), never re-promote
        # an old duplicate just because it was pushed again -- but a caller
        # asking "what version does this push correspond to" (e.g.
        # scripts/transcribe_backlog_locally.py's --promote) needs an id
        # either way. Real gap this closes, found live re-transcribing
        # Boulder County (see BACKLOG_DONE.md): the fixed transcript's
        # content already matched a non-default version from an earlier
        # real (non-dry-run) push during the original bug investigation,
        # so nothing "new" was created on this call, but there was still a
        # real, promotable version to point at.
        matched_version_id = None
        # WO-926: True when this push matched an existing HIDDEN version
        # by content hash (see the duplicate branch below).
        duplicate_is_hidden = False

        if segments:
            language = payload.get("transcript_language")
            content_hash = _content_hash(segments)

            # Dedup is scoped to the same `source` value too -- otherwise
            # a "transcribed" push could never dedup against an earlier
            # identical "transcribed" push (it would only ever check
            # against "sourced" rows), creating a fresh duplicate version
            # every time the same meeting gets re-transcribed with the
            # same result.
            duplicate = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id,
                            TranscriptVersion.language == language,
                            TranscriptVersion.source == source,
                            TranscriptVersion.content_hash == content_hash,
                        )
                    )
                )
                .scalars()
                .first()
            )

            if duplicate is None:
                any_version = (
                    (
                        await session.execute(
                            select(TranscriptVersion).where(
                                TranscriptVersion.meeting_page_id == page.id
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                version = TranscriptVersion(
                    meeting_page_id=page.id,
                    language=language,
                    source=source,
                    is_default=any_version is None,
                    segments=segments,
                    transcript_warnings=payload.get("transcript_warnings") or [],
                    content_hash=content_hash,
                )
                session.add(version)
                await session.flush()  # assigns version.id
                new_version_id = version.id
                matched_version_id = version.id
            else:
                matched_version_id = duplicate.id
                duplicate_is_hidden = not duplicate.is_default
                # WO-923: an identical re-push used to change nothing, so
                # a page whose captions were already archived could never
                # pick up the partial-transcript warning from a fresh
                # resolve (the Rhode Island Senate page: same cues, new
                # finding). Attach that one marker to the existing
                # version; every other warning stays as first stored.
                early = next(
                    (
                        w
                        for w in (payload.get("transcript_warnings") or [])
                        if _EARLY_TRUNCATION_MARKER in w
                    ),
                    None,
                )
                already = duplicate.transcript_warnings or []
                if early and not any(_EARLY_TRUNCATION_MARKER in w for w in already):
                    duplicate.transcript_warnings = [*already, early]

        if segments:
            await _store_alternate_transcripts(
                session,
                page.id,
                payload.get("alternate_transcripts") or [],
                payload.get("transcript_language"),
                source,
            )

        if current_default is not None:
            if new_version_id is not None and _is_real_improvement(
                current_default, payload.get("transcript_language"), segments
            ):
                await promote_transcript_version(session, page.id, new_version_id)
            elif new_version_id is not None or duplicate_is_hidden:
                # WO-926: also when this push matched an existing hidden
                # version. The Edina MN page (3645) was pushed once before
                # WO-925 was live, which stored the fresh text as a hidden
                # version; every re-check after the deploy then matched that
                # hidden version as an identical duplicate and this rule
                # never ran, so the shown version stayed unmarked. Same
                # conservative conditions as below (same language and
                # source, last cues within 120 seconds), so a shown version
                # that really runs to the end of the meeting is untouched.
                # WO-925: the new version was not promoted, so the page keeps
                # rendering the old default. A partial-coverage warning
                # describes the SOURCE captions, not one text variant, so
                # if the old default ends where the new cues end, it gets
                # the warning too. Without this the Edina MN page (same
                # cues, changed text, so a different content hash) kept the
                # warning on a hidden version only.
                _copy_early_marker_to_default(
                    current_default,
                    segments,
                    payload.get("transcript_warnings"),
                    payload.get("transcript_language"),
                    source,
                )
            elif new_version_id is None and _default_looks_like_copied_agenda(
                current_default, agenda_items
            ):
                current_default.is_default = False

        # WO-1065: a push with no segments normally stores no version, so
        # its warnings are lost. The "captions are embedded" note must
        # survive: find_auto_transcription_candidate() puts those pages
        # first. Stored the same way record_youtube_video_status() stores
        # its notes, and only on a default that has no segments.
        if not segments:
            embedded_note = next(
                (
                    w
                    for w in payload.get("transcript_warnings") or []
                    if EMBEDDED_CAPTIONS_MARKER in w
                ),
                None,
            )
            if embedded_note:
                await _record_embedded_captions_note(session, page.id, embedded_note)

        # Recomputed unconditionally on every ingest, not just when a new
        # version is created -- cheap (one extra indexed SELECT), and
        # simpler than special-casing "did anything relevant change".
        # Covers every trigger case: page.title/jurisdiction/agenda_items
        # were already updated above via _find_or_create_page(), and any
        # new TranscriptVersion is already flushed above, so this SELECT
        # sees fresh state for both. Promotion/demotion alone never
        # changes this: the corpus covers every version's text regardless
        # of is_default (see list_pages()'s docstring), so which version
        # is currently default doesn't affect what's in the corpus.
        await _refresh_search_corpus(session, page)

        await session.commit()
        # version_id is matched_version_id above: the TranscriptVersion this
        # push's content corresponds to (freshly created or an existing
        # content-hash duplicate), or None when there were no segments to
        # ingest at all. Added 2026-08-16: previously nothing surfaced this
        # at all, a real gap hit re-transcribing Boulder County/Port
        # Coquitlam after the seam-duplication/phase-cancellation fixes (see
        # BACKLOG_DONE.md) -- promoting the relevant version requires its
        # id, and the page's existing default already has segments+
        # language, so _is_real_improvement() alone won't auto-promote a
        # fresh push.
        # page_id/created: consumed by /internal/ingest's social
        # auto-posting hook (archive/main.py + archive/utils/social.py) --
        # `created` is the only signal that distinguishes "a brand-new
        # permanent page just came into existence" from the far more
        # common re-ingest of an existing one. Extra keys are harmless to
        # every pre-existing caller (they read slug/url/version_id only).
        return {
            "slug": page.slug,
            "url": f"/m/{page.slug}",
            "version_id": matched_version_id,
            "page_id": page.id,
            "created": page_created,
        }


async def claim_social_post(meeting_page_id: int, network: str) -> Optional[int]:
    """Insert the dedup row for a (page, network) announcement *before*
    any network call is made -- returns the new row's id, or None when a
    row already exists (someone else already claimed/posted this target).
    Claim-first is the whole point of the SocialPost table (see its model
    docstring): the unique constraint turns a race between two concurrent
    ingests of the same brand-new page into one post and one silent skip,
    never two public posts.
    """
    async with async_session() as session:
        row = SocialPost(
            meeting_page_id=meeting_page_id, network=network, status="pending"
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:
            return None
        return row.id


async def finish_social_post(
    post_id: int,
    *,
    status: str,
    post_uri: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    """Record how a claimed announcement actually went ("posted" with the
    network's own permalink, or "failed" with the error text). A "failed"
    row deliberately keeps its claim -- no automatic retry loop reposts
    it -- so a transient network error costs one missed announcement, not
    a risk of duplicates; see archive/utils/social.py's module docstring
    for that tradeoff.
    """
    async with async_session() as session:
        row = await session.get(SocialPost, post_id)
        if row is None:
            return
        row.status = status
        row.post_uri = post_uri
        row.error = error
        await session.commit()


async def list_all_page_urls() -> list[dict]:
    """Every archived page's identity fields -- the backfill sweep's
    starting point (scripts/backfill_archived_pages.py), for re-resolving
    every page fresh so already-shipped adapter/jurisdiction fixes reach
    pages archived before they existed, not just new resolves going
    forward. `MeetingPage.jurisdiction` (and every other field) is only
    ever set at ingest time -- nothing re-checks an already-archived page
    on its own, confirmed live 2026-08-13 against seven real, separate
    jurisdiction bugs that were already fixed in code but still showing
    the old wrong value because the pages themselves were never
    re-resolved (see BACKLOG.md's "archived pages don't self-heal" entry).

    Returns exactly what the resolver's own `_recheck_archived_page()`
    (app/main.py) needs: the real source URL to re-resolve, and the
    platform to pick the right adapter -- same shape convention as
    `list_youtube_pages_missing_transcripts()` above.
    """
    async with async_session() as session:
        pages = (
            (
                await session.execute(
                    select(MeetingPage).order_by(MeetingPage.created_at.asc())
                )
            )
            .scalars()
            .all()
        )

        return [
            {
                "slug": page.slug,
                "title": page.title,
                "platform": page.platform,
                "source_url_normalized": page.source_url_normalized,
                # Added 2026-08-22 for scripts/dedupe_rollup_transcripts.py,
                # whose whole affected population is "archived before WO-34
                # shipped" -- a page first archived after that date was
                # necessarily parsed with dedupe_rollup_cues() already in
                # place, so an ingest-date bound is what keeps that sweep's
                # candidate set from being every page on four platforms.
                # Free here (no extra query, no segments blob touched) and
                # purely additive for the existing consumer, which reads
                # slug/platform/source_url_normalized only.
                "created_at": page.created_at.isoformat() if page.created_at else None,
                # Added WO-295 for scripts/backfill_archived_pages.py's
                # --missing-channel-only: lets that sweep restrict to pages
                # whose video_channel is still NULL (the ~1,676 YouTube
                # pages WO-246's map-file backfill couldn't fill), instead
                # of re-resolving all ~3,464 affected pages -- each an
                # actual YouTube call that has to be paced from the drip
                # Mac. Free here, same reasoning as created_at above.
                "video_channel": page.video_channel,
            }
            for page in pages
        ]


# Every MeetingPage column a data-export consumer may see. Deliberately an
# explicit allowlist rather than `select(MeetingPage)`: `search_corpus` is a
# multi-hundred-KB derived blob per row that no export needs, and the
# review/ops columns (reviewed_at, no_video_stream_confirmed_at) are
# internal workflow state. Nothing here is account- or person-shaped --
# see WO-93 / the data-product brief in rtr-business.
_EXPORT_PAGE_COLUMNS = (
    MeetingPage.id,
    MeetingPage.slug,
    MeetingPage.platform,
    MeetingPage.external_id,
    MeetingPage.source_url_normalized,
    MeetingPage.title,
    MeetingPage.date,
    MeetingPage.jurisdiction,
    MeetingPage.jurisdiction_raw,
    MeetingPage.video_channel,
    MeetingPage.video_channel_id,
    MeetingPage.meeting_body,
    MeetingPage.jurisdiction_confidence,
    MeetingPage.gov_id,
    MeetingPage.gov_type,
    MeetingPage.meeting_kind,
    MeetingPage.video_url,
    MeetingPage.video_format,
    MeetingPage.agenda_items,
    MeetingPage.video_warnings,
    MeetingPage.agenda_link,
    MeetingPage.packet_link,
    MeetingPage.best_effort,
    MeetingPage.created_at,
    MeetingPage.updated_at,
)


async def list_pages_for_export(
    *,
    after_id: int = 0,
    limit: int = 200,
    include_segments: bool = False,
    created_after: Optional[datetime] = None,
    has_transcript: Optional[bool] = None,
    ids: Optional[Sequence[int]] = None,
) -> list[dict]:
    """Keyset-paginated, read-only page export behind
    GET /internal/export/pages (WO-93, 2026-09-01) -- the one bulk-read
    surface for building flat-file data samples over HTTP, so nothing
    outside this service ever needs a database connection (BACKLOG.md's
    standing "production access is HTTP-only" decision).

    Shape, per page: every column in _EXPORT_PAGE_COLUMNS, plus
    `versions` (every TranscriptVersion on the page, LIGHT -- id, language,
    source, is_default, segment_count, transcript_warnings, content_hash,
    created_at; default first) and, only when `include_segments` is set,
    `default_version_segments` (the default version's raw segments list).
    The light shape never touches a `segments` blob: segment_count is
    json_array_length() in SQL, so a 3-page metadata sweep of the whole
    Archive stays cheap. With segments, the caller is expected to page in
    small batches (the route caps `limit` at 100 in that mode).

    Pagination is `id > after_id ORDER BY id LIMIT limit` -- stable under
    concurrent ingests (a new page always has a higher id, so it lands at
    the end rather than shifting an OFFSET), and every request is bounded,
    which is what the standing decision above actually asks for.

    `created_after` is inclusive on MeetingPage.created_at. `has_transcript`
    True/False filters on the page's DEFAULT version having non-empty
    segments (content_hash != _EMPTY_CONTENT_HASH); None applies no filter.
    `ids` restricts the result to those page ids (still ordered and
    paginated the same way) -- what lets a consumer select pages from the
    light sweep and then fetch only *their* segments, instead of walking
    every blob in the table to reach a subset.
    """
    default_version_with_content = (
        select(TranscriptVersion.id)
        .where(
            TranscriptVersion.meeting_page_id == MeetingPage.id,
            TranscriptVersion.is_default.is_(True),
            TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
        )
        .correlate(MeetingPage)
        .exists()
    )
    conditions = [MeetingPage.id > after_id]
    if ids is not None:
        if not ids:
            return []
        conditions.append(MeetingPage.id.in_(list(ids)))
    if created_after is not None:
        conditions.append(MeetingPage.created_at >= created_after)
    if has_transcript is True:
        conditions.append(default_version_with_content)
    elif has_transcript is False:
        conditions.append(~default_version_with_content)

    async with async_session() as session:
        page_rows = (
            await session.execute(
                select(*_EXPORT_PAGE_COLUMNS)
                .where(*conditions)
                .order_by(MeetingPage.id.asc())
                .limit(limit)
            )
        ).all()
        if not page_rows:
            return []
        ids = [row.id for row in page_rows]

        version_rows = (
            await session.execute(
                select(
                    TranscriptVersion.id,
                    TranscriptVersion.meeting_page_id,
                    TranscriptVersion.language,
                    TranscriptVersion.source,
                    TranscriptVersion.is_default,
                    TranscriptVersion.content_hash,
                    TranscriptVersion.transcript_warnings,
                    TranscriptVersion.created_at,
                    func.json_array_length(TranscriptVersion.segments).label(
                        "segment_count"
                    ),
                )
                .where(TranscriptVersion.meeting_page_id.in_(ids))
                .order_by(
                    TranscriptVersion.meeting_page_id.asc(),
                    TranscriptVersion.is_default.desc(),
                    TranscriptVersion.created_at.asc(),
                    TranscriptVersion.id.asc(),
                )
            )
        ).all()

        segments_by_page: dict[int, list] = {}
        if include_segments:
            segment_rows = (
                await session.execute(
                    select(
                        TranscriptVersion.meeting_page_id, TranscriptVersion.segments
                    ).where(
                        TranscriptVersion.meeting_page_id.in_(ids),
                        TranscriptVersion.is_default.is_(True),
                    )
                )
            ).all()
            for page_id, segments in segment_rows:
                segments_by_page[page_id] = segments or []

    versions_by_page: dict[int, list[dict]] = {}
    for v in version_rows:
        versions_by_page.setdefault(v.meeting_page_id, []).append(
            {
                "id": v.id,
                "language": v.language,
                "source": v.source,
                "is_default": bool(v.is_default),
                "segment_count": int(v.segment_count or 0),
                "transcript_warnings": v.transcript_warnings or [],
                "content_hash": v.content_hash,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
        )

    result = []
    for row in page_rows:
        page = {
            "id": row.id,
            "slug": row.slug,
            "platform": row.platform,
            "external_id": row.external_id,
            "source_url_normalized": row.source_url_normalized,
            "title": row.title,
            "date": row.date,
            "jurisdiction": row.jurisdiction,
            # The adapter's own string, kept since 2026-09-10 -- NULL on
            # older rows. The inventory report and the pin worklist read
            # this to judge a borrowed (`inferred`) or pinned identity.
            "jurisdiction_raw": row.jurisdiction_raw,
            # The publishing account on a shared video host, and YouTube's
            # permanent channel id -- the keys channel rules are written
            # against (gov-id audit, 2026-09-10).
            "video_channel": row.video_channel,
            "video_channel_id": row.video_channel_id,
            "meeting_body": row.meeting_body,
            "jurisdiction_confidence": row.jurisdiction_confidence,
            # WO-99. The export is how rtr-discovery's feed roster and
            # the data-product samples read this archive, and `gov_id` is
            # the join key the whole estate was missing -- shipping the
            # column without shipping it here would be the "field exists
            # on the model but the hand-built dict doesn't include it"
            # bug this file has already had once.
            "gov_id": row.gov_id,
            "gov_type": row.gov_type,
            # NULL means `meeting` (decision D2a). Sent as-is rather than
            # defaulted, so a consumer can tell "this is an ordinary
            # meeting" from "this predates the column".
            "meeting_kind": row.meeting_kind,
            "video_url": row.video_url,
            "video_format": row.video_format,
            "agenda_items": row.agenda_items or [],
            "video_warnings": row.video_warnings or [],
            "agenda_link": row.agenda_link,
            "packet_link": row.packet_link,
            "best_effort": bool(row.best_effort),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "versions": versions_by_page.get(row.id, []),
        }
        if include_segments:
            page["default_version_segments"] = segments_by_page.get(row.id, [])
        result.append(page)
    return result


async def list_youtube_pages_missing_transcripts(
    platform: str = "youtube",
) -> list[dict]:
    """Every archived meeting page on `platform` with no *good* default
    transcript -- the "transcript wanted" queue. `platform="youtube"`
    (the default -- MUST behave byte-for-byte identically to before this
    parameter existed; every existing caller passes zero arguments) is
    consumed by scripts/fetch_youtube_transcripts.py;
    `platform="vimeo"` (WO-1147, 2026-09-27) is consumed by
    scripts/fetch_vimeo_transcripts.py. Both platforms share the same
    structural problem this queue exists to work around: this service's
    own Render IP can fetch neither's captions itself (YouTube --
    confirmed live 2026-08-10, even youtube-transcript-api, a different
    endpoint/recipe from the already-blocked yt-dlp and timedtext paths,
    gets IpBlocked from Render while working fine from a residential IP;
    Vimeo -- confirmed live 2026-09-26, every caption fetch gets a
    challenge page from Render's IP specifically, see BACKLOG.md's "Vimeo
    blocks Render" entry), so fetching happens off-server, from a
    residential/office connection, and gets pushed back through the
    normal /internal/ingest path. Any other `platform` value raises
    ValueError -- a programmer error (no other caller should ever pass
    one), not a runtime condition to handle gracefully.

    "No good transcript" reuses `_has_good_transcript()` (the same quality
    gate `list_transcription_backlog_candidates()` already uses) rather
    than the narrower "no is_default=True row at all" this used to check.
    Real gap fixed 2026-08-16 (WO-15, BACKLOG.md): a YouTube-backed page
    whose default transcript is *present but garbled* (e.g. a Whisper
    audio-fallback transcript that never got a real caption track) used to
    never resurface here at all, even though a real YouTube caption fetch
    -- strictly better than an audio transcription when it exists -- would
    fix it. `_has_good_transcript()` already covers the original "no
    is_default row" case too (no segments -> False), so this is a strict
    broadening, not a behavior change for the original case.

    Returns exactly the identity fields a push needs for
    _find_or_create_page() to match the existing page rather than
    creating a duplicate: platform, external_id, source_url_normalized.
    Vimeo pages return the exact same shape as YouTube ones, so the
    drip's caption lane can treat both platforms uniformly.

    Also excludes a page carrying a confirmed platform-specific
    permanent-failure transcript marker (YouTube: WO-135, 2026-09-09;
    Vimeo: WO-1147, 2026-09-27) -- see
    _has_youtube_permanent_transcript_failure()'s/
    _has_vimeo_permanent_transcript_failure()'s own docstrings. This is
    the actual mechanism that stops the corresponding fetch script
    re-queuing a page forever once it's confirmed the failure and
    recorded the marker: without this, the marker would be recorded but
    never actually consulted, and this queue would keep handing the same
    known-permanent page back out every single day.
    """
    if platform == "youtube":
        permanent_failure_check = _has_youtube_permanent_transcript_failure
    elif platform == "vimeo":
        permanent_failure_check = _has_vimeo_permanent_transcript_failure
    else:
        raise ValueError(
            f"list_youtube_pages_missing_transcripts: unsupported platform {platform!r} "
            "(must be 'youtube' or 'vimeo')"
        )

    async with async_session() as session:
        pages = (
            (
                await session.execute(
                    select(MeetingPage)
                    .where(MeetingPage.video_format == platform)
                    .order_by(MeetingPage.created_at.asc())
                )
            )
            .scalars()
            .all()
        )

        wanted = []
        for page in pages:
            if await _has_good_transcript(session, page.id):
                continue
            if await permanent_failure_check(session, page.id):
                continue
            row = {
                "slug": page.slug,
                "title": page.title,
                "platform": page.platform,
                "external_id": page.external_id,
                "source_url_normalized": page.source_url_normalized,
                "video_url": page.video_url,
            }
            if platform == "vimeo":
                # WO-1997: the Vimeo drip files a robots-disallowed video
                # as a queue line, and a queue line must keep its gov_id
                # (CLAUDE.md). Vimeo only, so the YouTube shape is unchanged.
                row["gov_id"] = page.gov_id
                row["date"] = page.date
            wanted.append(row)
        return wanted


# --- WO-1969: reader requests for audio transcripts of YouTube meetings ----


async def _page_for_url(session, url_normalized: str) -> Optional[MeetingPage]:
    """The page an input URL already landed on: alias first, then
    source_url_normalized. Same two paths as lookup_page_for_url()."""
    alias = (
        (
            await session.execute(
                select(MeetingPageUrlAlias).where(
                    MeetingPageUrlAlias.url_normalized == url_normalized
                )
            )
        )
        .scalars()
        .first()
    )
    if alias:
        page = await session.get(MeetingPage, alias.meeting_page_id)
        if page:
            return page
    return (
        (
            await session.execute(
                select(MeetingPage).where(
                    MeetingPage.source_url_normalized == url_normalized
                )
            )
        )
        .scalars()
        .first()
    )


def _youtube_video_id_of_page(page: MeetingPage) -> Optional[str]:
    vid = _extract_youtube_video_id(page.video_url or "")
    if vid:
        return vid
    ext = page.external_id or ""
    if ext.startswith("youtube:"):
        return ext[len("youtube:") :] or None
    return None


async def _has_transcribed_default(session, meeting_page_id: int) -> bool:
    """True when the page's default transcript is already our own audio
    transcript (source "transcribed", with segments). That is exactly when
    meeting_page.html stops showing the request button, so it is also when
    a reader's request counts as answered."""
    version = (
        (
            await session.execute(
                select(TranscriptVersion).where(
                    TranscriptVersion.meeting_page_id == meeting_page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        )
        .scalars()
        .first()
    )
    return bool(version and version.source == "transcribed" and version.segments)


# WO-2091: a Vimeo meeting's request shares the youtube_audio_requests
# table, keyed "vimeo:<video id>". The colon never appears in a YouTube id.
_VIMEO_REQUEST_PREFIX = "vimeo:"
_VIMEO_ID_RE = re.compile(r"vimeo\.com/(?:video/)?(\d{5,})")
_AUDIO_REQUEST_ID_MAX = 16  # YoutubeAudioRequest.video_id's column width


def _request_kind(is_vimeo: bool) -> dict:
    return {"youtube": False, "vimeo": True} if is_vimeo else {"youtube": True}


def _vimeo_request_key(video_url: Optional[str]) -> Optional[str]:
    match = _VIMEO_ID_RE.search(video_url or "")
    key = _VIMEO_REQUEST_PREFIX + match.group(1) if match else ""
    return key if key and len(key) <= _AUDIO_REQUEST_ID_MAX else None


def _audio_request_key(page: MeetingPage) -> Optional[str]:
    """The YoutubeAudioRequest.video_id a YouTube or Vimeo page is under."""
    if page.video_format == "vimeo":
        return _vimeo_request_key(page.video_url)
    return _youtube_video_id_of_page(page)


async def _audio_request_answered(session, page: MeetingPage) -> bool:
    """True when a reader's request for this page has its transcript. Vimeo:
    any good transcript. YouTube: only one made from the audio."""
    if page.video_format == "vimeo":
        return await _has_good_transcript(session, page.id)
    return await _has_transcribed_default(session, page.id)


async def record_youtube_audio_request(
    *, url_normalized: str, video_id: Optional[str] = None
) -> dict:
    """Record one reader's "Request Transcript from Audio" press, if the
    meeting is on YouTube (WO-1969). Makes no YouTube request.

    `url_normalized` is the URL the reader's page was built from. When the
    Archive has a page for it, the page decides: a non-YouTube page is not
    recorded (the caller goes on to its normal transcription check). When
    it has no page, `video_id` (the caller's own reading of a YouTube URL)
    is used, and the row is linked to a page later by
    list_open_youtube_audio_requests().

    WO-2091: a Vimeo page is recorded too, for the drip Mac's Vimeo lanes,
    and its answer adds "vimeo": True (with "youtube": False). For a Vimeo
    page, any good transcript answers the request, not only an audio one.

    Returns {"youtube": bool, "recorded": bool, "new": bool, "reason": str?}.
    A repeat request for the same video only bumps request_count.
    """
    async with async_session() as session:
        page = await _page_for_url(session, url_normalized)
        if page is not None:
            if page.video_format not in ("youtube", "vimeo"):
                return {"youtube": False, "recorded": False, "new": False}
            video_id = _audio_request_key(page) or video_id
            if await _audio_request_answered(session, page):
                return {
                    **_request_kind(page.video_format == "vimeo"),
                    "recorded": False,
                    "new": False,
                    "reason": "already_transcribed",
                }
        if not video_id or len(video_id) > _AUDIO_REQUEST_ID_MAX:
            return {"youtube": False, "recorded": False, "new": False}
        kind = _request_kind(video_id.startswith(_VIMEO_REQUEST_PREFIX))

        for _attempt in range(2):
            row = (
                (
                    await session.execute(
                        select(YoutubeAudioRequest).where(
                            YoutubeAudioRequest.video_id == video_id
                        )
                    )
                )
                .scalars()
                .first()
            )
            now = datetime.now(timezone.utc)
            if row is not None:
                row.request_count = (row.request_count or 0) + 1
                row.last_requested_at = now
                if row.meeting_page_id is None and page is not None:
                    row.meeting_page_id = page.id
                await session.commit()
                return {**kind, "recorded": True, "new": False}
            session.add(
                YoutubeAudioRequest(
                    video_id=video_id,
                    meeting_page_id=page.id if page is not None else None,
                    url_normalized=url_normalized,
                    request_count=1,
                    first_requested_at=now,
                    last_requested_at=now,
                )
            )
            try:
                await session.commit()
                return {**kind, "recorded": True, "new": True}
            except IntegrityError:
                # Two presses for the same video at the same moment: the
                # other one inserted first. Loop once and count this one
                # as a repeat.
                await session.rollback()
        return {**kind, "recorded": False, "new": False, "reason": "race"}


async def add_transcript_notice(
    *,
    url_normalized: str,
    email: str,
    skip_confirmation: bool,
    video_id: Optional[str] = None,
) -> dict:
    """WO-2093: email this reader when the YouTube or Vimeo meeting they
    asked for has its transcript.

    The page's button already recorded the press, so this does not count it
    again; it records one only when there is none. Returns the same
    "youtube"/"vimeo" kind as record_youtube_audio_request() (both false or
    absent: not such a meeting, the caller goes on to its normal path), plus
    "status": "queued", "pending_confirmation" (with "token", for the
    Archive's own confirmation email only), "already_transcribed" or
    "failed".
    """
    email = email.strip().lower()
    row_id: Optional[int] = None
    kind: dict = {}
    async with async_session() as session:
        page = await _page_for_url(session, url_normalized)
        key = video_id
        if page is not None and page.video_format in ("youtube", "vimeo"):
            key = _audio_request_key(page) or video_id
            if key and not await _audio_request_answered(session, page):
                row_id = await session.scalar(
                    select(YoutubeAudioRequest.id).where(
                        YoutubeAudioRequest.video_id == key
                    )
                )
                kind = _request_kind(page.video_format == "vimeo")
        elif page is None and key:
            row_id = await session.scalar(
                select(YoutubeAudioRequest.id).where(
                    YoutubeAudioRequest.video_id == key
                )
            )
            kind = _request_kind(key.startswith(_VIMEO_REQUEST_PREFIX))
    if row_id is None:
        recorded = await record_youtube_audio_request(
            url_normalized=url_normalized, video_id=video_id
        )
        kind = {k: recorded[k] for k in ("youtube", "vimeo") if k in recorded}
        if not any(kind.values()):
            return kind
        if recorded.get("reason") == "already_transcribed":
            return {**kind, "status": "already_transcribed"}
        if not recorded["recorded"]:
            return {**kind, "status": "failed"}
        async with async_session() as session:
            row_id = await session.scalar(
                select(YoutubeAudioRequest.id).where(
                    YoutubeAudioRequest.video_id == key
                )
            )
        if row_id is None:
            return {**kind, "status": "failed"}

    for _attempt in range(2):
        async with async_session() as session:
            now = datetime.now(timezone.utc)
            notice = (
                await session.execute(
                    select(TranscriptNotice).where(
                        TranscriptNotice.request_id == row_id,
                        TranscriptNotice.email == email,
                    )
                )
            ).scalar_one_or_none()
            if notice is None:
                notice = TranscriptNotice(request_id=row_id, email=email)
                session.add(notice)
            # A notice already sent, for a request that is open again (its
            # transcript was replaced or removed): the reader is asking anew.
            notice.notified_at = None
            notice.created_at = now
            if skip_confirmation or notice.confirmed_at is not None:
                notice.confirmed_at = notice.confirmed_at or now
                notice.confirmation_token = None
            else:
                notice.confirmation_token = secrets.token_urlsafe(32)
            token = notice.confirmation_token
            try:
                await session.commit()
            except IntegrityError:
                # The same address asked twice at the same moment.
                await session.rollback()
                continue
            if token:
                return {**kind, "status": "pending_confirmation", "token": token}
            return {**kind, "status": "queued"}
    return {**kind, "status": "failed"}


async def confirm_transcript_notice(token: str) -> Optional[dict]:
    """The click on a first-time reader's confirmation link. None when the
    link is unknown, already used or too old, as confirm_transcription_job()."""
    async with async_session() as session:
        notice = (
            await session.execute(
                select(TranscriptNotice).where(
                    TranscriptNotice.confirmation_token == token,
                    TranscriptNotice.created_at
                    >= datetime.now(timezone.utc) - PENDING_CONFIRMATION_EXPIRY,
                )
            )
        ).scalar_one_or_none()
        if notice is None:
            return None
        notice.confirmed_at = datetime.now(timezone.utc)
        notice.confirmation_token = None
        request = await session.get(YoutubeAudioRequest, notice.request_id)
        page = await _page_for_audio_request(session, request)
        out = {
            "status": "queued",
            "requester_email": notice.email,
            "meeting_page_slug": page.slug if page else None,
        }
        await session.commit()
        return out


async def _page_for_audio_request(
    session, row: YoutubeAudioRequest
) -> Optional[MeetingPage]:
    """The page a request is about: its own link, else its URL, else (for
    YouTube) the page with its video id."""
    page = None
    if row.meeting_page_id is not None:
        page = await session.get(MeetingPage, row.meeting_page_id)
    if page is None and row.url_normalized:
        page = await _page_for_url(session, row.url_normalized)
    if page is None and not row.video_id.startswith(_VIMEO_REQUEST_PREFIX):
        page = (
            (
                await session.execute(
                    select(MeetingPage).where(
                        MeetingPage.video_format == "youtube",
                        or_(
                            MeetingPage.external_id == f"youtube:{row.video_id}",
                            MeetingPage.video_url
                            == f"https://www.youtube.com/embed/{row.video_id}",
                        ),
                    )
                )
            )
            .scalars()
            .first()
        )
    return page


async def claim_ready_transcript_notices(
    meeting_page_id: Optional[int] = None,
) -> list[dict]:
    """Confirmed notices whose transcript is now on its page, each marked as
    sent before it is returned, so two callers never send the same one. A
    caller whose email did not go out gives it back with
    release_transcript_notice().

    `meeting_page_id` limits the look to that page (an ingest just touched
    it); a request with no linked page yet is looked at too.
    """
    async with async_session() as session:
        query = (
            select(TranscriptNotice, YoutubeAudioRequest)
            .join(
                YoutubeAudioRequest,
                TranscriptNotice.request_id == YoutubeAudioRequest.id,
            )
            .where(
                TranscriptNotice.confirmed_at.is_not(None),
                TranscriptNotice.notified_at.is_(None),
            )
            .order_by(TranscriptNotice.id)
        )
        if meeting_page_id is not None:
            query = query.where(
                or_(
                    YoutubeAudioRequest.meeting_page_id == meeting_page_id,
                    YoutubeAudioRequest.meeting_page_id.is_(None),
                )
            )
        pages: dict[int, Optional[MeetingPage]] = {}
        out: list[dict] = []
        for notice, request in (await session.execute(query)).all():
            if request.id not in pages:
                page = await _page_for_audio_request(session, request)
                if page is not None and not (
                    page.video_format in ("youtube", "vimeo")
                    and await _audio_request_answered(session, page)
                ):
                    page = None
                pages[request.id] = page
            page = pages[request.id]
            if page is None:
                continue
            claimed = await session.execute(
                update(TranscriptNotice)
                .where(
                    TranscriptNotice.id == notice.id,
                    TranscriptNotice.notified_at.is_(None),
                )
                .values(notified_at=datetime.now(timezone.utc))
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                continue
            version = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id,
                            TranscriptVersion.is_default.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            out.append(
                {
                    "notice_id": notice.id,
                    "email": notice.email,
                    "slug": page.slug,
                    "title": page.title,
                    "ai_transcribed": bool(version and version.source == "transcribed"),
                    "excerpt": " ".join(
                        str(s.get("text") or "")
                        for s in ((version.segments if version else None) or [])[:40]
                    )[:280],
                }
            )
        await session.commit()
        return out


async def release_transcript_notice(notice_id: int) -> None:
    """The email did not go out: leave the notice for the next look."""
    async with async_session() as session:
        await session.execute(
            update(TranscriptNotice)
            .where(TranscriptNotice.id == notice_id)
            .values(notified_at=None)
        )
        await session.commit()


async def list_open_vimeo_requests(limit: int = 50) -> list[dict]:
    """WO-2091: readers' open requests for Vimeo meetings, oldest first, for
    the drip Mac's Vimeo lanes. Open while the page exists and has no good
    transcript. `captions_tried` is True when a caption read already found
    none for good, so the lane goes straight to the audio."""
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(YoutubeAudioRequest)
                    .where(
                        YoutubeAudioRequest.video_id.startswith(_VIMEO_REQUEST_PREFIX)
                    )
                    .order_by(
                        YoutubeAudioRequest.first_requested_at.asc(),
                        YoutubeAudioRequest.id.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        out: list[dict] = []
        for row in rows:
            page = None
            if row.meeting_page_id is not None:
                page = await session.get(MeetingPage, row.meeting_page_id)
            if page is None and row.url_normalized:
                page = await _page_for_url(session, row.url_normalized)
            if page is None or page.video_format != "vimeo":
                continue
            if await _has_good_transcript(session, page.id):
                continue
            out.append(
                {
                    "slug": page.slug,
                    "title": page.title,
                    "platform": page.platform,
                    "external_id": page.external_id,
                    "source_url_normalized": page.source_url_normalized,
                    "video_url": page.video_url,
                    "video_format": "vimeo",
                    "gov_id": page.gov_id,
                    "date": page.date,
                    "request_count": row.request_count,
                    "captions_tried": await _has_vimeo_permanent_transcript_failure(
                        session, page.id
                    ),
                }
            )
            if len(out) >= limit:
                break
        return out


async def list_open_youtube_audio_requests(limit: int = 50) -> list[dict]:
    """Open reader requests, oldest first, for the drip Mac's audio lane
    (WO-1969).

    A request is open while its page exists, is YouTube-hosted, and has no
    default audio transcript of our own yet (_has_transcribed_default). A
    request with no page yet is linked here, by its URL or by the page's
    YouTube video id; one that still has no page is left out, since the
    drip can only transcribe onto a page.

    Each item has the fields transcribe_backlog_locally.process_one()
    needs, the same shape as list_youtube_pages_missing_transcripts().
    """
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(YoutubeAudioRequest)
                    .where(
                        ~YoutubeAudioRequest.video_id.startswith(_VIMEO_REQUEST_PREFIX)
                    )
                    .order_by(
                        YoutubeAudioRequest.first_requested_at.asc(),
                        YoutubeAudioRequest.id.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        out: list[dict] = []
        linked = False
        for row in rows:
            page = None
            if row.meeting_page_id is not None:
                page = await session.get(MeetingPage, row.meeting_page_id)
            if page is None and row.url_normalized:
                page = await _page_for_url(session, row.url_normalized)
            if page is None:
                page = (
                    (
                        await session.execute(
                            select(MeetingPage).where(
                                MeetingPage.video_format == "youtube",
                                or_(
                                    MeetingPage.external_id
                                    == f"youtube:{row.video_id}",
                                    MeetingPage.video_url
                                    == f"https://www.youtube.com/embed/{row.video_id}",
                                ),
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
            if page is None:
                continue
            if row.meeting_page_id != page.id:
                row.meeting_page_id = page.id
                linked = True
            if page.video_format != "youtube":
                continue
            if await _has_transcribed_default(session, page.id):
                continue
            out.append(
                {
                    "slug": page.slug,
                    "title": page.title,
                    "platform": page.platform,
                    "external_id": page.external_id,
                    "source_url_normalized": page.source_url_normalized,
                    "video_url": page.video_url,
                    "video_format": "youtube",
                    "video_id": row.video_id,
                    "request_count": row.request_count,
                    "first_requested_at": (
                        row.first_requested_at.isoformat()
                        if row.first_requested_at
                        else None
                    ),
                }
            )
            if len(out) >= limit:
                break
        if linked:
            await session.commit()
        return out


async def list_transcription_backlog_candidates(
    limit: Optional[int] = None,
    include_resting: bool = False,
    render_fetchable_only: bool = False,
) -> list[dict]:
    """Oldest-archived-first MeetingPages missing a good transcript, across
    ANY platform -- the batch counterpart to find_auto_transcription_
    candidate() (which only ever returns one candidate at a time, for the
    worker's own idle-time single-job auto-generation loop) and to
    list_youtube_pages_missing_transcripts() (YouTube-only, feeding the
    real-caption *fetch* path in scripts/fetch_youtube_transcripts.py,
    strictly better than an audio transcription when real captions
    exist). Consumed by scripts/transcribe_backlog_locally.py, which runs
    on a local Mac (no Render 2GB ceiling) and works a real batch per
    invocation rather than one page every AUTO_GENERATION_CHECK_INTERVAL_
    SECONDS.

    Applies the exact same _has_good_transcript() quality check and
    _in_auto_transcription_cooldown() escalating-backoff skip the worker's
    own auto-generation candidate search uses, so this script and the
    worker's idle-time path never duplicate feasibility-probe effort on
    (or fight over) the same recently-failed page.

    Not platform-restricted (unlike list_youtube_pages_missing_
    transcripts()): the caller extracts audio directly from whatever
    video_url a fresh resolve returns (via app/platforms/media_probe.py's
    extract_chunk_audio(), an HTTP Range/HLS-segment pull, not a full
    download), which works the same way regardless of which platform
    found that URL. The one real exception is a YouTube-backed page
    (video_format == "youtube", a youtube.com/embed/{id} URL, not a
    direct-streamable one) -- included here rather than filtered out
    server-side, since a plausible-in-the-future audio-fallback path for
    those (see BACKLOG.md's "Whisper fallback for YouTube videos with no
    captions at all") is a different, still-unbuilt mechanism (yt-dlp
    audio download, not direct URL extraction); the caller filters these
    out cheaply using the same video_format field returned here, rather
    than this function silently dropping a real candidate a future caller
    might handle differently.

    Deliberately does NOT exclude a page carrying a WO-135 (2026-09-09)
    YouTube permanent-failure transcript marker, unlike
    find_auto_transcription_candidate()'s
    ~_youtube_permanent_transcript_failure_exists() -- that exclusion
    exists specifically because the CLOUD worker runs from a server IP
    YouTube blocks, so retrying there is pointless. This function feeds a
    LOCAL script run from a residential IP (same reasoning
    scripts/fetch_youtube_transcripts.py already relies on), where a
    "captions disabled by the channel" page is still a real, honest
    audio-based-Whisper candidate once that mechanism exists (WO-136) --
    the channel not having its own captions says nothing about whether
    this app can still generate one from the audio track.

    Full Python-side scan over every page, same "fine at today's scale,
    revisit at real scale" reasoning as find_auto_transcription_candidate()
    and list_pages()'s own keyword search -- this is a manually-invoked
    local batch tool, not a hot request path.

    Each candidate carries `meeting_page_id` (WO-83, 2026-08-30) so a
    caller whose own feasibility check fails on a candidate -- e.g.
    scripts/bulk_queue_transcription_backlog.py's client-side ffprobe
    probe, which runs entirely before any TranscriptionJob row would
    otherwise exist for that page -- can record that failure via
    create_failed_auto_transcription_job() and let
    _in_auto_transcription_cooldown() actually apply its escalating
    backoff. Without this, a page whose probe fails outside this
    function has zero TranscriptionJob history, is never in cooldown,
    and is handed back out by every future call to this function
    identically forever -- confirmed live as the root cause of
    BACKLOG.md's "hourly transcription top-up driver has been creating
    zero jobs" entry (25+ hours sampled, 8/8 candidates every single run
    were the same archive-stream.granicus.com clips failing "ffprobe
    couldn't read the media", a known origin 504).

    Also carries `gov_id` (WO-1148, 2026-09-27) -- worker/main.py's
    maybe_generate_batch_auto_jobs() feeds a candidate from here through
    the same per-candidate logic maybe_generate_auto_job() uses, whose
    embedded-captions ingest branch pins `gov_id` on its
    ingest_resolution() call per CLAUDE.md's "send gov_id in every ingest
    payload" rule -- find_auto_transcription_candidate() already returned
    it for exactly this reason; this was the one candidate-search function
    that didn't.

    `include_resting` (WO-2002, 2026-12-14) also returns the pages the
    cooldown would skip, each with a `resting` dict saying why (see
    _resting_detail()). Without it nothing could name them: the drip
    dashboard's "pages no list offers" was a total minus every page it
    could name, and 546 of 666 pages missing a transcript were resting.
    Default off, so every existing caller is unchanged. A page that is not
    resting carries `resting: None` when the flag is on.
    `render_fetchable_only` (WO-2041) drops pages render_may_fetch() turns
    down (YouTube, Vimeo, Viebit) before `limit` is counted. Only the
    cloud worker's batch top-up sets it; the drip lanes and the local
    script still see those pages.
    """
    async with async_session() as session:
        pages = (
            (
                await session.execute(
                    select(MeetingPage).order_by(MeetingPage.created_at.asc())
                )
            )
            .scalars()
            .all()
        )

        candidates = []
        for page in pages:
            if render_fetchable_only and not render_may_fetch(
                page.platform, page.video_format, page.video_url
            ):
                continue
            if await _has_good_transcript(session, page.id):
                continue
            resting = None
            if include_resting:
                resting = await _resting_detail(session, page.id)
            elif await _in_auto_transcription_cooldown(session, page.id):
                continue
            candidates.append(
                {
                    **({"resting": resting} if include_resting else {}),
                    "meeting_page_id": page.id,
                    "slug": page.slug,
                    "title": page.title,
                    "platform": page.platform,
                    "external_id": page.external_id,
                    "source_url_normalized": page.source_url_normalized,
                    "video_url": page.video_url,
                    "video_format": page.video_format,
                    "jurisdiction": page.jurisdiction,
                    "gov_id": page.gov_id,
                    "date": page.date,
                    "created_at": page.created_at.isoformat(),
                }
            )
            if limit is not None and len(candidates) >= limit:
                break

    return candidates


async def get_transcription_queue_summary() -> dict:
    """Real-time snapshot of transcription workload, for operator
    reporting (archive/main.py's `GET /internal/send-worker-daily-report`).
    Every field here is either a cheap integer aggregate over
    TranscriptionJob (never touches `partial_segments`) or the same fast
    `_good_default_transcript_exists()` SQL predicate
    find_auto_transcription_candidate() already uses -- deliberately NOT
    list_transcription_backlog_candidates()'s slower per-page Python-loop
    query above (see BACKLOG.md: that function still does one DB round
    trip per MeetingPage, a real, pre-existing N+1 this doesn't need to
    inherit for a simple count).

    `segments_added_last_24h` is Postgres-only (`json_array_length`
    computed server-side, never loading the segments JSON into Python --
    same "don't move the blob" discipline as `_good_default_transcript_
    exists()`) -- None on SQLite (dev/test), same dialect-feature-detect
    pattern as `_fts_available()`. `json_array_length`, not
    `jsonb_array_length` -- confirmed live 2026-08-21 (real production
    500, `UndefinedFunctionError: function jsonb_array_length(json) does
    not exist`): `TranscriptVersion.segments` is a plain SQLAlchemy
    `JSON` column, which maps to Postgres `json`, not `jsonb` -- the two
    types have separate, non-interchangeable function families. This
    Postgres-only branch has no SQLite equivalent to exercise it in the
    test suite (dialect-gated to None there by design), so this specific
    mistake wasn't caught until a real request hit it -- worth a live
    curl re-check after any future change here, not just `pytest`.

    `stuck_jobs` (WO-936) is list_stuck_transcription_jobs()'s own,
    separate session -- bounded by MAX_CONCURRENT_TRANSCRIPTION_JOBS (15)
    in practice, since only an "in_progress" job can ever match, so this
    stays cheap alongside everything else here.
    """
    stuck_jobs = await list_stuck_transcription_jobs()
    async with async_session() as session:
        active_rows = (
            await session.execute(
                select(
                    TranscriptionJob.total_chunks, TranscriptionJob.chunks_completed
                ).where(
                    TranscriptionJob.status.in_(
                        ("queued", "in_progress", "retry_scheduled")
                    )
                )
            )
        ).all()
        active_jobs = len(active_rows)
        remaining_chunks = sum(total - done for total, done in active_rows)

        cumulative_chunks_completed = (
            await session.execute(
                select(func.coalesce(func.sum(TranscriptionJob.chunks_completed), 0))
            )
        ).scalar()
        cumulative_jobs_completed = (
            await session.execute(
                select(func.count())
                .select_from(TranscriptionJob)
                .where(TranscriptionJob.status == "completed")
            )
        ).scalar()

        day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
        jobs_completed_last_24h = (
            await session.execute(
                select(func.count())
                .select_from(TranscriptionJob)
                .where(
                    TranscriptionJob.status == "completed",
                    TranscriptionJob.updated_at >= day_ago,
                )
            )
        ).scalar()

        segments_added_last_24h = None
        if session.bind.dialect.name == "postgresql":
            segments_added_last_24h = (
                await session.execute(
                    select(
                        func.coalesce(
                            func.sum(
                                func.json_array_length(TranscriptVersion.segments)
                            ),
                            0,
                        )
                    ).where(
                        TranscriptVersion.source == "transcribed",
                        TranscriptVersion.created_at >= day_ago,
                    )
                )
            ).scalar()

        backlog_no_transcript = (
            await session.execute(
                select(func.count())
                .select_from(MeetingPage)
                .where(~_good_default_transcript_exists())
            )
        ).scalar()

        return {
            "active_jobs": active_jobs,
            "remaining_chunks_in_active_jobs": remaining_chunks,
            "cumulative_chunks_completed_all_time": cumulative_chunks_completed,
            "cumulative_jobs_completed_all_time": cumulative_jobs_completed,
            "jobs_completed_last_24h": jobs_completed_last_24h,
            "segments_added_last_24h": segments_added_last_24h,
            "backlog_no_transcript": backlog_no_transcript,
            "stuck_jobs": stuck_jobs,
        }


def _snapshot_dict(row) -> Optional[dict]:
    if row is None:
        return None
    return {
        "cumulative_chunks_completed": row.cumulative_chunks_completed,
        "cumulative_jobs_completed": row.cumulative_jobs_completed,
        "recorded_at": row.recorded_at,
    }


async def read_worker_report_snapshot() -> Optional[dict]:
    """The previous worker-report snapshot, or None the very first time
    (see WorkerReportSnapshot's own docstring). Read-only -- see
    advance_worker_report_snapshot() below for why the read and the write
    are two calls rather than one."""
    async with async_session() as session:
        return _snapshot_dict(await session.get(WorkerReportSnapshot, 1))


async def advance_worker_report_snapshot(
    *, cumulative_chunks_completed: int, cumulative_jobs_completed: int
) -> None:
    """Overwrite the snapshot with the current cumulative totals -- single
    row, id=1 by convention, updated in place rather than appended to.

    **Split out from the read on 2026-08-24 (WO-52), after a real
    occurrence.** These used to be one `get_and_advance...()` call, and
    the report route advanced the snapshot BEFORE attempting the send --
    so a send that failed still consumed the day's reference point, and
    the failure left no trace. Observed live 2026-08-23: a send failed on
    an invalid recipient (Resend 422), and the very next report -- 35
    seconds later, successful -- read "Chunks completed 0" against a true
    figure of ~488, because it diffed against a snapshot the failed send
    had already advanced.

    That is worse than losing one email: the number is silently wrong
    rather than obviously missing, and nothing in the successful report
    hints that a previous attempt burned the delta. So the route now
    reads first, sends, and only advances once the send actually
    succeeded -- a failed send leaves the snapshot untouched, and the
    next attempt reports the real (now longer) delta instead of zero.

    Still commits unconditionally and still has one real caller, so the
    original note holds: no two-caller race to guard against the way
    claim_next_chunk() has to.
    """
    async with async_session() as session:
        previous = await session.get(WorkerReportSnapshot, 1)
        if previous is not None:
            previous.cumulative_chunks_completed = cumulative_chunks_completed
            previous.cumulative_jobs_completed = cumulative_jobs_completed
            previous.recorded_at = datetime.now(timezone.utc)
        else:
            session.add(
                WorkerReportSnapshot(
                    id=1,
                    cumulative_chunks_completed=cumulative_chunks_completed,
                    cumulative_jobs_completed=cumulative_jobs_completed,
                )
            )
        await session.commit()


async def read_tier3_queue_remaining() -> Optional[int]:
    """The tier-3 discovery queue's remaining depth as of the last feed
    run, or None if no run has ever reported one (see Tier3QueueState's
    own docstring). Read-only counterpart to
    set_tier3_queue_remaining() below."""
    async with async_session() as session:
        row = await session.get(Tier3QueueState, 1)
        return row.remaining if row is not None else None


async def set_tier3_queue_remaining(remaining: int) -> None:
    """Overwrite the stored queue-remaining count -- single row, id=1 by
    convention, same update-in-place shape as
    advance_worker_report_snapshot() above. Called by `POST /internal/
    tier3-queue-remaining` right after scripts/
    feed_tier3_auto_transcription.py rewrites the queue file, so this
    number tracks the real file state without archive/main.py ever
    needing to read that file itself."""
    async with async_session() as session:
        previous = await session.get(Tier3QueueState, 1)
        if previous is not None:
            previous.remaining = remaining
            previous.recorded_at = datetime.now(timezone.utc)
        else:
            session.add(Tier3QueueState(id=1, remaining=remaining))
        await session.commit()


# ---------------------------------------------------------------------------
# Transcription failure analysis (WO-40)
# ---------------------------------------------------------------------------

# The two shapes of failure that keep getting conflated in the incident
# record, and that call for opposite mitigations:
#
#   * Rate limiting -- the host throttles us because we asked too much,
#     too fast. Spreading requests across different hosts helps.
#   * Cold storage / rehydration -- a Granicus archive clip that hasn't
#     been touched in a long time isn't warm on the CDN yet, so the
#     FIRST pull times out while later ones (against a now-warm asset)
#     succeed. A real confirmed case: a King County clip failed for
#     ~a day, then succeeded untouched with no code change (BACKLOG.md).
#     Here, clustering HELPS -- chunk 0 warms the asset for chunks 1..N.
#
# Nothing in the schema labels a failure as one or the other, but two
# stored signals discriminate between them without new instrumentation:
#
#   1. WHERE in the job the failure landed. TranscriptionJob.failure_
#      history already records a real `chunk_index` per failed attempt
#      (added 2026-08-19). A failure on chunk 0 is cold-storage-shaped:
#      nothing had been pulled from that asset yet, so no rate limit
#      could plausibly have accumulated. A failure on chunk 15 after 14
#      successes is rate-limit-shaped: the only thing that changed
#      between chunk 0 and chunk 15 is how much we'd already asked for.
#   2. WHICH host actually served the media. This is deliberately keyed
#      on `media_url`'s host, not the page's -- on Granicus every tenant
#      has its own `{tenant}.granicus.com` page subdomain, but the media
#      itself comes off a small number of SHARED CDN hosts
#      (archive-video/archive-stream/archive-media.granicus.com). The
#      rate-limiting party is the CDN, not the tenant, so grouping by
#      page host would report ~300 distinct "hosts" that are really one.
#      Both groupings are returned so that difference is visible rather
#      than assumed.
#
# Read-only, side-effect free, and a full Python-side scan over
# TranscriptionJob -- same "fine at today's scale" reasoning as
# list_transcription_backlog_candidates() above (a few hundred rows,
# operator-invoked, not a hot request path). It never selects
# partial_segments, which is the only large column here.

_FFMPEG_TIMEOUT_MARKER = "ffmpeg timed out"

# Two failures against the same host inside this window count as
# "clustered". An hour is deliberately loose: a single chunk can take
# minutes, so a genuine throttle-driven burst of failures across
# concurrent workers still lands well inside it, while genuinely
# unrelated failures against the same host days apart do not.
FAILURE_CLUSTER_WINDOW = timedelta(hours=1)


def _failure_host_of(url: Optional[str]) -> str:
    if not url:
        return "(none)"
    try:
        return (urlparse(url).hostname or "(unparseable)").lower()
    except ValueError:
        return "(unparseable)"


def _max_failures_in_window(timestamps: list[datetime]) -> int:
    """Largest number of failures for one host falling inside any single
    FAILURE_CLUSTER_WINDOW-wide sliding window. A plain two-pointer scan
    over sorted timestamps -- this is the "do failures burst, or are they
    scattered singletons?" question, and a burst is what rate limiting
    looks like."""
    if not timestamps:
        return 0
    ordered = sorted(timestamps)
    best = 1
    start = 0
    for end in range(len(ordered)):
        while ordered[end] - ordered[start] > FAILURE_CLUSTER_WINDOW:
            start += 1
        best = max(best, end - start + 1)
    return best


def _parse_failure_at(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# Two failures this close together are plausibly the same underlying
# episode. Deliberately much tighter than FAILURE_CLUSTER_WINDOW: this is
# asking "were these two failures contending with each other", not "did
# this host have a bad afternoon".
FAILURE_PAIR_WINDOW = timedelta(minutes=10)


def _failure_pair_shape(rows, cutoff: Optional[datetime]) -> dict:
    """Classifies every pair of failures falling within FAILURE_PAIR_WINDOW
    of each other by how related the two are.

    This is the direct, falsifiable test of the "workers claim consecutive
    jobs from the same host and hammer it" theory. That theory predicts
    failures should pile up across *different jobs* against the *same
    host* at nearly the same time. If instead nearly every close pair is
    within a single job, the clustering that actually hurts is happening
    inside one job's own chunk loop -- which no amount of queue reordering
    can reach, since a worker holds a job through all its chunks
    (claim_next_chunk() claims a whole job, not a chunk, despite its name).
    """
    events: list[tuple[datetime, str, str, int]] = []
    for row in rows:
        host = _failure_host_of(row.source_url_normalized)
        domain = ".".join(host.split(".")[-2:])
        for entry in row.failure_history or []:
            if not isinstance(entry, dict):
                continue
            at = _parse_failure_at(entry.get("at"))
            if at is None or (cutoff is not None and at < cutoff):
                continue
            events.append((at, host, domain, row.id))
    events.sort(key=lambda e: e[0])

    counts = {
        "same_job": 0,
        "same_host_different_job": 0,
        "same_domain_different_host": 0,
        "unrelated_hosts": 0,
    }
    for i, first in enumerate(events):
        for second in events[i + 1 :]:
            if second[0] - first[0] > FAILURE_PAIR_WINDOW:
                break
            if first[3] == second[3]:
                counts["same_job"] += 1
            elif first[1] == second[1]:
                counts["same_host_different_job"] += 1
            elif first[2] == second[2]:
                counts["same_domain_different_host"] += 1
            else:
                counts["unrelated_hosts"] += 1
    return counts


async def get_transcription_failure_analysis(days: Optional[int] = None) -> dict:
    """Groups every recorded chunk failure by media host, by page host, and
    by position-within-job, so "are we being rate limited, or is this cold
    storage?" is answered from real stored data rather than argued from
    first principles. See the module comment above this function for what
    each signal actually discriminates.

    `days` optionally restricts to failures recorded within the last N
    days (by the failure_history entry's own `at` timestamp, not the job's
    created_at -- a job created weeks ago can fail today via the
    retry_scheduled path). Omitted means all-time.
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=days) if days is not None else None
    )

    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    TranscriptionJob.id,
                    TranscriptionJob.media_url,
                    TranscriptionJob.total_chunks,
                    TranscriptionJob.status,
                    TranscriptionJob.priority,
                    TranscriptionJob.failure_history,
                    MeetingPage.source_url_normalized,
                    MeetingPage.platform,
                ).join(MeetingPage, MeetingPage.id == TranscriptionJob.meeting_page_id)
            )
        ).all()

    return summarize_failure_rows(rows, cutoff=cutoff, days=days)


def summarize_failure_rows(rows, *, cutoff: Optional[datetime], days: Optional[int]):
    """The whole diagnostic, as a pure function over already-fetched rows.

    Split out from the query deliberately: this is the part with real
    reasoning in it (the attempt-normalization especially, which is what
    keeps a reader from misreading raw counts), and keeping it
    DB-free means it can be tested directly against constructed rows
    instead of against whatever jobs happen to be in the shared test
    database -- which several other test modules also write failures into,
    making any whole-table assertion order-dependent.

    `rows` is any iterable of objects exposing the attributes selected in
    get_transcription_failure_analysis() above.
    """
    by_media_host: dict[str, dict] = {}
    by_page_host: dict[str, dict] = {}
    by_platform: dict[str, dict] = {}
    position_buckets = {
        "chunk_0_first_pull": 0,
        "chunk_1_to_2": 0,
        "chunk_3_plus": 0,
        "unknown_chunk_index": 0,
    }
    # Only meaningful for a multi-chunk job: "did this job get anywhere
    # before it failed?" A first-chunk failure on a 1-chunk job can't
    # distinguish the two hypotheses at all, so it's counted separately.
    single_chunk_failures = 0
    multi_chunk_first_failures = 0
    multi_chunk_later_failures = 0
    total_failures = 0
    jobs_with_failures = 0
    ffmpeg_timeout_failures = 0
    failure_times_by_media_host: dict[str, list[datetime]] = {}
    # RAW FAILURE COUNTS BY POSITION ARE ACTIVELY MISLEADING, and the
    # normalization below is the whole reason this function is worth
    # having. A job has exactly one chunk 0 but many later chunks, so
    # "75% of failures happened after the first chunk" is what you see
    # even when the first chunk is by far the most failure-prone
    # position -- that is precisely the wrong read (it looks like an
    # accumulating rate limit) and it is the read the raw buckets above
    # invite. Dividing by the number of times each chunk index was
    # actually ATTEMPTED is what makes positions comparable:
    #
    #   rising with chunk index  -> accumulating rate limit
    #   spike at 0, flat after   -> cold storage / rehydration
    #   flat and high throughout -> a source that is simply slow
    #                               relative to the fixed ffmpeg timeout
    #
    # Attempts are derived, not stored: a job with total_chunks == N
    # attempts every index 0..N-1 at least once (the worker walks them
    # in order and a job only finishes by reaching the end), so N is a
    # sound lower bound on attempts per index for the jobs counted here.
    # Ratios can therefore exceed 1.0 -- an index that failed several
    # times before succeeding -- which is meaningful, not a bug.
    attempts_by_index: dict[int, int] = {}
    failures_by_index: dict[int, int] = {}
    attempts_by_decile: dict[int, int] = {}
    failures_by_decile: dict[int, int] = {}

    for row in rows:
        history = row.failure_history or []
        if not history:
            continue

        media_host = _failure_host_of(row.media_url)
        page_host = _failure_host_of(row.source_url_normalized)
        platform = row.platform or "(unknown)"
        counted_this_job = False

        for entry in history:
            if not isinstance(entry, dict):
                continue
            at = _parse_failure_at(entry.get("at"))
            if cutoff is not None and (at is None or at < cutoff):
                continue

            total_failures += 1
            if not counted_this_job:
                jobs_with_failures += 1
                counted_this_job = True
                # Attempt denominators, counted once per job rather than
                # once per failure -- see the comment above the
                # attempts_by_* declarations for why this normalization
                # is the point of the whole function.
                for idx in range(row.total_chunks or 0):
                    attempts_by_index[idx] = attempts_by_index.get(idx, 0) + 1
                    dec = min(9, (10 * idx) // (row.total_chunks or 1))
                    attempts_by_decile[dec] = attempts_by_decile.get(dec, 0) + 1

            error = entry.get("error") or ""
            is_timeout = _FFMPEG_TIMEOUT_MARKER in error
            if is_timeout:
                ffmpeg_timeout_failures += 1

            chunk_index = entry.get("chunk_index")
            if isinstance(chunk_index, int):
                failures_by_index[chunk_index] = (
                    failures_by_index.get(chunk_index, 0) + 1
                )
                dec = min(9, (10 * chunk_index) // (row.total_chunks or 1))
                failures_by_decile[dec] = failures_by_decile.get(dec, 0) + 1
            if not isinstance(chunk_index, int):
                position_buckets["unknown_chunk_index"] += 1
            elif chunk_index == 0:
                position_buckets["chunk_0_first_pull"] += 1
            elif chunk_index <= 2:
                position_buckets["chunk_1_to_2"] += 1
            else:
                position_buckets["chunk_3_plus"] += 1

            if (row.total_chunks or 0) <= 1:
                single_chunk_failures += 1
            elif isinstance(chunk_index, int) and chunk_index == 0:
                multi_chunk_first_failures += 1
            elif isinstance(chunk_index, int):
                multi_chunk_later_failures += 1

            for bucket, key in (
                (by_media_host, media_host),
                (by_page_host, page_host),
                (by_platform, platform),
            ):
                stats = bucket.setdefault(
                    key,
                    {
                        "failures": 0,
                        "ffmpeg_timeouts": 0,
                        "first_chunk_failures": 0,
                        "later_chunk_failures": 0,
                        "job_ids": set(),
                    },
                )
                stats["failures"] += 1
                stats["job_ids"].add(row.id)
                if is_timeout:
                    stats["ffmpeg_timeouts"] += 1
                if isinstance(chunk_index, int):
                    if chunk_index == 0:
                        stats["first_chunk_failures"] += 1
                    else:
                        stats["later_chunk_failures"] += 1

            if at is not None:
                failure_times_by_media_host.setdefault(media_host, []).append(at)

    def _finalize(bucket: dict[str, dict], with_windows: bool) -> list[dict]:
        out = []
        for key, stats in bucket.items():
            entry = {
                "host": key,
                "failures": stats["failures"],
                "ffmpeg_timeouts": stats["ffmpeg_timeouts"],
                "first_chunk_failures": stats["first_chunk_failures"],
                "later_chunk_failures": stats["later_chunk_failures"],
                "distinct_jobs": len(stats["job_ids"]),
            }
            if with_windows:
                entry["max_failures_in_1h_window"] = _max_failures_in_window(
                    failure_times_by_media_host.get(key, [])
                )
            out.append(entry)
        return sorted(out, key=lambda e: -e["failures"])

    positioned = multi_chunk_first_failures + multi_chunk_later_failures
    return {
        "window_days": days,
        "total_failures": total_failures,
        "jobs_with_failures": jobs_with_failures,
        "ffmpeg_timeout_failures": ffmpeg_timeout_failures,
        # Raw counts. Read failure_rate_by_chunk_index below INSTEAD of
        # these when asking "where in a job do failures happen" -- these
        # are dominated by how many chunks exist at each position, not by
        # how failure-prone each position is. Kept because they're the
        # honest raw material the rates are computed from.
        "failure_position": position_buckets,
        "multi_chunk_jobs": {
            "first_chunk_failures": multi_chunk_first_failures,
            "later_chunk_failures": multi_chunk_later_failures,
            "first_chunk_share": (
                round(multi_chunk_first_failures / positioned, 3)
                if positioned
                else None
            ),
        },
        # THE diagnostic. Failures per actual attempt at each chunk index,
        # and the same thing bucketed by decile of job length so jobs of
        # different lengths are comparable. See the comment above
        # attempts_by_index for how to read the shape.
        "failure_rate_by_chunk_index": [
            {
                "chunk_index": idx,
                "attempts": attempts_by_index[idx],
                "failures": failures_by_index.get(idx, 0),
                "failures_per_attempt": round(
                    failures_by_index.get(idx, 0) / attempts_by_index[idx], 3
                ),
            }
            for idx in sorted(attempts_by_index)
        ],
        "failure_rate_by_decile": [
            {
                "decile": dec,
                "attempts": attempts_by_decile[dec],
                "failures": failures_by_decile.get(dec, 0),
                "failures_per_attempt": round(
                    failures_by_decile.get(dec, 0) / attempts_by_decile[dec], 3
                ),
            }
            for dec in sorted(attempts_by_decile)
        ],
        "single_chunk_job_failures": single_chunk_failures,
        "by_media_host": _finalize(by_media_host, with_windows=True),
        "by_page_host": _finalize(by_page_host, with_windows=False),
        "by_platform": _finalize(by_platform, with_windows=False),
        # Directly tests the "workers grab consecutive jobs from the same
        # host and hammer it" hypothesis: that predicts a large
        # same_host_different_job bucket. Measured 2026-08-21 against
        # real production data, this bucket was exactly 0 -- see
        # BACKLOG_DONE.md's WO-40 entry.
        "concurrency_pairs_within_10min": _failure_pair_shape(rows, cutoff),
    }


async def list_recent_transcription_failures(hours: int = 24) -> list[dict]:
    """Every TranscriptionJob that reached "failed" in the last `hours`,
    with the reason and the source URL that produced it -- the data behind
    the failure section of archive/utils/email.py's
    send_worker_daily_report().

    **Why a digest and not a per-job email (WO-46, 2026-08-23).** A job
    only ever emails Ryan if it got far enough to attempt a chunk:
    worker/main.py's _send_failure_email() has exactly one call site, in
    _handle_job_failure_result(), reachable only from the two
    report_chunk_result(success=False) paths. Everything that dies earlier
    -- a re-resolve finding no media, ffprobe failing, the
    is_plausible_meeting_duration() gate -- goes through
    create_failed_auto_transcription_job() instead, which never sends
    anything. That is not a small blind spot: on 2026-08-23 the IQM2
    cluster was ~20 jobs, the second largest of three that day, and
    produced ZERO emails, while a handful of multi-chunk Cablecast jobs
    emailed repeatedly. The inbox showed the smaller, noisier problem and
    hid the bigger, quieter one. This function deliberately does not care
    which path a failure took -- it reads the stored rows, so both classes
    appear, and the per-job emails stay as they are.

    `source_url` is the meeting page's own `source_url_normalized` rather
    than the job's frozen media_url: the media_url is the thing that
    failed, but the source page is the thing a human can actually open and
    check, which is the whole point of putting it in the mail. Both are
    cheap columns; neither touches `segments` or `partial_segments`.

    Ordered newest-first and capped -- a genuinely bad day (the 2026-08-23
    Cablecast cluster was 33 jobs) should produce a readable email, not a
    thousand-row table. The count of what was dropped is reported
    alongside, so a truncated digest never silently understates a bad day.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    TranscriptionJob.id,
                    TranscriptionJob.status,
                    TranscriptionJob.error_message,
                    TranscriptionJob.chunks_completed,
                    TranscriptionJob.total_chunks,
                    TranscriptionJob.updated_at,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.platform,
                    MeetingPage.source_url_normalized,
                )
                .join(MeetingPage, MeetingPage.id == TranscriptionJob.meeting_page_id)
                .where(
                    TranscriptionJob.status == "failed",
                    TranscriptionJob.updated_at >= cutoff,
                )
                .order_by(TranscriptionJob.updated_at.desc())
            )
        ).all()

    return [
        {
            "job_id": r[0],
            "error_message": r[2] or "(no reason recorded)",
            "label": label_of(r[2]),
            "chunks_completed": r[3],
            "total_chunks": r[4],
            "failed_at": r[5],
            "slug": r[6],
            "title": r[7],
            "platform": r[8],
            "source_url": r[9],
        }
        for r in rows
    ]


# WO-2091 (Ryan, 2026-12-31): an alarm only asks for a diagnosis. It never
# pauses a platform.
FAILURE_ALARM_DAYS = 7
FAILURE_ALARM_PAGES = 3
# Only these say something is wrong with our side or the whole platform. A
# dead or silent video is a fact about one meeting.
_ALARM_LABELS = frozenset(
    {TRY_LATER, TOO_SLOW, WRONG_LANE, ROBOTS_TXT, HUMAN_CHECK, UNKNOWN}
)


async def list_failure_alarms() -> list[dict]:
    """Platforms where FAILURE_ALARM_PAGES or more different pages failed
    with the same label in the last FAILURE_ALARM_DAYS days, and at least
    one of them in the last 24 hours (so an old problem goes quiet)."""
    rows = await list_recent_transcription_failures(hours=24 * FAILURE_ALARM_DAYS)
    fresh = datetime.now(timezone.utc) - timedelta(hours=24)
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        if row["label"] in _ALARM_LABELS:
            key = (row["platform"] or "unknown", row["label"])
            groups.setdefault(key, []).append(row)
    out = []
    for (platform, label), items in groups.items():
        slugs = list(dict.fromkeys(i["slug"] for i in items))
        if len(slugs) < FAILURE_ALARM_PAGES:
            continue
        if not any(_aware(i["failed_at"]) >= fresh for i in items):
            continue
        out.append(
            {
                "platform": platform,
                "label": label,
                "pages": len(slugs),
                "examples": slugs[:3],
                "error_message": items[0]["error_message"],
            }
        )
    return sorted(out, key=lambda a: -a["pages"])


async def list_recent_transcription_completions(hours: int = 24) -> list[dict]:
    """Every TranscriptionJob that reached "completed" in the last `hours`
    -- the "Finished" section of archive/utils/email.py's
    send_worker_daily_report() (WO-1979, 2026-11-02).

    This list replaces the per-job "Your transcript's ready" email for
    self-generated (PRIORITY_LOW) jobs. Those emails all went to one
    address and were most of the Resend account's 3,000-a-month quota.
    Real visitors' jobs (PRIORITY_MEDIUM) still get their own email and
    are listed here too, so the digest is the whole day.

    Same cheap columns as list_recent_transcription_failures(): nothing
    touches `segments`. Newest first; the renderer caps how many it shows.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    TranscriptionJob.id,
                    TranscriptionJob.priority,
                    TranscriptionJob.total_chunks,
                    TranscriptionJob.updated_at,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.platform,
                )
                .join(MeetingPage, MeetingPage.id == TranscriptionJob.meeting_page_id)
                .where(
                    TranscriptionJob.status == "completed",
                    TranscriptionJob.updated_at >= cutoff,
                )
                .order_by(TranscriptionJob.updated_at.desc())
            )
        ).all()

    return [
        {
            "job_id": r[0],
            "priority": r[1],
            "total_chunks": r[2],
            "completed_at": r[3],
            "slug": r[4],
            "title": r[5],
            "platform": r[6],
        }
        for r in rows
    ]


async def list_completed_multichunk_transcription_jobs() -> list[dict]:
    """Every completed TranscriptionJob with total_chunks > 1 -- i.e. every
    on-demand transcription that actually went through the real per-chunk
    extract_chunk_audio()/shift_segments() loop (worker/main.py's
    process_next_chunk()) before this loop dropped its own seam-duplicate
    detection (worker/segment_utils.py's count_seam_overlap_segments(),
    added 2026-08-16 -- see BACKLOG_DONE.md's matching entry for the full
    root-cause writeup). A single-chunk job (total_chunks == 1) never hit
    a chunk boundary at all, so it isn't a candidate for that bug.

    Read-only and audit-only, on purpose: this just sizes how much
    already-completed, already-live work is a real candidate for the bug
    having shipped before the fix -- it deliberately doesn't re-transcribe
    or touch anything itself. A human decides what (if anything) from this
    list is worth re-running.
    """
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    TranscriptionJob.id,
                    TranscriptionJob.meeting_page_id,
                    TranscriptionJob.total_chunks,
                    TranscriptionJob.chunk_size_seconds,
                    TranscriptionJob.probed_duration_seconds,
                    TranscriptionJob.updated_at,
                    MeetingPage.slug,
                    MeetingPage.title,
                )
                .join(MeetingPage, MeetingPage.id == TranscriptionJob.meeting_page_id)
                .where(
                    TranscriptionJob.status == "completed",
                    TranscriptionJob.total_chunks > 1,
                )
                .order_by(TranscriptionJob.id.asc())
            )
        ).all()

        return [
            {
                "job_id": r.id,
                "meeting_page_id": r.meeting_page_id,
                "slug": r.slug,
                "title": r.title,
                "total_chunks": r.total_chunks,
                "chunk_size_seconds": r.chunk_size_seconds,
                "probed_duration_seconds": r.probed_duration_seconds,
                "completed_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ]


def _score_hallucination_candidate_rows(rows: Sequence[Any]) -> list[dict]:
    """The CPU-bound half of list_hallucination_candidate_transcript_
    versions() below, factored out so it can run in a worker thread
    (via asyncio.to_thread) instead of the event loop -- see that
    function's own docstring for why this matters. Plain sync function,
    no I/O, safe to run off-thread.
    """
    candidates = []
    for (
        version_id,
        meeting_page_id,
        language,
        is_default,
        segments,
        transcript_warnings,
        created_at,
        slug,
        title,
        job_id,
    ) in rows:
        warnings = detect_hallucination_warnings(segments or [])
        if not warnings:
            continue
        already_flagged = any(
            _HALLUCINATION_MARKER in w for w in (transcript_warnings or [])
        )
        candidates.append(
            {
                "version_id": version_id,
                "meeting_page_id": meeting_page_id,
                "slug": slug,
                "title": title,
                "language": language,
                "is_default": is_default,
                "segment_count": len(segments or []),
                "already_flagged": already_flagged,
                "produced_by": "cloud_worker" if job_id is not None else "local_script",
                "job_id": job_id,
                "created_at": created_at.isoformat() if created_at else None,
            }
        )

    candidates.sort(key=lambda c: c["version_id"])
    return candidates


async def list_hallucination_candidate_transcript_versions(
    *, limit: int = 500, after_id: Optional[int] = None
) -> list[dict]:
    """Retroactive audit, same role as list_completed_multichunk_transcription_
    jobs() above plays for the seam-duplication bug: re-runs
    detect_hallucination_warnings() (archive/utils/transcription_quality.py --
    the same function report_chunk_result() now calls at finalize time, and
    scripts/transcribe_backlog_locally.py's transcribe_meeting() calls
    directly) against the *stored* segments of already-completed
    source=="transcribed" TranscriptVersions, to find which ones would trip
    the check today but shipped before it existed (or before this specific
    row was ever re-evaluated). See BACKLOG.md's phase-cancellation write-up
    -- this was flagged there as open/not yet built.

    source=="transcribed" (not "sourced") covers both real populations the
    brief calls out: the cloud worker's report_chunk_result() and
    scripts/transcribe_backlog_locally.py's local-Mac runs both set this
    exact value (see ingest_resolution()'s own docstring on why the script
    sets it explicitly) -- a plain "sourced" caption was never run through
    Whisper at all, so it isn't a candidate for a Whisper-hallucination
    symptom in the first place. Left-joins TranscriptionJob on
    transcript_version_id to label which real path produced each version:
    a matching job means the cloud worker produced it (job_id present); no
    match means scripts/transcribe_backlog_locally.py did, since that script
    deliberately never writes to transcription_jobs at all (see its own
    module docstring).

    `already_flagged` is True when this exact version's stored
    transcript_warnings already carries the hallucination marker (i.e. it
    was created after the check went live and correctly caught this itself)
    -- included so a caller can tell "newly discovered by this audit" apart
    from "already known", without needing to inspect every row by hand.

    Read-only and audit-only, on purpose, same as the seam-duplication
    audit: sizes the real exposure without touching anything. A human
    decides what (if anything) from this list is worth re-running.

    Rewritten 2026-08-21 after this endpoint was confirmed live-502ing --
    the previous version pulled TranscriptVersion.segments (the full
    per-cue JSON blob) for *every* source=="transcribed" row in one query
    with no limit, then ran detect_hallucination_warnings() (CPU-bound
    Python) over each synchronously in the request handler. Exact same
    shape find_auto_transcription_candidate() had before its own
    2026-08-17 rewrite (see that function's docstring), which
    pg_stat_statements caught as the #1 consumer of production DB time for
    the same reason: pulling every transcript's full segments JSON on a
    recurring basis. Unlike that function's fix, this audit's whole job is
    to run real CPU-bound detection over segments -- there's no SQL-only
    predicate that replaces detect_hallucination_warnings() itself, so the
    elimination has to be data-shaped instead:

    - Rows that ALREADY carry the hallucination marker in stored
      transcript_warnings were assumed to stay a small, slow-growing set
      (only real hallucination-loop transcripts get flagged, by this same
      check, at ingest/finalize time -- see
      _has_real_warning_free_transcript()). Confirmed wrong live
      2026-08-30: with this branch left unbounded, a plain call (even
      `limit=1`) took 150s+ and 502'd at Render's own proxy timeout --
      the already-flagged population had grown past "small" in practice.
      Selected via the same cast(...).like() text-match
      _good_default_transcript_exists() already uses, so this branch never
      touches `segments` at the SQL level in its WHERE clause; segments is
      then pulled for whichever already-flagged rows the query returns
      (still re-run through detection below, so a row that stops tripping
      the check under updated detection logic falls back out rather than
      reporting stale state). Now bounded by the same `limit`+`after_id`
      keyset pagination as the unflagged branch below, rather than trusting
      the population to stay small.
    - Rows NOT yet flagged are the big, actively-growing population (every
      clean "transcribed" version, plus any pre-2026-08-16 hallucinated one
      that was never caught) -- this is what made the previous version
      unbounded. Bounded here by `limit` + keyset pagination on
      TranscriptVersion.id (`after_id`), same shape as
      list_transcription_backlog_candidates()'s own `limit` param, so a
      single call can only ever pull `limit` rows' worth of segments no
      matter how large this population gets. A caller auditing the full
      backlog pages through by repeatedly passing the previous batch's
      max version_id as the next after_id.
    """
    warnings_text = cast(TranscriptVersion.transcript_warnings, Text)
    # NULL transcript_warnings must count as "not flagged", guarded
    # explicitly same as _good_default_transcript_exists() above --
    # `NULL LIKE ...` (and its negation) is NULL, not False, and a bare
    # `~warnings_text.like(...)` would silently drop every NULL-warnings
    # row out of BOTH branches (WHERE NULL is falsy) rather than routing
    # it into the unflagged/candidate-scan side where it belongs.
    already_flagged_clause = and_(
        TranscriptVersion.transcript_warnings.is_not(None),
        warnings_text.like(f"%{_HALLUCINATION_MARKER}%"),
    )
    not_flagged_clause = or_(
        TranscriptVersion.transcript_warnings.is_(None),
        ~warnings_text.like(f"%{_HALLUCINATION_MARKER}%"),
    )

    base_columns = (
        TranscriptVersion.id,
        TranscriptVersion.meeting_page_id,
        TranscriptVersion.language,
        TranscriptVersion.is_default,
        TranscriptVersion.segments,
        TranscriptVersion.transcript_warnings,
        TranscriptVersion.created_at,
        MeetingPage.slug,
        MeetingPage.title,
        TranscriptionJob.id,
    )

    async with async_session() as session:
        flagged_query = (
            select(*base_columns)
            .join(MeetingPage, MeetingPage.id == TranscriptVersion.meeting_page_id)
            .outerjoin(
                TranscriptionJob,
                TranscriptionJob.transcript_version_id == TranscriptVersion.id,
            )
            .where(
                TranscriptVersion.source == "transcribed",
                already_flagged_clause,
            )
        )
        unflagged_query = (
            select(*base_columns)
            .join(MeetingPage, MeetingPage.id == TranscriptVersion.meeting_page_id)
            .outerjoin(
                TranscriptionJob,
                TranscriptionJob.transcript_version_id == TranscriptVersion.id,
            )
            .where(
                TranscriptVersion.source == "transcribed",
                not_flagged_clause,
            )
        )
        if after_id is not None:
            flagged_query = flagged_query.where(TranscriptVersion.id > after_id)
            unflagged_query = unflagged_query.where(TranscriptVersion.id > after_id)

        flagged_rows = (
            await session.execute(
                flagged_query.order_by(TranscriptVersion.id.asc()).limit(limit)
            )
        ).all()
        unflagged_rows = (
            await session.execute(
                unflagged_query.order_by(TranscriptVersion.id.asc()).limit(limit)
            )
        ).all()

    # Runs the CPU-bound detect_hallucination_warnings() loop in a worker
    # thread (WO-87, 2026-08-31) -- confirmed live that running it inline
    # here, synchronously inside this async route handler, blocks the
    # whole uvicorn worker's event loop for the entire duration (128s+
    # observed with limit=500 against real large transcripts), during
    # which that worker can serve NO other request, including Render's
    # own health check -- which then restarts the service, causing a real
    # full-service outage from a single admin-authenticated call.
    # asyncio.to_thread() moves the CPU work off the event loop so the
    # rest of the service (and the resolver's own traffic, which proxies
    # through this service) stays responsive while this runs. Done
    # outside the `async with` block above so the DB session/connection
    # is released back to the pool before the (possibly slow) CPU work
    # starts, rather than held idle for its duration.
    return await asyncio.to_thread(
        _score_hallucination_candidate_rows, [*flagged_rows, *unflagged_rows]
    )


# The two jurisdiction_confidence tiers that mean "we never actually
# confirmed this jurisdiction against anything" -- see
# app/utils/jurisdiction_enrich.py's JurisdictionResult.confidence and
# MeetingPage.jurisdiction_confidence's own comment for the full ladder
# ("authoritative"/"validated"/"repaired"/"fallback"/"unverified"/
# "blank"). "fallback" is deliberately NOT here: it means a real value
# was derived, just not from an authoritative source, which is a
# different (and much larger) bucket than "unverified".
_LOW_TRUST_CONFIDENCES = ("unverified", "blank")

_LOW_TRUST_DEFAULT_LIMIT = 200
_LOW_TRUST_MAX_LIMIT = 1000

# The `reason` strings list_low_trust_pages() reports per row, and the
# only values its `reason=` filter accepts. Kept as one tuple so the
# filter can never drift from what the rows actually say.
_LOW_TRUST_REASONS = ("unknown_platform", "best_effort", "unverified_jurisdiction")

# Upper bound on how many ids one mark-reviewed call may touch. Not a
# performance limit (it's a single UPDATE) -- it's the ceiling on how
# much damage one mis-pasted request can do to production rows, and it
# sits comfortably above _LOW_TRUST_MAX_LIMIT/2 so a reviewer working a
# realistic page of the queue never hits it.
_MARK_REVIEWED_MAX_IDS = 1000


async def list_low_trust_pages(
    *,
    limit: int = _LOW_TRUST_DEFAULT_LIMIT,
    offset: int = 0,
    unreviewed: bool = False,
    reason: Optional[str] = None,
) -> dict:
    """Read-only audit list backing GET /internal/low-trust-pages
    (archive/main.py) -- every archived page whose provenance was never
    really verified, so a human can review what the fully-automatic
    pipeline has published. Same read-only-audit role and response shape
    as list_jurisdiction_bleed_backfill_candidates() above, this
    function's own template; never writes anything.

    Three independent reasons put a page in this list, OR'd together
    because they genuinely overlap rather than nest:

    * `platform == "unknown"` -- the string generic_fallback.py registers
      under, i.e. a page built by best-effort-scanning an arbitrary URL
      with no vendor adapter involved.
    * `best_effort` -- the resolver's own flag for the same fallback
      path, and NOT redundant with the above: generic_fallback delegates
      to YouTubeAssetFinder whenever the page embeds a YouTube video, and
      those results carry platform "youtube". That delegated case is the
      most common real fallback outcome, so a platform-only check misses
      most of what this list is for (see MeetingPage.best_effort).
    * `jurisdiction_confidence` in _LOW_TRUST_CONFIDENCES -- the page is
      published under a jurisdiction name nothing ever validated, which
      is the specific fabricated-jurisdiction risk BACKLOG.md's "Trust &
      safety" section threat-modeled.

    Explicitly NOT a filter on anything user-facing. This does not change
    what's indexed, what's in the sitemap, or what a /j/* hub lists --
    that was a deliberate product decision (see BACKLOG.md's entry): most
    best_effort pages are real small cities that merely happened to
    resolve via the fallback, and de-indexing them would cost real reach.
    This endpoint exists so "what's low-trust?" is answerable without
    making the pipeline synchronous or gated.

    Paginated (unlike the jurisdiction audit, which is bounded by how few
    rows can be stale): the low-trust set is a standing slice of the whole
    archive, not a one-off backfill batch, so it can be large. `total` is
    the full match count regardless of the page returned.

    **What this queue actually holds, measured (2026-08-21, WO-38).** The
    first real production call returned 474 rows, and the breakdown is
    not what the trust threat model expected: 470 are
    `unverified_jurisdiction`, 7 are `unknown_platform` (3 of those
    overlapping), and *zero* are `best_effort`. So today this is
    overwhelmingly a **data-quality** queue -- "we could not determine
    this meeting's jurisdiction" -- and a trust queue only prospectively.
    Two reasons for that, both expected rather than broken: best_effort
    cannot be backfilled onto rows archived before its column existed
    (see the d4e5f6a7b8c9 migration), so it only appears on pages
    ingested from 2026-08-21 onward; and genuinely spoofed government
    content has never actually been observed, whereas a missing
    jurisdiction is routine. A reviewer opening this expecting spoofing
    will be confused, which is why it's written down here.

    Those 474 rows are real, live, publicly-indexed pages with real video
    (472 of 474 had `has_video`), not junk -- nothing here should ever be
    read as "hide or delete these".

    Two filters, both narrowing the same base query and both optional so
    an unfiltered call returns exactly what it always did:

    * `unreviewed=True` -- only rows nobody has marked reviewed
      (`reviewed_at IS NULL`, see mark_low_trust_pages_reviewed()), or
      whose content changed after the review (`updated_at >
      reviewed_at`; each row reports `changed_since_review`). This
      is what turns a 474-row dump into a workable queue: without it,
      re-reading the endpoint means re-triaging everything from scratch
      every time.
    * `reason` -- one of _LOW_TRUST_REASONS, restricting the OR to that
      single condition. Worth having precisely *because* of the
      measured skew above: with 470 of 474 rows sharing one reason, the
      4 pages that are low-trust for a different reason are invisible in
      practice without it.

    Raises ValueError on an unrecognised `reason` rather than silently
    ignoring it -- a typo'd filter that quietly returns the unfiltered
    474 rows would read as "nothing was filtered out", which is the
    wrong conclusion.
    """
    limit = max(1, min(int(limit), _LOW_TRUST_MAX_LIMIT))
    offset = max(0, int(offset))
    if reason is not None and reason not in _LOW_TRUST_REASONS:
        raise ValueError(f"unknown reason {reason!r}")

    async with async_session() as session:
        best_effort_available = await _best_effort_available(session)
        reviewed_at_available = await _reviewed_at_available(session)

        conditions = []
        if reason in (None, "unknown_platform"):
            conditions.append(MeetingPage.platform == "unknown")
        if reason in (None, "unverified_jurisdiction"):
            conditions.append(
                MeetingPage.jurisdiction_confidence.in_(_LOW_TRUST_CONFIDENCES)
            )
        if best_effort_available and reason in (None, "best_effort"):
            conditions.append(MeetingPage.best_effort.is_(True))
        # Only reachable as ?reason=best_effort during the one-deploy
        # window where that column doesn't exist yet: an empty OR() is
        # SQL-invalid, and "match nothing" is the honest answer -- with
        # no column, no row can carry the flag.
        where = or_(*conditions) if conditions else false()
        if unreviewed and reviewed_at_available:
            # A page changed after its review (e.g. re-ingested with new
            # content) counts as unreviewed again. Marking reviewed keeps
            # updated_at as it was, so the stamp itself never trips this.
            where = and_(
                where,
                or_(
                    MeetingPage.reviewed_at.is_(None),
                    MeetingPage.updated_at > MeetingPage.reviewed_at,
                ),
            )
        # When the column doesn't exist yet, `unreviewed=True` is a
        # deliberate no-op rather than an error, and that's not a
        # fail-open: nothing can have been marked reviewed without a
        # column to record it in, so every row genuinely IS unreviewed.
        # `reviewed_at_column_available` below tells a caller which case
        # they're in.

        total = (
            await session.execute(
                select(func.count()).select_from(MeetingPage).where(where)
            )
        ).scalar_one()

        columns = [
            MeetingPage.id,
            MeetingPage.slug,
            MeetingPage.title,
            MeetingPage.platform,
            MeetingPage.jurisdiction,
            MeetingPage.jurisdiction_confidence,
            MeetingPage.source_url_normalized,
            MeetingPage.video_url,
            MeetingPage.created_at,
            MeetingPage.updated_at,
        ]
        if best_effort_available:
            columns.append(MeetingPage.best_effort)
        if reviewed_at_available:
            columns.append(MeetingPage.reviewed_at)

        rows = (
            await session.execute(
                select(*columns)
                .where(where)
                # Newest first: a review queue is most useful pointed at
                # what the pipeline published most recently.
                .order_by(MeetingPage.created_at.desc(), MeetingPage.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()

        pages = []
        for row in rows:
            values = row._mapping
            best_effort = (
                bool(values[MeetingPage.best_effort])
                if best_effort_available
                else False
            )
            reviewed_at = (
                values[MeetingPage.reviewed_at] if reviewed_at_available else None
            )
            confidence = values[MeetingPage.jurisdiction_confidence]
            platform = values[MeetingPage.platform]
            reasons = []
            if platform == "unknown":
                reasons.append("unknown_platform")
            if best_effort:
                reasons.append("best_effort")
            if confidence in _LOW_TRUST_CONFIDENCES:
                reasons.append("unverified_jurisdiction")
            created_at = values[MeetingPage.created_at]
            changed_since_review = _changed_since_review(
                reviewed_at, values[MeetingPage.updated_at]
            )
            pages.append(
                {
                    "meeting_page_id": values[MeetingPage.id],
                    "slug": values[MeetingPage.slug],
                    "title": values[MeetingPage.title],
                    "platform": platform,
                    "best_effort": best_effort,
                    "jurisdiction": values[MeetingPage.jurisdiction],
                    "jurisdiction_confidence": confidence,
                    "source_url": values[MeetingPage.source_url_normalized],
                    "has_video": bool(values[MeetingPage.video_url]),
                    "created_at": created_at.isoformat() if created_at else None,
                    "reasons": reasons,
                    "reviewed_at": (reviewed_at.isoformat() if reviewed_at else None),
                    "changed_since_review": changed_since_review,
                }
            )

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "unreviewed": unreviewed,
            "reason": reason,
            # False only in the one-deploy window where this code is live
            # but its migration hasn't run yet -- in which case the
            # best_effort half of the query is simply absent and every
            # row reports best_effort=false. Surfaced rather than hidden
            # so a caller can tell "no best_effort pages" apart from "the
            # column isn't there yet."
            "best_effort_column_available": best_effort_available,
            # Same one-deploy window, one migration later. False means
            # every row reports reviewed_at=null and `unreviewed=true`
            # filtered nothing -- which is accurate, not a silent failure
            # (no column, nothing reviewable), but a caller should know.
            "reviewed_at_column_available": reviewed_at_available,
            "pages": pages,
        }


_MISSING_JURISDICTION_SAMPLE_SIZE = 5
_MISSING_JURISDICTION_MAX_SAMPLE_SIZE = 50


async def get_missing_jurisdiction_summary(
    *, sample_size: int = _MISSING_JURISDICTION_SAMPLE_SIZE
) -> dict:
    """Read-only audit summary backing GET /internal/jurisdiction/missing
    (archive/main.py) -- the opposite question from get_jurisdiction_
    coverage() and every existing `/internal/*` jurisdiction endpoint,
    which all query `WHERE jurisdiction IS NOT NULL` by construction
    (built to answer "did you cover my city," not "what's missing").

    Real gap this closes (BACKLOG.md, found during the 2026-08-29 Vimeo
    audit): finding "which pages have no jurisdiction" meant a one-off DB
    script or manually paging `/meetings`, even though the counts
    themselves (269 of 3,406 pages at the time) were already known --
    nothing repeatable existed. Grouped by platform with a capped sample
    of slugs per platform, same shape the original manual sweep needed,
    so the next one is self-serve.

    Never writes anything -- same read-only-audit role as
    list_low_trust_pages()/list_jurisdiction_bleed_backfill_candidates()
    above, just answering IS NULL instead of an existing value's
    quality. `sample_size` (capped at
    `_MISSING_JURISDICTION_MAX_SAMPLE_SIZE`) bounds how many slugs come
    back per platform -- the point is a representative starting sample
    for research, not a full dump (that's what a filtered `/meetings`
    call or a direct DB query is for).
    """
    sample_size = max(1, min(int(sample_size), _MISSING_JURISDICTION_MAX_SAMPLE_SIZE))

    async with async_session() as session:
        total = (
            await session.execute(
                select(func.count())
                .select_from(MeetingPage)
                .where(MeetingPage.jurisdiction.is_(None))
            )
        ).scalar_one()

        platform_counts = (
            await session.execute(
                select(MeetingPage.platform, func.count())
                .where(MeetingPage.jurisdiction.is_(None))
                .group_by(MeetingPage.platform)
                .order_by(func.count().desc())
            )
        ).all()

        by_platform = []
        for platform, count in platform_counts:
            sample_slugs = (
                (
                    await session.execute(
                        select(MeetingPage.slug)
                        .where(
                            MeetingPage.jurisdiction.is_(None),
                            MeetingPage.platform == platform,
                        )
                        # Newest first -- a research sample is most useful
                        # pointed at what the pipeline published most
                        # recently, same reasoning list_low_trust_pages()
                        # uses for its own default ordering.
                        .order_by(MeetingPage.created_at.desc())
                        .limit(sample_size)
                    )
                )
                .scalars()
                .all()
            )
            by_platform.append(
                {
                    "platform": platform,
                    "count": count,
                    "sample_slugs": list(sample_slugs),
                }
            )

        return {
            "total_missing": total,
            "sample_size": sample_size,
            "by_platform": by_platform,
        }


async def mark_low_trust_pages_reviewed(
    *,
    ids: Set[int],
    dry_run: bool = True,
    unreview: bool = False,
) -> dict:
    """Write counterpart to list_low_trust_pages() above: stamps (or
    clears) MeetingPage.reviewed_at on specific pages, so the audit queue
    stops re-presenting rows a human has already worked through.

    **Explicitly id-driven, with no "mark everything" mode.** Structured
    after apply_jurisdiction_bleed_backfill()'s only_ids handling (WO-22,
    the established pattern here for a targeted bulk write) but stricter:
    there, ids narrow a set the endpoint recomputed itself, so omitting
    them means "all candidates"; here an empty/absent id set means
    nothing at all is written. Marking 474 rows reviewed in one
    unconsidered call would destroy exactly the signal this column
    exists to create, and there is no recovering "which of these had a
    human actually looked at?" afterwards. Capped at
    _MARK_REVIEWED_MAX_IDS per call for the same reason.

    **Idempotent by construction.** An id that is already stamped is
    reported as `already_reviewed` and its existing timestamp is left
    alone -- re-running the same call is a no-op, never a re-dating --
    unless the page changed after that stamp, in which case the review is
    stale and marking re-stamps it. An
    id matching no row is reported in `missing_ids` rather than failing
    the batch, so one stale id out of fifty doesn't block the other
    forty-nine.

    `unreview=True` clears the stamp back to NULL instead (and reports
    already-NULL rows as `already_reviewed`, i.e. already in the
    requested state). It exists because this writes production rows from
    a hand-pasted id list: without an undo, a mis-pasted batch could only
    be repaired with direct DATABASE_URL access, which is precisely what
    the /internal/* endpoints exist to avoid needing.

    dry_run=True is the default, matching every other write endpoint here
    (see apply_jurisdiction_bleed_backfill()): it computes and returns
    exactly what it *would* change without touching anything.

    Touches only the `reviewed_at` column, and nothing user-facing
    depends on it -- reviewing a page does not hide it, de-index it, or
    remove it from any hub. See MeetingPage.reviewed_at's comment.
    """
    ids = {int(i) for i in ids}
    if not ids:
        raise ValueError("ids is required and must contain at least one id")
    if len(ids) > _MARK_REVIEWED_MAX_IDS:
        raise ValueError(f"at most {_MARK_REVIEWED_MAX_IDS} ids per call")

    async with async_session() as session:
        if not await _reviewed_at_available(session):
            # A write, unlike the read above, cannot degrade honestly --
            # "marked reviewed" that recorded nothing would be worse than
            # an error. The caller (archive/main.py) turns this into a
            # 503; retrying after the migration runs succeeds.
            return {
                "reviewed_at_column_available": False,
                "dry_run": dry_run,
                "unreview": unreview,
                "requested": sorted(ids),
                "updated": 0,
                "changed": [],
                "already_reviewed": [],
                "missing_ids": [],
            }

        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.reviewed_at,
                    MeetingPage.updated_at,
                ).where(MeetingPage.id.in_(ids))
            )
        ).all()

        found = {row[0] for row in rows}
        changed = []
        already = []
        for page_id, slug, reviewed_at, updated_at in rows:
            entry = {
                "meeting_page_id": page_id,
                "slug": slug,
                "reviewed_at_before": (
                    reviewed_at.isoformat() if reviewed_at else None
                ),
            }
            # "Already in the requested state" -- stamped when marking,
            # clear when unmarking. Either way, nothing to write. A stamp
            # older than the page's last change is stale: marking
            # re-stamps it.
            if unreview:
                in_state = reviewed_at is None
            else:
                in_state = reviewed_at is not None and not _changed_since_review(
                    reviewed_at, updated_at
                )
            if in_state:
                already.append(entry)
            else:
                changed.append(entry)

        stamp = None if unreview else datetime.now(timezone.utc)
        for entry in changed:
            entry["reviewed_at_after"] = stamp.isoformat() if stamp else None

        if changed and not dry_run:
            await session.execute(
                update(MeetingPage)
                .where(MeetingPage.id.in_([e["meeting_page_id"] for e in changed]))
                # Reviewing is not a content change: keep updated_at as it
                # was (its onupdate would otherwise bump it past the stamp).
                .values(reviewed_at=stamp, updated_at=MeetingPage.updated_at)
            )
            await session.commit()

        return {
            "reviewed_at_column_available": True,
            "dry_run": dry_run,
            "unreview": unreview,
            "requested": sorted(ids),
            "updated": len(changed) if not dry_run else 0,
            "would_update": len(changed),
            "changed": sorted(changed, key=lambda e: e["meeting_page_id"]),
            "already_reviewed": sorted(already, key=lambda e: e["meeting_page_id"]),
            "missing_ids": sorted(ids - found),
        }


# Decision D2a: what KIND of event a page is. NULL/absent means
# `meeting`, which is the overwhelming majority and needs no write. The
# rest name the things that sit on a government's video portal without
# being a meeting of a body -- and the reason they are explicit rather
# than inferred is that two existing gates reject them for being too
# short (discovery's quality gate, the on-demand transcription check), so
# something has to say "this one is meant to be 12 minutes".
MEETING_KINDS = frozenset(
    {
        "meeting",
        "press_conference",
        "public_statement",
        "town_hall",
        "workshop",
        "hearing",
    }
)

# Where POST /internal/jurisdiction/override appends the rule half of its
# work. Deliberately NOT app/utils/jurisdiction_data/tenant_overrides.csv
# itself: the Archive runs from a read-only deploy of this repo, so a
# write there would be lost on the next deploy while looking like it had
# worked. This file is a staging area a human copies from -- the same
# shape CLAUDE_INBOX_TRIAGE.md uses for the same reason.
#
# Overridable by env var because the container's filesystem is ephemeral
# and an operator may want it somewhere they can read it back from; the
# endpoint returns the resolved path in every response either way, so
# "where did my rule go" is always answerable from the response itself.
JURISDICTION_OVERRIDE_RULES_FILE = Path(
    os.environ.get(
        "JURISDICTION_OVERRIDE_RULES_FILE", "/tmp/tenant_overrides_pending.csv"
    )
)

_TENANT_OVERRIDE_RULES_HEADER = [
    "tenant_host",
    "match",
    "gov_id",
    "strength",
    "source",
    "evidence",
]


# Regex-based per-video match derivation for the WO-210 endpoint fix
# below -- deliberately duplicated from, not imported from,
# `app/platforms/vimeo.py`/`wistia.py`'s own (more complete) parsers, per
# this repo's existing app/archive service-boundary convention (see
# `app/platforms/base.py`'s `MULTI_GOV_HOSTS` comment for why: those
# modules pull in `yt-dlp`/`bs4`, neither of which is in
# `archive/requirements.txt`, and a module-level import failure there
# would crash the whole Archive service, not just this one endpoint). A
# narrower regex than the real adapters' is fine here -- a miss just
# means no rule is drafted for that page (see the `notes` fallback in
# `override_jurisdiction()` below) rather than a wrong one.
#
# WO-303, 2026-09-12 (BACKLOG.md's "Archive's two own copies" entry): the
# YouTube case is different -- `app/platforms/youtube_ids.py` was built
# (WO-250) specifically to hold pure id-extraction with NO `yt_dlp`
# import, exactly so Archive-side code could use it safely; the "why
# duplicated" reasoning above never applied to it. This used to be its
# own copy of the same unbounded `([A-Za-z0-9_-]{11})` pattern, missing
# the end-boundary fix WO-296 landed in the shared module -- imported
# from there now instead of drifting out of sync again.
_VIMEO_VIDEO_ID_RE = re.compile(r"vimeo\.com/(?:video/)?(\d+)")
_WISTIA_MEDIA_ID_RE = re.compile(r"\.wistia\.com/medias/([A-Za-z0-9]+)")


def _multi_gov_match_for_video_url(
    host: str, video_url: Optional[str]
) -> Optional[str]:
    """The per-video/channel `tenant_overrides.csv` `match` value this
    page's own `video_url` supports, or None when none of the three
    known shapes apply.

    WO-210: a `MULTI_GOV_HOSTS` host (`youtube.com`, `vimeo.com`,
    `amsva.wistia.com`, ...) may never get a blank-match rule -- see
    `app/utils/gov_registry/registry.py`'s own comment for why (the Oak
    Bluffs incident). `match` shapes mirror the real committed rows:
    a bare YouTube video id, a bare Vimeo id, `external_id=wistia:<id>`.
    A `vimeo:<id>` draft would be refused by the loader since WO-924
    (`registry.match_shape_problem()`): the id sits in the URL path as
    `/<id>`, never with that prefix.
    """
    if not video_url or not host:
        return None
    if host in ("www.youtube.com", "youtube.com", "youtu.be", "m.youtube.com"):
        return _extract_youtube_video_id(video_url)
    if host in ("vimeo.com", "player.vimeo.com", "www.vimeo.com"):
        match = _VIMEO_VIDEO_ID_RE.search(video_url)
        return match.group(1) if match else None
    if host == "amsva.wistia.com":
        match = _WISTIA_MEDIA_ID_RE.search(video_url)
        return f"external_id=wistia:{match.group(1)}" if match else None
    # Every other MULTI_GOV_HOSTS entry (clerkshq.com, facebook.com,
    # boxcast.tv, ...) has no adapter this repo resolves yet (see
    # `MULTI_GOV_HOSTS`'s own comment) and no known video_url shape to
    # parse -- falls through to None, i.e. "no rule, note it" below.
    return None


def _tenant_override_rule(
    host: str, gov_id: str, example_slug: str, *, match: str = ""
) -> dict:
    """One `tenant_overrides.csv` row, in that file's exact column shape.

    `strength` is `authoritative`: a human looked at specific pages and
    said which government they belong to, which is precisely the claim
    that tier encodes -- and the only tier allowed to override a
    working-looking extraction (the SLC lesson: a plausible wrong
    extraction passes validation, so validation alone can never fix a
    confirmed-misleading host).

    `match` is blank for a normal single-tenant host (unchanged, WO-99)
    and a real per-video/channel/external-id value for a
    `MULTI_GOV_HOSTS` host (WO-210) -- see
    `_multi_gov_match_for_video_url()` above and
    `override_jurisdiction()`'s own docstring for why a blank one is
    never drafted for those hosts.
    """
    return {
        "tenant_host": host,
        "match": match,
        "gov_id": gov_id,
        "strength": "authoritative",
        "source": "manual_override",
        "evidence": (
            f"set by POST /internal/jurisdiction/override on "
            f"{date.today().isoformat()}; example page /m/{example_slug}"
        ),
    }


def _append_override_rules(rules: list[dict]) -> int:
    """Append rules to the pending-rules file, header first if new.

    Best-effort on purpose: a read-only or full filesystem must not fail
    an override that already wrote its rows. The count comes back in the
    response, so a 0 against a non-empty `tenant_override_rules` list is
    visible rather than silent.
    """
    try:
        JURISDICTION_OVERRIDE_RULES_FILE.parent.mkdir(parents=True, exist_ok=True)
        is_new = not JURISDICTION_OVERRIDE_RULES_FILE.exists()
        with open(
            JURISDICTION_OVERRIDE_RULES_FILE, "a", newline="", encoding="utf-8"
        ) as fh:
            writer = csv.DictWriter(fh, fieldnames=_TENANT_OVERRIDE_RULES_HEADER)
            if is_new:
                writer.writeheader()
            for rule in rules:
                writer.writerow(rule)
        return len(rules)
    except OSError:
        return 0


# The one jurisdiction_confidence tier finalize_jurisdiction() itself
# never produces -- see MeetingPage.jurisdiction_confidence's own
# comment for the full ladder.
_MANUAL_OVERRIDE_CONFIDENCE = "manual_override"
_JURISDICTION_OVERRIDE_MAX_IDS = 1000


async def override_jurisdiction(
    *,
    ids: Set[int],
    gov_id: str,
    meeting_kind: Optional[str] = None,
    dry_run: bool = True,
) -> dict:
    """Set the GOVERNMENT for specific pages -- and record the decision as
    a *rule*, not just a stamp on N rows.

    Rewritten for WO-99. It used to take a caller-supplied `jurisdiction`
    string and write it onto the named ids, which fixed those rows and
    nothing else. `BACKLOG.md`'s Santa Clara entry is what that cost:
    somebody canonicalised "County of Santa Clara, CA" / "The County of
    Santa Clara, CA" / "Santa Clara County, CA" by hand, and **within two
    days** the hub had re-fragmented, because the next ingest recomputed
    the same three spellings for pages the override had never seen. A row
    stamp cannot survive re-ingest; a rule can.

    So this now does two things:

    1. **Sets `gov_id`** (and `gov_type`, and the display `jurisdiction`,
       both derived from the registry row -- never from caller text, so a
       forged or stale request cannot write arbitrary strings the way the
       old signature allowed). `jurisdiction_confidence` becomes
       `manual_override`, the one tier `_find_or_create_page()` refuses to
       overwrite on a passive re-ingest.
    2. **Appends a `tenant_overrides.csv`-shaped line** to
       `JURISDICTION_OVERRIDE_RULES_FILE`, one per distinct tenant host in
       the batch, ready for a human to copy into the committed registry.
       That is what makes the fix apply to pages nobody has archived yet.
       **Except on a `MULTI_GOV_HOSTS` host** (`youtube.com`, `vimeo.com`,
       ...) -- WO-210: a blank-match rule there would key every
       unidentified video on the whole host to this one gov_id (the Oak
       Bluffs incident), so this drafts one rule per distinct per-video/
       channel/external-id match the batch's own `video_url`s support
       instead, and reports any page it couldn't derive one for under
       `tenant_override_notes` rather than silently dropping it -- see
       `_multi_gov_match_for_video_url()`.

    The rules file is deliberately a *separate, reviewable* file rather
    than a direct write into `app/utils/jurisdiction_data/tenant_overrides.csv`:
    the Archive runs from a read-only deploy of this repo, so a write
    there would vanish on the next deploy and, worse, would look like it
    had worked. Same reasoning as `CLAUDE_INBOX_TRIAGE.md` being its own
    staging file rather than writing into `BACKLOG.md`.

    `meeting_kind` (decision D2a) is optional and applied to the same
    rows: a press conference or a town hall is not a meeting of a body,
    and the two gates that key on "plausibly meeting-length" need to be
    told so explicitly rather than guessing from a duration.

    Same id-driven, dry-run-first, idempotent shape as
    `mark_low_trust_pages_reviewed()` -- no "override everything" mode.
    Idempotent: an id already carrying this exact `gov_id` AND
    `jurisdiction_confidence="manual_override"` (and this `meeting_kind`,
    when one was asked for) is reported under `already_overridden` and
    left untouched.
    """
    ids = {int(i) for i in ids}
    if not ids:
        raise ValueError("ids is required and must contain at least one id")
    if len(ids) > _JURISDICTION_OVERRIDE_MAX_IDS:
        raise ValueError(f"at most {_JURISDICTION_OVERRIDE_MAX_IDS} ids per call")
    gov_id = _canonical_gov_id(gov_id)
    if not gov_id:
        raise ValueError("gov_id is required and must be non-blank")
    gov = registry_government_for_id(gov_id)
    if gov is None:
        # A gov_id with no registry row is an id whose name nothing can
        # render -- the same thing `resolver._pinned()` refuses to return.
        # Rejected here rather than written, because an unrenderable id on
        # a page is a blank hub, not a fixed one.
        raise ValueError(
            f"unknown gov_id {gov_id!r} -- it must exist in "
            "app/utils/jurisdiction_data/governments.csv (or "
            "curated_governments.csv). Add the row first, then override."
        )
    meeting_kind = (meeting_kind or "").strip() or None
    if meeting_kind and meeting_kind not in MEETING_KINDS:
        raise ValueError(
            f"meeting_kind must be one of {', '.join(sorted(MEETING_KINDS))}"
        )

    display = gov_display_name(gov)

    async with async_session() as session:
        reviewed_at_available = await _reviewed_at_available(session)
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.jurisdiction,
                    MeetingPage.jurisdiction_confidence,
                    MeetingPage.gov_id,
                    MeetingPage.meeting_kind,
                    MeetingPage.source_url_normalized,
                    MeetingPage.video_url,
                ).where(MeetingPage.id.in_(ids))
            )
        ).all()

        found = {row[0] for row in rows}
        changed = []
        already = []
        # A normal single-tenant host -- host -> one example slug, same
        # as before WO-210.
        single_tenant_hosts: dict[str, str] = {}
        # A `MULTI_GOV_HOSTS` host (WO-210) -- host -> {match value ->
        # example slug}, one rule per DISTINCT per-video/channel/
        # external-id match actually found in this batch, never a
        # whole-host blank-match rule.
        multi_gov_matches: dict[str, dict[str, str]] = {}
        # A `MULTI_GOV_HOSTS` host page whose video_url didn't match any
        # of the three known shapes -- counted so the response can say a
        # human still needs to draft a rule for it by hand, rather than
        # silently dropping it.
        multi_gov_unmatched: dict[str, int] = {}
        for (
            page_id,
            slug,
            current_jurisdiction,
            current_confidence,
            current_gov_id,
            current_kind,
            source_url,
            video_url,
        ) in rows:
            host = (urlparse(source_url or "").netloc or "").lower().split(":")[0]
            if host and is_multi_gov_host(host):
                match_value = _multi_gov_match_for_video_url(host, video_url)
                if match_value:
                    multi_gov_matches.setdefault(host, {}).setdefault(match_value, slug)
                else:
                    multi_gov_unmatched[host] = multi_gov_unmatched.get(host, 0) + 1
            elif host:
                single_tenant_hosts.setdefault(host, slug)
            entry = {
                "meeting_page_id": page_id,
                "slug": slug,
                "jurisdiction_before": current_jurisdiction,
                "jurisdiction_confidence_before": current_confidence,
                "gov_id_before": current_gov_id,
                "meeting_kind_before": current_kind,
            }
            settled = (
                current_gov_id == gov_id
                and current_confidence == _MANUAL_OVERRIDE_CONFIDENCE
                and (meeting_kind is None or current_kind == meeting_kind)
            )
            if settled:
                already.append(entry)
            else:
                entry["gov_id_after"] = gov_id
                entry["jurisdiction_after"] = display
                entry["jurisdiction_confidence_after"] = _MANUAL_OVERRIDE_CONFIDENCE
                if meeting_kind:
                    entry["meeting_kind_after"] = meeting_kind
                changed.append(entry)

        # One rule per distinct tenant host in the batch -- that is the
        # key `tenant_overrides.csv` uses, and the level at which the fix
        # survives re-ingest. `match` is left blank for a normal
        # single-tenant host: a host serving more than one government
        # needs a discriminator a human has to choose (a path prefix,
        # `view_id=5`, a channel id), and guessing one from a batch of
        # page ids would produce a rule that quietly over-applies.
        #
        # A `MULTI_GOV_HOSTS` host (`youtube.com`, `vimeo.com`, ...) is
        # different in kind, not just degree (WO-210): NEVER a blank
        # match, full stop -- see `app/utils/gov_registry/registry.py`'s
        # own comment for why (the Oak Bluffs incident: a blank-match
        # `vimeo.com` rule mis-attributed at least three OTHER
        # governments' real videos to one town). So this drafts one rule
        # per DISTINCT per-video/channel/external-id match this batch's
        # own `video_url`s actually support, never a whole-host
        # catch-all -- and a page whose `video_url` didn't match any of
        # the three known shapes gets no rule at all, reported instead
        # under `tenant_override_notes` for a human to draft by hand.
        rules = [
            _tenant_override_rule(host, gov_id, example_slug)
            for host, example_slug in sorted(single_tenant_hosts.items())
        ] + [
            _tenant_override_rule(host, gov_id, example_slug, match=match_value)
            for host, matches in sorted(multi_gov_matches.items())
            for match_value, example_slug in sorted(matches.items())
        ]
        notes = [
            f"{host}: {count} page(s) have no per-video/channel/external-id "
            "match derivable from video_url -- a multi-government host "
            "(WO-210), so no rule was drafted for them; add one by hand"
            for host, count in sorted(multi_gov_unmatched.items())
        ]

        if changed and not dry_run:
            values = {
                "jurisdiction": display,
                "jurisdiction_confidence": _MANUAL_OVERRIDE_CONFIDENCE,
                "gov_id": gov_id,
                "gov_type": gov.gov_type or None,
            }
            if meeting_kind:
                values["meeting_kind"] = meeting_kind
            if reviewed_at_available:
                values["reviewed_at"] = datetime.now(timezone.utc)
            await session.execute(
                update(MeetingPage)
                .where(MeetingPage.id.in_([e["meeting_page_id"] for e in changed]))
                .values(**values)
            )
            # WO-256: an override is one of the operations that used to
            # move a reader's URL -- it writes the registry display name,
            # and the slug was derived from that on the next render. Record
            # the government's hub slug here too, so the id this human
            # just decided on owns a hub of its own rather than borrowing
            # one from whatever its name currently slugifies to.
            await hub_slugs.record_government(
                session, gov_id, live_hub_slug(gov_id, display)
            )
            await session.commit()
            # WO-1083: an override just changed jurisdiction/gov_id for
            # `changed` pages -- invalidate _hub_groups()'s cache so the
            # affected hubs reflect it on the next request rather than
            # waiting out its TTL. See hub_groups_cache.py.
            hub_groups_cache.invalidate()

    rules_written = _append_override_rules(rules) if (rules and not dry_run) else 0

    return {
        "dry_run": dry_run,
        "gov_id": gov_id,
        "gov_name": display,
        "gov_type": gov.gov_type,
        "meeting_kind": meeting_kind,
        "reviewed_at_stamped": bool(reviewed_at_available and changed and not dry_run),
        "requested": sorted(ids),
        "updated": len(changed) if not dry_run else 0,
        "would_update": len(changed),
        "changed": sorted(changed, key=lambda e: e["meeting_page_id"]),
        "already_overridden": sorted(already, key=lambda e: e["meeting_page_id"]),
        "missing_ids": sorted(ids - found),
        # The half that makes this a rule rather than a stamp. Shown in
        # dry-run too, because seeing the line you are about to create is
        # most of the point of a dry run.
        "tenant_override_rules": rules,
        "tenant_override_rules_file": str(JURISDICTION_OVERRIDE_RULES_FILE),
        "tenant_override_rules_written": rules_written,
        # WO-210: a multi-government host page with no derivable
        # per-video match -- never silently dropped, always shown here so
        # a human knows to draft its rule by hand.
        "tenant_override_notes": notes,
    }


async def list_jurisdiction_bleed_backfill_candidates() -> dict:
    """Read-only audit, same role/template as
    list_hallucination_candidate_transcript_versions() above: re-runs
    finalize_jurisdiction() (app/utils/jurisdiction_enrich.py) against
    every already-archived MeetingPage's CURRENT stored `jurisdiction`
    value, to size how many pages a future backfill of the 2026-08-17
    Canadian-data + Title-Case-bleed fixes (BACKLOG.md's
    "Jurisdiction-bleed, confirmed cross-platform" entry) would actually
    touch. This session's own fixes are code-only and were explicitly
    scoped to NOT re-process already-archived pages -- see that entry --
    so this just answers "how many, if someone chooses to" without
    changing anything itself.

    A row counts as a candidate when re-running finalize_jurisdiction()
    on its own already-stored value produces a *different* jurisdiction
    string or a *better* confidence tier than what's on the row today --
    safe to compare directly since the stored value is already whatever
    the LAST finalize_jurisdiction() run produced for it (see
    _find_or_create_page()'s own call), so re-running it now is
    idempotent for any row neither fix actually changes.
    """
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.jurisdiction,
                    MeetingPage.jurisdiction_confidence,
                    MeetingPage.source_url_normalized,
                ).where(MeetingPage.jurisdiction.is_not(None))
            )
        ).all()

        candidates = []
        for page_id, slug, title, jurisdiction, confidence, source_url in rows:
            netloc = urlparse(source_url).netloc if source_url else None
            result = finalize_jurisdiction(jurisdiction, netloc=netloc)
            if result.jurisdiction == jurisdiction and result.confidence == confidence:
                continue
            candidates.append(
                {
                    "meeting_page_id": page_id,
                    "slug": slug,
                    "title": title,
                    "current_jurisdiction": jurisdiction,
                    "current_confidence": confidence,
                    "repaired_jurisdiction": result.jurisdiction,
                    "repaired_confidence": result.confidence,
                }
            )

        return {"total_checked": len(rows), "candidates": candidates}


async def apply_jurisdiction_bleed_backfill(
    *,
    dry_run: bool = True,
    only_ids: Optional[Set[int]] = None,
    exclude_ids: Optional[Set[int]] = None,
) -> dict:
    """Write counterpart to list_jurisdiction_bleed_backfill_candidates()
    above -- actually patches MeetingPage.jurisdiction /
    jurisdiction_confidence for rows where finalize_jurisdiction() produces
    a genuinely different jurisdiction STRING today (BACKLOG.md's
    "Jurisdiction-bleed, confirmed cross-platform" backfill). Deliberately
    narrower than the read-only audit: a confidence-tier-only change (e.g.
    null -> "validated" with the same string) isn't worth a write and is
    excluded here, unlike the audit above which reports both kinds.

    Always recomputes candidates itself from each row's own stored
    `jurisdiction` + `source_url_normalized` -- never accepts a
    caller-supplied jurisdiction string to write, so a stale or forged
    request body can't push arbitrary text into the column. Only the
    `jurisdiction` and `jurisdiction_confidence` columns are touched; every
    other MeetingPage field (title, video_url, segments, ...) is left
    alone.

    dry_run=True (the default) computes and returns the exact before/after
    diff without writing anything -- mirrors this repo's existing
    read-only-first pattern for internal tooling. dry_run=False commits the
    updates and returns the same before/after shape for an audit trail.

    `only_ids` / `exclude_ids` (sets of MeetingPage ids) narrow which rows
    may be written -- added 2026-08-21 (WO-22) for a real, concrete need:
    the production audit's candidate set was NOT uniformly safe to apply
    (BACKLOG.md's "Bare/state-suffixed jurisdiction duplicates" entry --
    the 83 text-changing rows included two confidently-wrong subdomain
    repairs, "Alameda County, CA" -> "Bart, CA" and "Modesto, CA" ->
    "Agenda, CA"), and with no per-id filter the only options were "apply
    everything" or "apply nothing". Both are applied to the recomputed
    candidate list, not to the SELECT: every row is still re-checked
    against today's finalize_jurisdiction() and the filters only decide
    what may be WRITTEN, so a caller can't use them to smuggle in a row
    the recompute wouldn't have changed anyway. `exclude_ids` wins over
    `only_ids` when a row is in both (deny beats allow -- the safer
    reading of a contradictory request).
    """
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.jurisdiction,
                    MeetingPage.jurisdiction_confidence,
                    MeetingPage.source_url_normalized,
                ).where(MeetingPage.jurisdiction.is_not(None))
            )
        ).all()

        changes = []
        skipped_by_filter = 0
        for page_id, slug, title, jurisdiction, confidence, source_url in rows:
            netloc = urlparse(source_url).netloc if source_url else None
            result = finalize_jurisdiction(jurisdiction, netloc=netloc)
            if result.jurisdiction == jurisdiction:
                continue
            if (only_ids is not None and page_id not in only_ids) or (
                exclude_ids is not None and page_id in exclude_ids
            ):
                skipped_by_filter += 1
                continue
            changes.append(
                {
                    "meeting_page_id": page_id,
                    "slug": slug,
                    "title": title,
                    "before": {
                        "jurisdiction": jurisdiction,
                        "jurisdiction_confidence": confidence,
                    },
                    "after": {
                        "jurisdiction": result.jurisdiction,
                        "jurisdiction_confidence": result.confidence,
                    },
                }
            )

        if not dry_run and changes:
            for change in changes:
                page = await session.get(MeetingPage, change["meeting_page_id"])
                if page is None:
                    continue
                page.jurisdiction = change["after"]["jurisdiction"]
                page.jurisdiction_confidence = change["after"][
                    "jurisdiction_confidence"
                ]
            await session.commit()

        return {
            "dry_run": dry_run,
            "applied_count": len(changes),
            "skipped_by_filter": skipped_by_filter,
            "changes": changes,
        }


async def search_pages_by_jurisdiction_text(q: str, limit: int = 20) -> list[dict]:
    """Bounded free-text lookup for GET /internal/jurisdiction/search --
    the read companion POST /internal/jurisdiction/override needed: that
    write endpoint takes comma-separated `ids`, but nothing in this file
    could answer "what's the id for the Santa Clara row whose
    jurisdiction reads X" without direct DB access. Same ILIKE-substring
    idiom `search_jurisdictions()`/`list_pages()` already use for their
    own jurisdiction filters -- this is the admin-token-gated,
    id-returning counterpart to the public, name-only
    `search_jurisdictions()`.

    SQL-`LIMIT`-capped at `limit` (default 20, same default order of
    magnitude as `search_jurisdictions()`) so a broad query can't scan or
    return the full archive -- this is a lookup aid for a human about to
    make one explicit write, not a bulk export."""
    limit = max(1, min(limit, 100))
    pattern = f"%{q}%"
    async with async_session() as session:
        result = await session.execute(
            select(MeetingPage)
            .where(MeetingPage.jurisdiction.ilike(pattern))
            .order_by(MeetingPage.id)
            .limit(limit)
        )
        rows = result.scalars().all()
    return [
        {
            "id": row.id,
            "slug": row.slug,
            "jurisdiction": row.jurisdiction,
            "jurisdiction_confidence": row.jurisdiction_confidence,
            "source_url_normalized": row.source_url_normalized,
            "title": row.title,
        }
        for row in rows
    ]


async def list_http_scheme_backfill_candidates() -> dict:
    """Read-only audit for a real gap found 2026-08-30: `normalize_url()`
    was fixed (commit 6b47794, "collapse http/https identity") to always
    normalize to `https://`, but that fix was never backfilled onto rows
    ingested before it landed -- any row whose `source_url_normalized`
    still starts with `http://` is now permanently unreachable by
    `archive_client.lookup()`, since every caller (a manual "Refresh this
    page" click, a future re-ingest's own duplicate check, the passive
    ARCHIVE_RECHECK_AFTER cycle) normalizes its input to `https://` before
    looking up, and that string will never match the stale stored one.

    Confirmed live 2026-08-30: 261 rows across 7 platforms still carry
    `http://`, and this isn't just a dead-lookup annoyance -- 3 of them
    already have a SEPARATE `https://` page for the identical URL,
    meaning a re-crawl already silently created a duplicate instead of
    updating the original at least three times.

    Splits candidates into two buckets:
    - `safe`: no colliding `https://` row exists for this URL -- a
      straight `http://` -> `https://` rename on `source_url_normalized`
      is enough to make the row reachable again, no data loss.
    - `needs_merge`: a colliding `https://` row already exists (a real,
      confirmed duplicate) -- renaming would violate the pair's identity
      and silently orphan one of the two pages' own data (segments,
      video_url, saved-item references). Reported with both pages' own
      identifying fields so a human can decide which to keep; never
      auto-applied by `apply_http_scheme_backfill()` below.
    """
    async with async_session() as session:
        http_rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.platform,
                    MeetingPage.source_url_normalized,
                    MeetingPage.updated_at,
                ).where(MeetingPage.source_url_normalized.like("http://%"))
            )
        ).all()

        safe = []
        needs_merge = []
        for page_id, slug, title, platform, source_url, updated_at in http_rows:
            https_form = "https://" + source_url[len("http://") :]
            existing = (
                await session.execute(
                    select(
                        MeetingPage.id,
                        MeetingPage.slug,
                        MeetingPage.title,
                        MeetingPage.updated_at,
                    ).where(MeetingPage.source_url_normalized == https_form)
                )
            ).first()
            if existing:
                other_id, other_slug, other_title, other_updated_at = existing
                needs_merge.append(
                    {
                        "http_page": {
                            "meeting_page_id": page_id,
                            "slug": slug,
                            "title": title,
                            "updated_at": updated_at.isoformat()
                            if updated_at
                            else None,
                        },
                        "https_page": {
                            "meeting_page_id": other_id,
                            "slug": other_slug,
                            "title": other_title,
                            "updated_at": other_updated_at.isoformat()
                            if other_updated_at
                            else None,
                        },
                        "platform": platform,
                    }
                )
            else:
                safe.append(
                    {
                        "meeting_page_id": page_id,
                        "slug": slug,
                        "title": title,
                        "platform": platform,
                        "current_url": source_url,
                        "renamed_url": https_form,
                    }
                )

        return {
            "total_http_rows": len(http_rows),
            "safe_count": len(safe),
            "needs_merge_count": len(needs_merge),
            "safe": safe,
            "needs_merge": needs_merge,
        }


async def apply_http_scheme_backfill(
    *,
    dry_run: bool = True,
    only_ids: Optional[Set[int]] = None,
    exclude_ids: Optional[Set[int]] = None,
) -> dict:
    """Write counterpart to list_http_scheme_backfill_candidates() above
    -- renames `source_url_normalized` from `http://` to `https://` for
    the `safe` bucket only. Never touches a `needs_merge` row: recomputes
    the collision check itself at write time (not just trusting a
    previously-fetched audit), so a row that gains a colliding `https://`
    page between listing and applying is automatically excluded rather
    than silently corrupting a pair. Same dry-run-first, only_ids/
    exclude_ids-narrowing shape as apply_jurisdiction_bleed_backfill()
    above, for the same reason -- a caller can restrict which of the
    recomputed candidates may actually be written, but can't use the
    filters to force a write on a row the recompute didn't independently
    flag as safe."""
    async with async_session() as session:
        http_rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.source_url_normalized,
                ).where(MeetingPage.source_url_normalized.like("http://%"))
            )
        ).all()

        changes = []
        skipped_by_filter = 0
        skipped_as_collision = 0
        for page_id, slug, source_url in http_rows:
            https_form = "https://" + source_url[len("http://") :]
            collision = (
                await session.execute(
                    select(MeetingPage.id).where(
                        MeetingPage.source_url_normalized == https_form
                    )
                )
            ).first()
            if collision:
                skipped_as_collision += 1
                continue
            if (only_ids is not None and page_id not in only_ids) or (
                exclude_ids is not None and page_id in exclude_ids
            ):
                skipped_by_filter += 1
                continue
            changes.append(
                {
                    "meeting_page_id": page_id,
                    "slug": slug,
                    "before": source_url,
                    "after": https_form,
                }
            )

        if not dry_run and changes:
            for change in changes:
                page = await session.get(MeetingPage, change["meeting_page_id"])
                if page is None:
                    continue
                page.source_url_normalized = change["after"]
            await session.commit()

        return {
            "dry_run": dry_run,
            "applied_count": len(changes),
            "skipped_by_filter": skipped_by_filter,
            "skipped_as_collision": skipped_as_collision,
            "changes": changes,
        }


async def clear_future_meeting_dates(
    *,
    dry_run: bool = True,
    grace_days: int = 7,
    only_ids: Optional[Set[int]] = None,
) -> dict:
    """Null out MeetingPage.date on rows whose stored date lies further
    than `grace_days` in the future -- same recompute-only,
    dry-run-first shape as apply_jurisdiction_bleed_backfill() above
    (never accepts a caller-supplied replacement date; the only write it
    can ever perform is date -> NULL on a row the recompute itself
    flagged).

    Why this exists (2026-08-23, found via Google's crawl of
    /state/california): Granicus's body-text date fallback used to store
    a future date mined from arbitrary agenda text as the meeting's own
    date -- confirmed on three real customers (Mission Viejo's
    "General Municipal Election on November 3, 2026" item, Tulsa's
    "term expires December 31, 2026", Tarrant County College's
    "Services Through August 31, 2026"). The extraction is fixed (the
    body scan now rejects future matches, and the RSS item date beats a
    body guess -- see granicus.py), but a re-ingest can't repair the
    stored rows: `page.date = payload.get("date") or page.date` is
    truthy-gated on purpose, so an honest date=None re-resolve keeps the
    wrong stored date forever. A NULL date renders fine everywhere
    (date-less pages already exist) and is strictly more honest than a
    fabricated future one.

    `grace_days` keeps genuinely-scheduled near-future meetings intact:
    a real agenda page can legitimately be published days ahead
    (confirmed live: Sarasota County's OnBase agenda for an Aug 25
    meeting, resolved Aug 23), but no real recorded meeting sits months
    out. Rows inside the window are reported (as "kept_in_grace_window")
    but never touched.
    """
    today = datetime.now(timezone.utc).date()
    cutoff = (today + timedelta(days=max(0, grace_days))).isoformat()
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.date,
                    MeetingPage.platform,
                ).where(MeetingPage.date > today.isoformat())
            )
        ).all()

        changes = []
        kept_in_grace_window = []
        skipped_by_filter = 0
        for page_id, slug, date, platform in rows:
            # The column is a string; the SQL `>` above is a lexical
            # compare that a non-ISO value (e.g. a stray "Sept ..."
            # shape, see /internal/date-format-audit) can satisfy
            # spuriously. Only a clean ISO date is ever eligible.
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
                continue
            entry = {
                "meeting_page_id": page_id,
                "slug": slug,
                "platform": platform,
                "date": date,
            }
            if date <= cutoff:
                kept_in_grace_window.append(entry)
                continue
            if only_ids is not None and page_id not in only_ids:
                skipped_by_filter += 1
                continue
            changes.append(entry)

        if not dry_run and changes:
            for change in changes:
                page = await session.get(MeetingPage, change["meeting_page_id"])
                if page is not None:
                    page.date = None
            await session.commit()

        return {
            "dry_run": dry_run,
            "cutoff": cutoff,
            "cleared_count": len(changes),
            "cleared": changes,
            "kept_in_grace_window": kept_in_grace_window,
            "skipped_by_filter": skipped_by_filter,
        }


async def get_page_by_slug(slug: str) -> Optional[dict]:
    async with async_session() as session:
        # WO-256: this page's own "More {Jurisdiction} meetings" link is
        # built by hub_slug_for_page() from the same cache /j/ groups by,
        # so it has to be loaded here too or a /m/ page could link to a
        # live-computed slug while /j/ is grouping by the frozen one.
        await hub_slugs.refresh(session)
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        versions = (
            (
                await session.execute(
                    select(TranscriptVersion)
                    .where(TranscriptVersion.meeting_page_id == page.id)
                    .order_by(
                        TranscriptVersion.is_default.desc(),
                        TranscriptVersion.created_at.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )

        return {
            "id": page.id,
            "slug": page.slug,
            "platform": page.platform,
            "title": page.title,
            "date": page.date,
            "jurisdiction": page.jurisdiction,
            "jurisdiction_raw": page.jurisdiction_raw,
            "video_channel": page.video_channel,
            "video_channel_id": page.video_channel_id,
            # The gov_id-derived display text (see effective_jurisdiction())
            # -- what /m/{slug} actually shows, so a page's own jurisdiction
            # can't drift from the same government its /j/ hub already
            # live-derives text from. `jurisdiction` above stays the raw
            # stored string, unchanged, for existence checks and anything
            # that wants the literal column value.
            "jurisdiction_display": effective_jurisdiction(
                page.gov_id, page.jurisdiction
            ),
            # Both added 2026-08-15 alongside the columns themselves --
            # deliberately included from the start rather than repeating
            # the exact "platform" key omission this same function's own
            # docstring/test (test_get_page_by_slug_includes_platform)
            # documents as a real, previously-shipped bug.
            "meeting_body": page.meeting_body,
            "jurisdiction_confidence": page.jurisdiction_confidence,
            # WO-99. Included from the start for the same reason the two
            # lines above say they were: this function's own
            # test_get_page_by_slug_includes_platform exists because a
            # column was once added to the model and left out of this
            # hand-built dict, and nothing noticed until a page rendered
            # wrong. Every builder that returns a page gets all three.
            "gov_id": page.gov_id,
            "gov_type": page.gov_type,
            "meeting_kind": page.meeting_kind,
            "video_url": page.video_url,
            "video_format": page.video_format,
            "video_parts": page.video_parts or [],
            "agenda_items": page.agenda_items or [],
            "video_warnings": page.video_warnings or [],
            "agenda_link": page.agenda_link,
            "packet_link": page.packet_link,
            "source_url": page.source_url_normalized,
            "versions": [
                {
                    "id": v.id,
                    "language": v.language,
                    "source": v.source,
                    "is_default": v.is_default,
                    # The version picker adds this date when two versions
                    # share a language and source label.
                    "created_date": (
                        v.created_at.date().isoformat() if v.created_at else None
                    ),
                    "segments": v.segments,
                    "transcript_warnings": v.transcript_warnings or [],
                }
                for v in versions
            ],
        }


def _escape_like(term: str) -> str:
    """Escapes `\\`, `%`, `_` so a literal one of these typed in a search
    box is matched literally against `search_corpus`, not treated as a
    LIKE wildcard/escape character."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _corpus_contains(term: str):
    """`LIKE`, deliberately not `ILIKE`: `search_corpus` is lowercased by
    construction (compute_search_corpus() -> build_corpus() -> .lower())
    and parse_query() lowercases every term, so the two are the same
    predicate -- but Postgres's ILIKE lowercases the *whole document* per
    row via locale case-folding before matching, and these documents are
    multi-hundred-KB transcripts. Measured 2026-08-17 on a real
    postgres:16 with 1,219 x 300KB docs + the pg_trgm GIN index: ILIKE
    7.7s vs LIKE 1.75s for `%budget%` (identical gap with the index
    disabled, so it's the recheck/case-fold, not index selection). SQLite's
    LIKE is ASCII-case-insensitive anyway, so dev/CI behave the same."""
    return MeetingPage.search_corpus.like(f"%{_escape_like(term)}%", escape="\\")


def _keyword_conditions(keyword: str, fuzzy: bool) -> tuple[list, list[str]]:
    """Translates `keyword` into SQL conditions against
    `MeetingPage.search_corpus`, plus the list of unquoted words that
    still need Python-side fuzzy matching (empty in exact mode).

    In exact mode the SQL is *authoritative*, not a pre-filter: `matches()`
    (archive/utils/search.py) decides exact mode as `term in corpus` where
    `corpus` is `build_corpus(title, jurisdiction, agenda, transcript)` --
    and `search_corpus` is `compute_search_corpus()`, which is that same
    `build_corpus()` over the same four fields, lowercased, with
    `parse_query()` lowercasing the terms. `ILIKE '%term%'` on that column
    is therefore literally the same predicate; re-running it in Python
    over freshly-loaded transcript JSON (what list_pages() did before
    2026-08-17) added nothing but the memory/latency that OOM-crashed the
    Archive on common terms -- see BACKLOG_DONE.md. Phrases and exclusions
    are exact in both modes (matches()'s own rule), so they always go to
    SQL. Runs identically on Postgres (where the GIN trigram index makes
    it fast) and SQLite (dev/CI, unindexed but the same code path).

    Fuzzy words are the one thing this function can't decide: matches()'s
    bounded Levenshtein against real corpus words has no recall-safe SQL
    equivalent -- pg_trgm's word_similarity() over a multi-hundred-KB
    document is either too loose to narrow anything (at a recall-safe
    threshold) or drops genuine 2-edit typos (anything selective), and
    costs tens of ms of server CPU per row either way. So fuzzy words are
    returned for the caller to check in Python over the corpus text --
    streamed one row at a time (see list_pages()), never the transcript
    JSON. This is now only the fallback path: on Postgres with
    search_vocabulary present, list_pages() uses
    _fuzzy_keyword_conditions_via_vocabulary() instead, which makes fuzzy
    SQL-authoritative too (a small trigram-indexed word table, not
    word_similarity() over whole documents) -- see that function's
    docstring and BACKLOG_DONE.md's search entry. This function's fuzzy
    branch still runs on SQLite (dev/CI) or Postgres before that
    migration, where fuzzy stays the opt-in, UI-labeled "slower" mode.
    """
    phrases, words, excluded_phrases, excluded_words = parse_query(keyword)
    conditions = [_corpus_contains(p) for p in phrases]
    conditions += [~_corpus_contains(p) for p in excluded_phrases]
    conditions += [~_corpus_contains(w) for w in excluded_words]
    if fuzzy:
        return conditions, list(words)
    conditions += [_corpus_contains(w) for w in words]
    return conditions, []


# --- Search Step 2a: Postgres full-text search over search_corpus ---------
#
# meeting_pages.search_tsv is a GENERATED tsvector column added by Alembic
# revision c1d2e3f4a5b6, Postgres-only, and deliberately NOT mapped on the
# MeetingPage model (so SQLite / create_all() / ORM inserts never see it).
# It's referenced only through the literal below, and only after
# _fts_available() has confirmed the column exists on the connected DB --
# which is what lets the migration and this code deploy in either order
# (the 2026-08-17 UndefinedColumnError incident was exactly a model column
# arriving before its migration; see BACKLOG_DONE.md).

_SEARCH_TSV = literal_column("meeting_pages.search_tsv")
_FTS_CONFIG = "english"
_FTS_CHECK_TTL = timedelta(seconds=60)
_fts_state: dict[str, Any] = {"available": None, "checked_at": None}


async def _fts_available(session) -> bool:
    """True when the connected DB is Postgres AND meeting_pages.search_tsv
    exists. Cached for _FTS_CHECK_TTL so a search costs at most one extra
    ~1ms information_schema lookup a minute, and so running the migration
    against a live service flips FTS on within a minute with no restart.
    Always False on SQLite (dev/CI) -- the LIKE path stays the tested,
    dialect-agnostic fallback there."""
    if session.bind.dialect.name != "postgresql":
        return False
    now = datetime.now(timezone.utc)
    checked_at = _fts_state["checked_at"]
    if checked_at is not None and now - checked_at < _FTS_CHECK_TTL:
        return bool(_fts_state["available"])
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'meeting_pages' AND column_name = 'search_tsv'"
            )
        )
    ).first()
    _fts_state["available"] = row is not None
    _fts_state["checked_at"] = now
    return bool(_fts_state["available"])


def _fts_query(keyword: str):
    """The tsquery for a user's search string. websearch_to_tsquery()
    natively understands the syntax parse_query() already accepts --
    "quoted phrase" (adjacency), -word / -"phrase" (exclusion), bare words
    ANDed -- and adds `OR` (BACKLOG.md's "no OR support" gap closes for
    free), stemming (budget/budgets/budgeting) and stopword removal via
    the 'english' config. `+`/`&`/`and` (parse_query()'s no-ops) become
    punctuation/stopwords, i.e. still no-ops. Never raises on odd input
    (unbalanced quotes etc.) -- that's why it's used over to_tsquery()."""
    return func.websearch_to_tsquery(_FTS_CONFIG, keyword)


def _fts_condition(keyword: str):
    """`search_tsv @@ websearch_to_tsquery(...)` -- answered from the GIN
    index on the tsvector; never reads search_corpus, which is why it
    stays fast on a common word where the trigram LIKE path had to
    detoast and scan every candidate's whole document (16.5s mean under
    load on prod, 2026-08-17)."""
    return _SEARCH_TSV.op("@@")(_fts_query(keyword))


def _fts_rank(keyword: str):
    """ts_rank_cd(search_tsv, query): cover-density relevance, for
    sort=relevance. Reads the tsvector (not the corpus) for each matched
    row, so it's the one FTS operation that scales with match count --
    opt-in, default order stays newest-first."""
    return func.ts_rank_cd(_SEARCH_TSV, _fts_query(keyword))


# --- Search Step 2b: trigram-indexed vocabulary for fast fuzzy search -----
#
# search_vocabulary is a real table (unlike search_tsv's generated column),
# added by Alembic revision c684908ce5ff, populated by
# _upsert_vocabulary_words() (called from _refresh_search_corpus()) and
# cross-dialect on the model -- but only ever *queried* on Postgres, same
# "feature-detect, don't assume the migration has run" discipline as
# _fts_available(), gated by _vocab_available() below.

_VOCAB_CHECK_TTL = timedelta(seconds=60)
_vocab_state: dict[str, Any] = {"available": None, "checked_at": None}

# pg_trgm's own default. A recall-safe *first pass* only -- every
# candidate this turns up still gets re-verified against the exact same
# _levenshtein()/_fuzzy_threshold() matches() itself uses, so a threshold
# that's too loose costs a few wasted candidate checks, never a wrong
# answer. Needs the same real-data tuning pass Step 1's fuzzy work got
# once this has run against production for a while -- see BACKLOG.md.
_VOCAB_SIMILARITY_THRESHOLD = 0.3
_VOCAB_CANDIDATE_LIMIT = 50


async def _vocab_available(session) -> bool:
    """True when the connected DB is Postgres AND search_vocabulary
    exists. Byte-for-byte mirror of _fts_available()'s caching/dialect/
    fallback shape -- see that function's docstring; the only difference
    is checking information_schema.tables (a whole table) rather than
    .columns (search_tsv is a column on an existing table)."""
    if session.bind.dialect.name != "postgresql":
        return False
    now = datetime.now(timezone.utc)
    checked_at = _vocab_state["checked_at"]
    if checked_at is not None and now - checked_at < _VOCAB_CHECK_TTL:
        return bool(_vocab_state["available"])
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_name = 'search_vocabulary'"
            )
        )
    ).first()
    _vocab_state["available"] = row is not None
    _vocab_state["checked_at"] = now
    return bool(_vocab_state["available"])


def _vocab_candidate_stmt(term: str, limit: int):
    """Pure statement builder, no DB access -- unit-testable via
    .compile() the same way _fts_condition() is. The `%` operator (not a
    bare `similarity() > threshold` call) is what makes the planner use
    search_vocabulary's GIN trigram index; it reads
    pg_trgm.similarity_threshold, which the caller must SET LOCAL first.
    `term` is bound as a parameter (SQLAlchemy's normal Core behavior),
    never string-interpolated -- it's user search input."""
    return (
        select(SearchVocabulary.word)
        .where(SearchVocabulary.word.op("%")(term))
        .order_by(func.similarity(SearchVocabulary.word, term).desc())
        .limit(limit)
    )


async def _fuzzy_keyword_conditions_via_vocabulary(session, keyword: str) -> list:
    """SQL-authoritative fuzzy search: the vocabulary-lookup replacement
    for _keyword_conditions()'s Python-streamed fuzzy path. Phrases and
    exclusions are always exact (matches()'s own rule, unaffected by
    fuzzy) so they go through _corpus_contains() exactly as
    _keyword_conditions() already does.

    Each unquoted word:
    - _fuzzy_threshold(word) == 0 (<=4 chars, matches()'s own "short
      words require exact" rule) -- no vocabulary lookup needed, becomes
      a plain _corpus_contains(word) exact condition. Note: matches()'s
      own fuzzy branch checks *token* membership for these
      (`word in corpus_words`), while _corpus_contains() is a substring
      check -- the same deliberate substring-is-the-system's-canonical-
      "contains" redefinition Step 1 already made for every other exact
      term, extended here for consistency rather than reintroducing a
      token-boundary special case.
    - otherwise -- queries search_vocabulary via _vocab_candidate_stmt()
      (a small, index-accelerated candidate set), re-verifies every
      candidate against the *exact* _levenshtein()/_fuzzy_threshold()
      matches() uses (byte-for-byte parity -- the trigram step is purely
      a fast candidate generator, never the final decision), then becomes
      an OR of _corpus_contains() over the confirmed real words. A term
      with zero confirmed candidates becomes `false()`, not a skipped
      condition -- a fuzzy term with no real match anywhere in the
      archive must fail the whole AND, exactly like _keyword_conditions()
      already requires (via matches()'s "not any(...)" semantics).

    Returns conditions only, no fuzzy_words list -- nothing downstream in
    list_pages() needs Python-side streaming after this.
    """
    phrases, words, excluded_phrases, excluded_words = parse_query(keyword)
    conditions = [_corpus_contains(p) for p in phrases]
    conditions += [~_corpus_contains(p) for p in excluded_phrases]
    conditions += [~_corpus_contains(w) for w in excluded_words]

    fuzzy_words = [w for w in words if _fuzzy_threshold(w) > 0]
    conditions += [_corpus_contains(w) for w in words if _fuzzy_threshold(w) == 0]

    if fuzzy_words:
        # Scoped to this transaction only (SET LOCAL), never leaks to any
        # other query on this connection. Postgres doesn't support a bind
        # parameter here (SET doesn't accept $1-style placeholders) --
        # safe to interpolate since this is a fixed module constant, not
        # user input.
        await session.execute(
            text(
                f"SET LOCAL pg_trgm.similarity_threshold = {_VOCAB_SIMILARITY_THRESHOLD}"
            )
        )
        for term in fuzzy_words:
            threshold = _fuzzy_threshold(term)
            candidates = (
                (
                    await session.execute(
                        _vocab_candidate_stmt(term, _VOCAB_CANDIDATE_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            confirmed = [
                w
                for w in candidates
                if w == term or _levenshtein(term, w, threshold) <= threshold
            ]
            conditions.append(
                or_(*(_corpus_contains(w) for w in confirmed)) if confirmed else false()
            )

    return conditions


def _has_agenda_condition():
    """SQL equivalent of Python's `bool(mp.agenda_items)`. agenda_items is
    a JSON column that can hold SQL NULL (older rows), JSON `null`
    (SQLAlchemy's default for a Python None -- `none_as_null` is off), or
    `[]` (what ingest writes when the resolver sent nothing, crud.py's
    `payload.get("agenda_items") or []`) -- all three are "no agenda".
    Compared as text rather than via json_array_length(), which raises on
    Postgres for a JSON scalar like `null`. Portable across Postgres JSON
    (`::text` yields the stored JSON text verbatim) and SQLite (already
    text). The app only ever writes json.dumps output, so an empty array
    is exactly `[]`, never `[ ]`.
    """
    return and_(
        MeetingPage.agenda_items.is_not(None),
        cast(MeetingPage.agenda_items, Text).not_in(("[]", "null")),
    )


def _is_empty_page_condition():
    """SQL predicate for a "zero-value" page. Two shapes match, both
    lacking any TranscriptVersion: (1) no video, no agenda items either --
    a bare title/date shell -- or (2) a video whose embed is permanently
    dead (carries WO-135's `_YOUTUBE_EMBED_DISABLED_MARKER`) with no
    transcript to redeem it, added WO-136 (see below). Either way there's
    nothing a visitor can watch or read.

    `agenda_link` is deliberately NOT counted as content (2026-08-25, WO-62
    -- it was, until Google flagged /m/fairview-tn-2025-10-02-regular-meeting
    as a Soft 404 and Ryan pasted what it renders). It is a raw URL, not
    text, and meeting_page.html turns it into exactly one sentence: "We
    think we found an agenda here: <url>". A page holding only that serves
    HTTP 200 whose entire body is a title, a byline, two apologies and one
    outbound link -- and it was indexed, in sitemap.xml, in /meetings and in
    the feed, because agenda_link was truthy.

    The measurement behind the call, from the templates themselves: the
    apology floor for such a page is 83 characters ("No video link found on
    this Legistar page." 42 + "No transcript available for this meeting."
    41), and an agenda_link contributes zero characters of page content, so
    it can never clear that floor. Real agenda_items clear it easily. See
    GET /internal/thin-page-audit for the live population and the real
    character distribution behind any future tightening.

    Deliberately a *query-time* predicate, not a stored flag or a delete
    (Ryan's call, 2026-08-17 -- see CLAUDE_BACKLOG.md's "Archive
    hygiene" section for the live numbers behind it): 17 of ~1,200 prod
    pages matched at the time, several of them recent or not-yet-held
    meetings whose source will publish video/captions days-to-weeks later
    (the exact case ARCHIVE_RECHECK_AFTER exists for). Evaluating "empty"
    live means such a page reappears in browse/sitemap/feed the moment a
    recheck fills anything in, with no un-hide step, and a future-dated
    meeting is never permanently judged. It also needs no schema change
    (a new column would be an Alembic-migration case, see CLAUDE.md), and
    hard-deleting would orphan SavedItem rows and break already-shared
    /m/ links. The page itself keeps serving at /m/{slug} regardless --
    meeting_page.html just noindexes it while it's empty.

    "Any TranscriptVersion", not "a default one": a version that exists
    but was demoted still means the page holds real text.

    A second shape counts as empty too (WO-136, 2026-09-09): a page whose
    video carries _YOUTUBE_EMBED_DISABLED_MARKER (WO-135's marker for
    "this channel disabled embedding elsewhere") and has no transcript.
    Unlike the no-video/no-agenda/no-transcript shape above, this one
    ignores agenda_items on purpose -- an agenda doesn't fix the broken
    promise (a dead player, no deep-linkable transcript), so a page with
    one is still folded in here. It's a query-time OR with the original
    shape rather than a replacement, for the same reason the whole
    predicate is query-time (see above): the moment a local Whisper run
    (or the daily caption fetch) pushes a transcript, `~has_any_version`
    flips and the page reappears in /meetings, the sitemap and the feed
    with no un-hide step.
    """
    # Aliased + explicitly correlated to MeetingPage only: list_pages()
    # already outer-joins TranscriptVersion (the default version) in the
    # outer query, and without the alias SQLAlchemy auto-correlates that
    # table away too, leaving the subquery with no FROM at all.
    any_version = aliased(TranscriptVersion)
    has_any_version = (
        select(any_version.id)
        .where(any_version.meeting_page_id == MeetingPage.id)
        .correlate(MeetingPage)
        .exists()
    )
    # video_warnings is a JSON list, cast to text the same way
    # _has_agenda_condition() casts agenda_items -- portable across
    # Postgres and SQLite, and a plain substring check is safe here since
    # the marker string contains no `%`/`_` LIKE metacharacters.
    video_embedding_disabled = cast(MeetingPage.video_warnings, Text).like(
        f"%{_YOUTUBE_EMBED_DISABLED_MARKER}%"
    )
    return or_(
        and_(
            or_(MeetingPage.video_url.is_(None), MeetingPage.video_url == ""),
            ~_has_agenda_condition(),
            ~has_any_version,
        ),
        and_(video_embedding_disabled, ~has_any_version),
    )


# How many neighbouring transcript segments to fold into a search
# result's quote, either side of the one that actually matched.
#
# A caption cue is short -- routinely 5-10 words -- so quoting the matched
# segment alone would make search snippets *shorter* than the ones
# find_snippet() has always produced over the joined transcript blob.
# That would be a real regression traded for the deep link, which isn't
# the deal. One cue either side restores sentence-length context while
# still keeping the match near the middle of what's shown.
SEARCH_CONTEXT_SEGMENTS = 1

# ...but only across a gap this small, in seconds.
#
# Caught in the browser, 2026-08-24, and the reason this constant exists
# at all: neighbouring *cues* are not necessarily neighbouring *moments*.
# A sparse transcript had "...then we will begin" at 0:05 sitting directly
# beside "the applicant is proposing a data center" at 10:40, and joining
# them produced a quote that read as one continuous sentence spanning ten
# minutes of a meeting nobody said it in. Widening context is a
# readability nicety; inventing a sentence out of two unrelated utterances
# is a credibility problem, so the nicety yields. Real caption tracks are
# dense enough that this only bites on gaps -- silence, a recess, an
# agenda-derived sparse track -- which is exactly where it should.
SEARCH_CONTEXT_MAX_GAP_SECONDS = 10.0


def _adjacent(earlier: dict, later: dict) -> bool:
    """Whether two consecutive segments are close enough in time to read
    as continuous speech. Missing/unparseable timings count as adjacent --
    the timings are advisory here, and dropping real context because a cue
    lacks an `end` would be the worse error."""
    try:
        end = earlier.get("end")
        start = later.get("start")
        if end is None or start is None:
            return True
        return (float(start) - float(end)) <= SEARCH_CONTEXT_MAX_GAP_SECONDS
    except (TypeError, ValueError):
        return True


def _context_window(segments: Sequence[dict], index: int) -> list:
    """The matched segment plus up to SEARCH_CONTEXT_SEGMENTS temporally
    adjacent neighbours either side -- see that constant for why adjacency
    is checked rather than assumed. Stops at the first real gap, so the
    quote never spans one."""
    lo = index
    for _ in range(SEARCH_CONTEXT_SEGMENTS):
        if lo == 0 or not _adjacent(segments[lo - 1], segments[lo]):
            break
        lo -= 1
    hi = index
    for _ in range(SEARCH_CONTEXT_SEGMENTS):
        if hi + 1 >= len(segments) or not _adjacent(segments[hi], segments[hi + 1]):
            break
        hi += 1
    return list(segments[lo : hi + 1])


async def list_pages(
    *,
    page: int = 1,
    page_size: int = 20,
    jurisdiction: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    has_agenda: Optional[bool] = None,
    has_transcript: Optional[bool] = None,
    keyword: Optional[str] = None,
    fuzzy: bool = False,
    created_after: Optional[datetime] = None,
    sort: str = "newest",
) -> dict:
    """Paginated meeting list behind /meetings (and the saved-search alert
    sweep, via find_new_matches_for_saved_search()).

    Every filter is applied in SQL -- jurisdiction (via
    jurisdiction_search_terms()'s state-name expansion), date range,
    created_after, has_transcript, has_agenda (_has_agenda_condition()),
    and keyword search. Pagination is LIMIT/OFFSET plus one COUNT(*), so a
    plain browse or a keyword search costs O(page_size) memory no matter
    how many meetings match -- the 2026-08-17 rewrite, after the previous
    shape (SQL pre-filter, then load every candidate's full transcript
    JSON for a Python re-check, then paginate in Python) OOM-crashed the
    Archive on common terms and took 25-35s when it survived. See
    BACKLOG_DONE.md.

    Keyword search has two SQL forms, chosen per request by
    _fts_available() (Search Step 2a, 2026-08-17):
    - **Full-text (Postgres with the search_tsv column present)**:
      `search_tsv @@ websearch_to_tsquery('english', keyword)` -- answered
      from the GIN index on the generated tsvector without reading the
      corpus, so cost no longer scales with how common the word is
      (the trigram LIKE path had to detoast + scan every candidate's whole
      document: 16.5s mean under real load on prod for "budget"). Adds
      stemming, stopword removal and `OR`; phrases/exclusions keep their
      meaning. Semantics therefore differ slightly from matches(): a
      substring inside a longer word ("cat" in "concatenate") no longer
      matches, an all-stopword query ("the") matches nothing.
    - **LIKE (SQLite, or Postgres before the migration has run)**:
      _keyword_conditions() against `search_corpus` -- byte-for-byte
      matches()'s exact mode. This is what dev/CI exercise.
    `sort="relevance"` (only meaningful with a keyword, FTS only) orders
    by ts_rank_cd(); the default "newest" keeps created_at DESC so the
    UX doesn't change under anyone.

    Fuzzy mode has its own two-tier fallback (Search Step 2b, once
    Alembic revision c684908ce5ff is applied):
    - **Vocabulary-backed (Postgres with search_vocabulary present)**:
      SQL-authoritative, same as exact/FTS -- see
      _fuzzy_keyword_conditions_via_vocabulary(). Each fuzzy word is
      trigram-matched against the small, GIN-indexed vocabulary table,
      re-verified with the exact same Levenshtein check matches() uses,
      and the confirmed real words are checked against search_corpus via
      the already-fast Step 1 LIKE path. O(page_size) memory, like
      everything else.
    - **Python-streamed (SQLite dev/CI, or Postgres before that
      migration)**: unquoted words are matched in Python by matches()'s
      bounded Levenshtein against each candidate's `search_corpus` text
      (not transcript JSON), streamed one row at a time so memory stays
      bounded, and paginated in Python. Measured ~5ms/doc CPU, so a few
      seconds across the whole archive -- slow but no longer a crash; the
      UI already labels fuzzy "slower". Why SQL alone can't do this
      without a vocabulary table: see _keyword_conditions().
    Phrases and exclusions are always exact and always narrow in SQL
    first, in both tiers.

    Snippets are built only for the page of rows actually returned, from
    the *default* transcript version's segments (loaded for those <=
    page_size rows only) plus agenda text -- deliberately not from
    `search_corpus`, which spans every version: a query that only matches
    an old, demoted version's text should still find the page, but never
    show an excerpt the page itself doesn't display (real bug fixed
    2026-08-08). See _result_snippet(), which also derives each result's
    deep link from those same already-loaded segments -- the timestamp is
    a free by-product of text this query pays for regardless, not a
    second read.

    The keyword search covers *every* TranscriptVersion of a page (the
    corpus is computed over all of them, see compute_search_corpus()), so
    a demoted version's text still counts toward a match while the
    listing's language/has_transcript badge reflects the default version
    only. `date` is an ISO "YYYY-MM-DD" string, so lexicographic
    comparison is chronological. `created_after` filters
    MeetingPage.created_at (when archived), a different axis from
    date_from/date_to (when the meeting happened) -- used by the alert
    sweep's "new since last check".

    Empty pages (_is_empty_page_condition(): no video, no agenda, no
    transcript) are excluded by default -- a plain browse or keyword
    search shouldn't surface a title-only shell. The exclusion is
    deliberately *off* whenever has_transcript or has_agenda is set
    explicitly: `has_transcript=false` is how gaps get found and worked
    on, so it must keep showing everything without a transcript, empties
    included (Ryan, 2026-08-17). `has_transcript=true`/`has_agenda=true`
    already imply non-empty, so nothing is lost there either.
    """
    page = max(1, page)
    page_size = max(1, min(page_size, 100))

    conditions = []
    if has_transcript is None and has_agenda is None:
        conditions.append(~_is_empty_page_condition())
    if jurisdiction:
        terms = jurisdiction_search_terms(jurisdiction)
        conditions.append(
            or_(*(MeetingPage.jurisdiction.ilike(f"%{t}%") for t in terms))
        )
    if date_from:
        conditions.append(MeetingPage.date >= date_from)
    if date_to:
        conditions.append(MeetingPage.date <= date_to)
    if created_after:
        conditions.append(MeetingPage.created_at > created_after)
    if has_transcript is True:
        conditions.append(TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH)
    elif has_transcript is False:
        conditions.append(
            or_(
                TranscriptVersion.id.is_(None),
                TranscriptVersion.content_hash == _EMPTY_CONTENT_HASH,
            )
        )
    if has_agenda is True:
        conditions.append(_has_agenda_condition())
    elif has_agenda is False:
        conditions.append(~_has_agenda_condition())
    # Explicit columns, not the MeetingPage entity: keeps every row light
    # (no identity map, no chance of a deferred column sneaking back in)
    # and lets the fuzzy path stream + discard each corpus as it goes.
    # id DESC as a tiebreaker makes pagination stable when many pages
    # share a created_at (bulk ingests do).
    default_version = and_(
        TranscriptVersion.meeting_page_id == MeetingPage.id,
        TranscriptVersion.is_default.is_(True),
    )
    columns = [
        MeetingPage.id,
        MeetingPage.slug,
        MeetingPage.title,
        MeetingPage.date,
        MeetingPage.jurisdiction,
        MeetingPage.meeting_body,
        MeetingPage.platform,
        MeetingPage.agenda_items,
        MeetingPage.gov_id,
        MeetingPage.gov_type,
        MeetingPage.meeting_kind,
        TranscriptVersion.language,
        TranscriptVersion.id,
        TranscriptVersion.content_hash,
        TranscriptVersion.transcript_warnings,
    ]

    async with async_session() as session:
        # Keyword form is decided here, per request, because detecting the
        # FTS column / vocabulary table needs a session. Fuzzy mode never
        # uses FTS. When search_vocabulary is available (Step 2b), fuzzy
        # is SQL-authoritative too -- see
        # _fuzzy_keyword_conditions_via_vocabulary() -- and fuzzy_words
        # stays empty, same as the FTS branch. Only pre-migration Postgres
        # or SQLite (dev/CI) still falls through to the Python-streamed
        # path below.
        fuzzy_words: list[str] = []
        order_by = [MeetingPage.created_at.desc(), MeetingPage.id.desc()]
        if keyword:
            if not fuzzy and await _fts_available(session):
                conditions.append(_fts_condition(keyword))
                if sort == "relevance":
                    order_by.insert(0, _fts_rank(keyword).desc())
            elif fuzzy and await _vocab_available(session):
                conditions.extend(
                    await _fuzzy_keyword_conditions_via_vocabulary(session, keyword)
                )
            else:
                keyword_conditions, fuzzy_words = _keyword_conditions(keyword, fuzzy)
                conditions.extend(keyword_conditions)
        if fuzzy_words:
            columns.append(MeetingPage.search_corpus)
        stmt = (
            select(*columns)
            .outerjoin(TranscriptVersion, default_version)
            .order_by(*order_by)
        )
        if conditions:
            stmt = stmt.where(and_(*conditions))

        if fuzzy_words:
            # Python-authoritative for the fuzzy words; stream so at most
            # one corpus text is in memory at a time. `keyword` is passed
            # whole to matches() -- it re-parses phrases/exclusions and
            # re-checks them too, which is redundant with the SQL above
            # but harmless (they already hold for every row we see).
            matched: list[tuple] = []
            result = await session.stream(stmt.execution_options(yield_per=200))
            async for row in result:
                corpus = row[-1] or ""
                if matches(keyword, corpus, tokenize(corpus), True):
                    matched.append(tuple(row[:-1]))
            total = len(matched)
            start = (page - 1) * page_size
            page_rows = matched[start : start + page_size]
        else:
            # One scan, not two: the total rides along as a window
            # aggregate on the same LIMIT/OFFSET query. A keyword LIKE
            # over huge TOASTed corpora costs ~seconds per pass on
            # Postgres (see _corpus_contains()), so a separate COUNT(*)
            # doubled the whole request. Only a page past the end (no
            # rows, so no window value) still needs the standalone count.
            paged = (
                await session.execute(
                    stmt.add_columns(func.count().over().label("total"))
                    .limit(page_size)
                    .offset((page - 1) * page_size)
                )
            ).all()
            if paged:
                total = paged[0][-1]
                page_rows = [tuple(r[:-1]) for r in paged]
            else:
                page_rows = []
                count_stmt = (
                    select(func.count())
                    .select_from(MeetingPage)
                    .outerjoin(TranscriptVersion, default_version)
                )
                if conditions:
                    count_stmt = count_stmt.where(and_(*conditions))
                total = (await session.execute(count_stmt)).scalar_one()

        # Snippet inputs for the returned rows only: the default version's
        # segments (see the docstring for why not search_corpus). These
        # also carry the deep link -- a segment knows its own `start`,
        # which is the whole reason a result can offer "play from 1:04:22"
        # rather than dropping the reader at the top of a 3-hour video.
        default_segments_by_page: dict[int, list] = {}
        # Which of these pages already have a stored frame. Only consulted
        # for keyword searches (the bare browse listing shows no cards),
        # and deliberately does NOT warm a miss the way /m/{slug} does --
        # a crawler paging through results would otherwise fire a whole
        # page's worth of ffmpeg jobs per request. See
        # pages_with_thumbnails()'s own docstring.
        carded: set = set()
        if keyword and page_rows:
            page_ids = [r[0] for r in page_rows]
            seg_rows = (
                await session.execute(
                    select(
                        TranscriptVersion.meeting_page_id, TranscriptVersion.segments
                    ).where(
                        TranscriptVersion.meeting_page_id.in_(page_ids),
                        TranscriptVersion.is_default.is_(True),
                    )
                )
            ).all()
            default_segments_by_page = {pid: segs or [] for pid, segs in seg_rows}
            carded = await pages_with_thumbnails(session, page_ids)

    def _result_snippet(page_id: int, slug: str, agenda_items: Optional[list]) -> dict:
        """The quote for one search result, plus the deep link into the
        moment it was said when that moment is knowable.

        **The quote stays query-matched.** A search result's job is
        showing *why this matched*, which the state/hub pages' heuristic
        pick deliberately does not answer -- what those pages lend here is
        the deep link, the timestamp and the card, never the selection.

        Two paths, and the fallback is not a rare edge case:
        find_matching_segment() works per segment, so a quoted phrase
        split across a cue boundary ("data center" ending one caption and
        starting the next) matches the joined blob but no single segment.
        An agenda-only match lands here too. Both still get a snippet,
        just no timestamp -- exactly the behaviour every result had before
        deep links existed.
        """
        # Deliberately excludes title/jurisdiction (see find_snippet()'s
        # docstring) since those already render directly above this in
        # meeting_list.html.
        plain = {
            "snippet": None,
            "start_seconds": None,
            "timestamp_label": None,
            "deep_link": None,
            "card_url": None,
        }
        if not keyword:
            return plain

        segments = default_segments_by_page.get(page_id, [])
        match = find_matching_segment(keyword, segments, fuzzy)
        if match is not None and match.get("start") is not None:
            index = match["index"]
            context = " ".join(
                (seg.get("text") or "") for seg in _context_window(segments, index)
            )
            start = match["start"]
            return {
                # The widened context re-marked, falling back to the
                # single segment's own quote if the term somehow doesn't
                # survive the join (it always should -- belt and braces on
                # a path that must never render an empty <blockquote>).
                "snippet": find_snippet(keyword, [context], fuzzy)
                or match["quote_html"],
                "start_seconds": start,
                "timestamp_label": format_timestamp_label(start),
                "deep_link": f"/m/{slug}?t={int(start)}",
                "card_url": (
                    f"/m/{slug}/card.jpg?t={int(start)}" if page_id in carded else None
                ),
            }

        agenda_text = " ".join(item.get("text", "") for item in (agenda_items or []))
        transcript_text = " ".join(seg.get("text", "") for seg in segments)
        return {
            **plain,
            "snippet": find_snippet(keyword, [transcript_text, agenda_text], fuzzy),
        }

    total_pages = max(1, (total + page_size - 1) // page_size)
    return {
        "pages": [
            {
                "slug": slug,
                "title": title,
                "date": date,
                # effective_jurisdiction(), not the raw stored string -- a
                # `manual_override`d row whose stored text predates always-
                # writing the full display_name() must show the same name
                # here (the /meetings listing, and the saved-search alert
                # digest email via find_new_matches_for_saved_search()
                # below, which reuses this dict as-is) as its own /j/ hub
                # already does.
                "jurisdiction": effective_jurisdiction(gov_id, jurisdiction_),
                "meeting_body": meeting_body,
                "platform": platform,
                # WO-99 -- the identity alongside the display name, so a
                # consumer of /meetings can join rather than match a
                # string.
                "gov_id": gov_id,
                "gov_type": gov_type,
                "meeting_kind": meeting_kind,
                "language": lang,
                # Quality-aware, not just "a version exists" -- a garbled
                # transcript shouldn't earn the same "Transcript" badge as
                # a real one. Language-independent on purpose (any
                # language counts, per explicit request) -- only quality
                # is gated. Same quality check as _has_good_transcript()
                # (via _has_real_warning_free_transcript()), inlined here
                # since transcript_warnings already rides along in the
                # main query -- re-querying per row would be a real N+1.
                "has_transcript": (
                    version_id is not None
                    and content_hash != _EMPTY_CONTENT_HASH
                    and _has_real_warning_free_transcript(warnings)
                ),
                "has_agenda": bool(agenda_items),
                # snippet + start_seconds/timestamp_label/deep_link/card_url
                # -- the last four are None whenever the match could not be
                # tied to a real transcript segment, and meeting_list.html
                # renders the row exactly as it always did in that case.
                **_result_snippet(page_id, slug, agenda_items),
                # "upcoming" / "recent" / None -- drives the date pill in
                # meeting_list.html. Any version at all counts as "has a
                # transcript" for this purpose (a garbled one is still
                # something the source published, so there's nothing left
                # to wait for), unlike the quality-gated badge above.
                "date_status": meeting_date_status(
                    date, has_transcript=version_id is not None
                ),
            }
            for (
                page_id,
                slug,
                title,
                date,
                jurisdiction_,
                meeting_body,
                platform,
                agenda_items,
                gov_id,
                gov_type,
                meeting_kind,
                lang,
                version_id,
                content_hash,
                warnings,
            ) in page_rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


async def find_new_matches_for_saved_search(
    search_params: dict, since: Optional[datetime]
) -> list[dict]:
    """The alert sweep's core query (archive/search_alerts.py) -- reuses
    list_pages() wholesale rather than reimplementing its filter/keyword/
    fuzzy logic, scoped to pages archived after `since` via
    `created_after`.

    `search_params` is stored using /meetings's own query-param name `q`
    (see SavedItem.search_params's docstring) -- list_pages()'s own
    keyword param is `keyword`, so a bare `list_pages(**search_params)`
    raises TypeError. Translated here rather than at every call site.
    """
    params = dict(search_params)
    keyword = params.pop("q", None)
    result = await list_pages(
        page_size=100,
        keyword=keyword,
        created_after=since,
        jurisdiction=params.get("jurisdiction"),
        date_from=params.get("date_from"),
        date_to=params.get("date_to"),
        has_agenda=params.get("has_agenda"),
        has_transcript=params.get("has_transcript"),
        fuzzy=bool(params.get("fuzzy", False)),
    )
    return result["pages"]


# The shared, multi-tenant vendor platforms -- one row each on /coverage,
# roughly ordered to match README.md's "Supported platforms" table. Most
# host video directly (or, for Viebit/Cablecast, are reached by
# delegation but ARE the real host); agenda sites
# that hand video off elsewhere are in FRONT_PLATFORMS below, and pages that
# only wrap one vendor's player are in WRAPPER_PLATFORMS. The line this dict draws against
# CUSTOM_PLATFORMS is "one product many jurisdictions buy" vs. "a bespoke
# scraper this app wrote for one government", NOT "hosts video" vs.
# "doesn't". Deliberately excludes
# Legistar/CivicPlus/PrimeGov/CivicWeb: those are calendar-tool detection
# routers that delegate to one of the platforms below via
# resolve_via_platform() (or, for CivicWeb, a direct YouTubeAssetFinder
# call) -- on every real, successfully-ingested push the delegated
# finder's own ResolvedMeeting is returned as-is, so MeetingPage.platform
# ends up "granicus"/"youtube"/etc., never "legistar"/"civicplus"/
# "primegov"/"civicweb" (confirmed by reading each adapter's resolve() --
# platform=self.platform_name only ever appears on their error-path
# returns, which are never pushed to the Archive since a push requires
# real segments/agenda_items). Listing them here would mean every one of
# those rows stays permanently exampleless, not because nothing's
# supported but because the label itself never occurs -- coverage.html
# adds a short note about these wrapper platforms instead of a row that
# can never have a demo. iqm2 and hyland both *can* embed/delegate a
# video from elsewhere (a raw Granicus HLS URL for iqm2; an occasional
# YouTube fallback for hyland -- see each adapter's own docstring) but,
# unlike the routers above, neither overrides ResolvedMeeting.platform
# when doing so -- confirmed by reading both adapters' resolve() end to
# end, platform=self.platform_name on every return path -- so they're
# genuine direct rows, not YouTube-delegation lookalikes.
#
# WO-35, 2026-08-21: four platforms that shipped 2026-08-19..21
# (destinyhosted #244, suiteone #263, castus #264, open_media #265) were
# missing from BOTH this dict and CUSTOM_PLATFORMS, so their rows hit
# get_platform_coverage()'s if/elif chain with no matching branch and
# vanished from /coverage entirely -- confirmed live on the production
# page (zero headings for all four) before this fix. That's the exact
# gap BACKLOG.md's own "[JUST-DO-IT] /coverage's 'By platform' section
# should list more platforms" entry described for the *previous* six
# (champds/iqm2/clerkbase/seattle_channel/telvue/hyland), recreated. The
# durable fix is tests/test_coverage_platform_registry.py, which now
# fails CI when a registered platform has no /coverage decision at all --
# same shape as WO-26's adapter-canary coverage test.
DIRECT_PLATFORMS: dict[str, str] = {
    "granicus": "Granicus",
    "civicclerk": "CivicClerk",
    # CivicPlus's own "CivicMedia" video widget (TikiLive-hosted) --
    # WO-341, 2026-09-13. A real, direct video host in its own right (not
    # a calendar/agenda router like "civicplus" itself, excluded below):
    # civicmedia.py keeps `resolved.platform = "civicmedia"` on every
    # pushable result, so a real row lands labeled this way. See
    # civicmedia.py's own module docstring.
    "civicmedia": "CivicMedia (CivicPlus/TikiLive)",
    "swagit": "Swagit",
    "viebit": "Viebit",
    # Coop WebTV (webtv.coop): one channel per customer, Montreal-area
    # governments. Direct video host; webtv_coop.py keeps its own platform
    # name on every result.
    "webtv_coop": "Coop WebTV (webtv.coop)",
    # Zoom cloud recordings a government shared (A7): zoom.py keeps its own
    # platform name; the MP4 is server-only, like ChampDS's VOD2.
    "zoom": "Zoom recording",
    # SWD Live (swd-live.com): Service Web Diffusion's council webcasts (Gatineau, Mont-Royal). Direct MP4 files; swd_live.py has its own platform.
    "swd_live": "SWD Live (swd-live.com)",
    # CATS (catstv.net): Bloomington IN community access TV; direct .m4v files and WebVTT captions. catstv.py has its own platform.
    "catstv": "CATS (catstv.net)",
    "escribe": "eScribe",
    "cablecast": "Cablecast",
    "champds": "CHAMP/ChampDS",
    "iqm2": "IQM2",
    "seattle_channel": "Seattle Channel",
    "telvue": "TelVue",
    "hyland": "Hyland OnBase Agenda Online",
    "townhallstreams": "Town Hall Streams",
    # 12milesout.com (Fisher Integrated, Inc.) -- a real, multi-tenant
    # government video vendor, one product many jurisdictions buy, same
    # shape as Town Hall Streams/SuiteOne above. WO-1047, 2026-09-24.
    "twelvemilesout": "12milesout.com",
    # spectrumstream.com (Studio Spectrum) -- same shape, a different
    # real multi-tenant vendor. WO-1047, 2026-09-24.
    "spectrumstream": "Spectrum Stream",
    "castus": "Castus",
    "suiteone": "SuiteOne Media",
    # Not a civic-video vendor like everything else in this dict -- Vimeo
    # is a general-purpose video host that a real, confirmed set of small
    # local governments use directly as their meeting-video platform
    # (WO-29, 2026-08-21). Listed here rather than under CUSTOM_PLATFORMS
    # because MeetingPage.platform really is "vimeo" for these rows, and
    # because it genuinely is one shared platform across many cities,
    # which is what this table's rows mean.
    "vimeo": "Vimeo",
    # Utah's statutory Public Notice Website (utah.gov/pmn) -- ENUMERATION_
    # METHODS.md §105, 2026-09-08. Listed here rather than under
    # CUSTOM_PLATFORMS because it's one shared system hundreds of Utah
    # governments (not one city) are legally required to post to, the
    # same "one shared platform across many jurisdictions" shape vimeo/
    # civiclive/destinyhosted already established above. Same delegation
    # nuance as those: utah_pmn.py keeps its own "utah_pmn" label only
    # when a notice's media is a bare file hosted directly on utah.gov
    # (no wrapper platform to delegate to); when the notice instead links
    # a YouTube/Vimeo/CivicClerk/etc video, resolve_via_platform() means
    # the row lands under THAT platform's own label instead (confirmed by
    # reading utah_pmn.py's resolve() end to end) -- so a "utah_pmn" row
    # is genuinely pushable, not permanently exampleless, the same
    # distinction destinyhosted/civiclive/proudcity already draw.
    "utah_pmn": "Utah Public Notice Website (PMN)",
    # Invintus (player.invintus.com) -- a general-purpose government
    # webcasting platform, WO-102, 2026-09-08. Found via a real gap on
    # University Place, WA's CivicPlus AgendaCenter page; confirmed live
    # against real, independent tenants in three different states
    # (University Place WA, Clark County WA, Leon County FL) -- see
    # invintus.py's own module docstring and `rtr-business/research/
    # ENUMERATION_METHODS.md` §102 for the full investigation. Reached
    # directly (detect_platform() claims a real clientID+eventID URL on
    # its own domain, no router/delegation involved), and invintus.py's
    # resolve() sets `resolved.platform = self.platform_name` on every
    # return path, so a real pushed row keeps its own "invintus" label,
    # same as vimeo/telvue above.
    "invintus": "Invintus",
    # Wistia (amsva.wistia.com etc.) -- a general-purpose video host, WO-161,
    # 2026-09-10. Confirmed live behind RegionalWebTV/Advanced Media
    # Solutions of Virginia's shared account, serving at least four
    # independent Virginia governments (Warrenton, Manassas,
    # Fredericksburg, Stafford County) -- the same "one shared platform
    # across many jurisdictions" shape as vimeo/invintus above, not a
    # bespoke single-city scraper. wistia.py's resolve() sets
    # `resolved.platform = self.platform_name` on every return path
    # (direct media/channel URL or a delegating government page, which
    # resets source_url back to the government's own page but keeps the
    # "wistia" platform label), so a real pushed row keeps its own label,
    # same as vimeo/telvue/invintus.
    "wistia": "Wistia",
    # BoxCast (boxcast.tv) -- a general-purpose government video vendor,
    # WO-227, 2026-09-11. Confirmed live across four independent
    # governments (Wilmington OH, St. Louis County - Clayton MO, Hondo
    # TX, Atlantic City NJ), the same "one shared platform across many
    # jurisdictions" shape as vimeo/wistia/invintus above, not a bespoke
    # single-city scraper. boxcast.py's `BoxcastAssetFinder.resolve()`
    # sets `resolved.platform = self.platform_name` on every return path
    # (a broadcast, view-embed, or channel URL alike), so a real pushed
    # row keeps its own "boxcast" label, same as vimeo/wistia/invintus.
    "boxcast": "BoxCast",
    # A bare video file on a government's own domain, Dropbox, or Google
    # Drive -- WO-303, 2026-09-12. Not a vendor civic-meeting platform at
    # all (there's no per-tenant page structure, just a file), but it's
    # the same "one adapter, many independent governments" shape as
    # vimeo/wistia/boxcast above -- Palisade town CO, Dundee city OR,
    # Cayuga Heights village NY (own domain), Enterprise city OR
    # (Dropbox), Kemmerer city WY (Google Drive) are five real, unrelated
    # governments already confirmed live. direct_file.py's resolve() sets
    # `resolved.platform = self.platform_name` on every return path
    # (including its graceful-degradation "not actually a video"
    # outcome), so a real pushed row keeps its own "direct_file" label,
    # same as vimeo/wistia/invintus/boxcast.
    "direct_file": "Direct video file (own domain / Dropbox / Google Drive)",
}

# One government's or one state's own system, with its own video or its own
# timed transcript.
CUSTOM_PLATFORMS: dict[str, str] = {
    "ca_legislature": "California State Legislature",
    "aurora_tv": "Aurora, CO (auroratv.org)",
    # Tampa, FL City Council's own real-time-captioning transcript webapp
    # (apps.tampagov.net) -- WO-73, 2026-08-30. Listed although the video is
    # YouTube's, because the timed transcript is the city's own. tampa.py
    # keeps its own platform name, but the first archived page is stored as
    # "youtube", so rows are also found by address.
    "tampa": "Tampa, FL City Council transcripts (city captions, YouTube video)",
    # Sliq Harmony -- WO-921, 2026-09-20. Native adapter (its own HLS
    # video and captions, no delegation), so a real pushed row keeps
    # "sliq_harmony" as its platform. Seven state legislature sites share
    # it, one tenant path each; see sliq_harmony.py's module docstring.
    "sliq_harmony": "Sliq Harmony (state legislature video archives)",
    # AV Capture All (media.avcaptureall.cloud) -- WO-1190, 2026-10-11. One viewer site for many small governments; direct .mp4 files and WebVTT
    # captions on download.avcaptureall.cloud, the record read through the headless browser (avcaptureall.py; office Macs only).
    "avcaptureall": "AV Capture All (media.avcaptureall.cloud)",
    # Internet Archive item pages (archive.org/details/{item_id}) -- WO-1962. Shared host; own-station uploads and YouTube-channel mirrors.
    "archiveorg": "Internet Archive item",
}

# Agenda sites and government pages that hand the recording to another
# company (2026-12-28). /coverage lists these apart from the video hosts and
# names the host on each example, so a front end is never presented as a
# video source of its own. A page here is found by its own address
# (_entry_platform_from_source_url()), because it is usually stored under
# the host's platform, and it counts under that host as well.
FRONT_PLATFORMS: dict[str, str] = {
    # Destiny Software's AgendaQuick (public.destinyhosted.com) -- an
    # agenda/minutes CMS across 61 confirmed real tenants, not a video
    # host, so it looks at first glance like the Legistar/CivicPlus
    # routers excluded above. It isn't, and the difference is worth being
    # precise about: destinyhosted.py delegates to
    # GenericFallbackAssetFinder and only reassigns
    # `resolved.platform = "destinyhosted"` when the delegate came back
    # "unknown" -- i.e. when nothing deeper was found and this page IS
    # the terminal identity. A generic-fallback resolve can still carry
    # real agenda_items/media from the AgendaQuick page itself, so those
    # rows are pushable and really do land labeled "destinyhosted"
    # (unlike legistar/civicplus, whose own label only ever appears on
    # never-pushed error returns). Same shape as hyland above.
    "destinyhosted": "Destiny AgendaQuick",
    # open.media -- a real shared vendor across 7 confirmed tenants, but
    # a YouTube-delegating one: openmedia.py hands off to
    # YouTubeAssetFinder.resolve_video_id() and never reassigns
    # `resolved.platform` afterwards (confirmed by reading resolve() end
    # to end -- it sets title/jurisdiction/external_id/agenda_link only),
    # so a real ingested open.media page's MeetingPage.platform is
    # "youtube". Found by its address instead.
    "open_media": "open.media",
    # ProudCity (WordPress `wp-proud-meeting` plugin) -- same shape as
    # open_media above: proudcity.py delegates to
    # YouTubeAssetFinder.resolve_video_id() on the (common) video-found
    # path and never reassigns `resolved.platform` there, so most real
    # pushed rows carry platform="youtube", recovered via
    # _entry_platform_from_source_url(). Unlike open_media, its own
    # "proudcity" label CAN survive on a real pushed row -- the no-video/external-video-pointer path
    # returns platform=self.platform_name directly, and that row is still
    # pushable when real agenda_items (bookmarks) or an agenda_link exist
    # even with no video. See proudcity.py's own module docstring.
    "proudcity": "ProudCity",
    # CivicLive (Intrafinity, formerly West Corp) -- WO-92, 2026-09-01.
    # Same shape as destinyhosted above: a real, shared 1000+-customer
    # municipal CMS with no video product of its own, whose adapter
    # delegates to GenericFallbackAssetFinder and only reassigns
    # `resolved.platform = "civiclive"` when nothing deeper resolved (an
    # off-domain redirect delegation, e.g. to CivicClerk, keeps THAT
    # platform's own label instead -- see civiclive.py's own module
    # docstring). A generic-fallback resolve can still carry a real
    # agenda_link/video from the CivicLive page itself, so a "civiclive"
    # row is genuinely pushable, not permanently exampleless.
    "civiclive": "CivicLive",
    "slc": "Salt Lake City meeting recaps",
    "lims": "Minneapolis LIMS",
    "clerkbase": "ClerkBase (clerkshq.com)",
}

# Pages that only wrap one vendor's player for one customer. They get no
# /coverage row (Ryan, 2026-12-28: don't claim unique meetings for what is
# really a skin of Invintus); their meetings are examples of the vendor.
# key -> (the vendor's key, the label for the detail table).
WRAPPER_PLATFORMS: dict[str, tuple[str, str]] = {
    "chicago_elms": ("vimeo", "Chicago City Clerk (ELMS)"),
    "az_legislature": ("invintus", "Arizona State Legislature (azleg.gov)"),
    "tvw": ("invintus", "Washington State Legislature (tvw.org)"),
    "cvtv": ("invintus", "CVTV, Clark/Vancouver WA (cvtv.org)"),
}

# Registered platforms (app/platforms/__init__.py's
# register_all_finders()) that deliberately get NO /coverage row, each
# with the real reason -- the direct analogue of scripts/adapter_canary.py's
# CANARY_EXCLUSIONS, and the other half of the WO-35 guard.
#
# tests/test_coverage_platform_registry.py asserts every registered
# platform appears in exactly one of DIRECT_PLATFORMS, CUSTOM_PLATFORMS,
# FRONT_PLATFORMS, WRAPPER_PLATFORMS or this dict -- so a new adapter that
# forgets /coverage fails CI at PR time instead of silently vanishing from the page, which is what
# happened to destinyhosted/suiteone/castus/open_media (and, before them,
# to champds/iqm2/clerkbase/seattle_channel/telvue/hyland). Adding a
# platform means making a real decision here, not defaulting to silence.
COVERAGE_EXCLUSIONS: dict[str, str] = {
    "legistar": (
        "Calendar/agenda router: legistar.py delegates via "
        "resolve_via_platform() and the delegated finder's own "
        "ResolvedMeeting is returned as-is, so a successfully-ingested "
        "page's MeetingPage.platform is 'granicus'/'youtube'/etc., never "
        "'legistar'. Its own label appears only on error-path returns, "
        "which are never pushed (a push requires real segments or "
        "agenda_items) -- a row here could never have a real example. "
        "coverage.html's 'What about Platform XYZ?' section explains "
        "this to visitors in prose instead."
    ),
    "civicplus": (
        "Same calendar/agenda-router shape as legistar above -- "
        "delegates to Granicus via resolve_via_platform(), keeps none of "
        "its own platform identity on any pushable result. Named in "
        "coverage.html's 'What about Platform XYZ?' prose."
    ),
    "primegov": (
        "Same shape, delegating to YouTube via "
        "YouTubeAssetFinder.resolve_video_id() rather than "
        "resolve_via_platform(). Its source_url IS preserved, so "
        "_wrapper_detail_label() can still name it in the full "
        "jurisdiction table's 'Detail page' column -- but the 'By "
        "platform' section deliberately doesn't give it a row, since "
        "that section exists to show which video platforms are "
        "supported, and PrimeGov meetings appear there under YouTube's "
        "own deliberate exclusion below. Named in 'What about Platform "
        "XYZ?' prose."
    ),
    "civicweb": (
        "Same as primegov -- a YouTube-delegating calendar tool, named "
        "in 'What about Platform XYZ?' prose and recoverable in the "
        "'Detail page' column via _wrapper_detail_label()."
    ),
    "boarddocs": (
        "Same shape as primegov, WO-365 (2026-09-14): boarddocs.py calls "
        "YouTubeAssetFinder.resolve_video_id()/VimeoAssetFinder."
        "resolve_video_id() directly (not resolve_via_platform()), so a "
        "pushable row's MeetingPage.platform ends up 'youtube'/'vimeo', "
        "never 'boarddocs' -- its own label only ever appears on a "
        "no-video/unmapped-service return, which is never pushed (no "
        "segments/agenda_items/video_url). source_url IS preserved as "
        "the original go.boarddocs.com meeting page, so "
        "_wrapper_detail_label() still names it in the 'Detail page' "
        "column. Named in coverage.html's 'What about Platform XYZ?' "
        "prose."
    ),
    "municode_meetings": (
        "Same calendar/agenda-router shape as legistar/civicplus above -- "
        "municode_meetings.py delegates via resolve_via_platform() (to "
        "YouTube or Vimeo, confirmed both live) and returns the delegated "
        "finder's own ResolvedMeeting as-is, so a successfully-ingested "
        "page's MeetingPage.platform is 'youtube'/'vimeo', never "
        "'municode_meetings'. Unlike primegov/civicweb, source_url is NOT "
        "preserved as the original municodemeetings.com page (resolve() "
        "calls resolve_via_platform() the same way civicplus.py does, not "
        "YouTubeAssetFinder.resolve_video_id() directly with the original "
        "URL the way primegov.py does), so it's not recoverable via "
        "_wrapper_detail_label() either -- a row here could never have a "
        "real example. Named in coverage.html's 'What about Platform "
        "XYZ?' section."
    ),
    "youtube": (
        "Deliberate product decision, not an oversight: a viewer already "
        "gets a good deep-linkable transcript straight from YouTube for a "
        "directly-pasted YouTube URL, so this page steers people toward "
        "pasting the government page that embeds it instead. See the "
        "'What about YouTube?' section in coverage.html, and "
        "test_coverage_page_excludes_youtube_as_its_own_row."
    ),
    "unknown": (
        "generic_fallback.py's registered platform_name -- the literal "
        "string detect_platform() returns for an unrecognized host, not "
        "a platform anyone could look for on this page. Rows land in the "
        "full jurisdiction table as 'Custom/Generic' (with the raw video "
        "host shown where one was found) via _platform_split(); a 'By "
        "platform' row for it would be meaningless."
    ),
}

# YouTube is deliberately never its own /coverage row -- a viewer already
# gets a good deep-linkable transcript straight from YouTube itself for
# a directly-pasted YouTube URL, so this page steers people toward
# pasting the government page that embeds/links it instead (a Granicus/
# Swagit/etc. page, or one of the CUSTOM_PLATFORMS above) wherever one
# exists. See coverage.html's own footer note, and COVERAGE_EXCLUSIONS
# above.

# How many example rows to show per platform on /coverage. Granicus gets
# more because it's this app's most common platform by a wide margin (see
# README's "Supported platforms" table ordering) -- showing several cities
# under it communicates real vendor breadth in a way a single example
# doesn't. Every other DIRECT_PLATFORMS/CUSTOM_PLATFORMS key uses the
# default.
_DEFAULT_EXAMPLE_COUNT = 3
_PLATFORM_EXAMPLE_COUNTS: dict[str, int] = {"granicus": 5}


def _select_examples(examples: list[dict], count: int) -> list[dict]:
    """Pick up to `count` examples out of all real examples found for a
    platform, preferring (1) a different jurisdiction each time, so a
    multi-example row demonstrates real multi-city breadth instead of
    several meetings from the same one city, then (2) has_transcript=True
    within that first pass, so the examples shown make for a convincing
    demo. Never fabricates rows -- a platform with only 1-2 real
    jurisdictions (most CUSTOM_PLATFORMS entries are single-city scrapers
    by nature) just returns however many real examples actually exist.
    """
    if not examples:
        return []
    ordered = sorted(examples, key=lambda e: not e["has_transcript"])
    seen_jurisdictions: set = set()
    picked: list[dict] = []
    leftover: list[dict] = []
    for e in ordered:
        j = e["jurisdiction"]
        if j is None or j not in seen_jurisdictions:
            if j is not None:
                seen_jurisdictions.add(j)
            picked.append(e)
        else:
            leftover.append(e)
        if len(picked) >= count:
            return picked[:count]
    picked.extend(leftover)
    return picked[:count]


def _entry_platform_from_source_url(source_url_normalized: str) -> Optional[str]:
    """The /coverage key of the page a meeting was posted on, read from its
    own address, or None. Needed because most of these pages are stored under
    the video host's platform (a Destiny AgendaQuick page is usually
    "swagit"). A small deliberate duplicate of app/platforms/base.py's
    detect_platform(): archive/ doesn't import from app/.
    """
    netloc = urlparse(source_url_normalized).netloc.lower()
    path = urlparse(source_url_normalized).path.lower()
    if "lims.minneapolismn.gov" in netloc:
        return "lims"
    if netloc.endswith("slc.gov") and "-meeting-recap" in path:
        return "slc"
    if "clerkshq.com" in netloc:
        return "clerkbase"
    # Same check app/platforms/base.py's detect_platform() uses for this
    # platform, kept character-for-character: every real tenant is a
    # `{tenant}.open.media` subdomain (7 confirmed live -- see README's
    # platform table).
    if netloc.endswith("open.media"):
        return "open_media"
    if netloc.endswith("destinyhosted.com"):
        return "destinyhosted"
    if netloc.endswith((".hosted.civiclive.com", ".hosted2.civiclive.com")):
        return "civiclive"
    if netloc == "apps.tampagov.net":
        return "tampa"
    # Duplicated from app/platforms/proudcity.py's PROUDCITY_KNOWN_DOMAINS
    # for the same reason as everything else in this function -- archive/
    # doesn't import from app/. Keep these two lists in sync by hand when
    # a new ProudCity tenant is confirmed and registered there.
    if netloc in {
        "townoffairfaxca.gov",
        "www.cityofbelvedere.org",
        "www.cityofsanrafael.org",
        "www.somervillenj.org",
        "www.holyoke.org",
        "cityofmiamisburg.com",
        "santa-ana.gov",
        "www.colma.ca.gov",
        "delawarecounty.in.gov",
        "www.cityofmontclair.org",
        "elatownship.gov",
        "cityofpalmview.gov",
        "www.westhamptonbeach.gov",
        "www.johnsoncitytx.org",
        "wilmingtonohio.gov",
        "www.hellamtownship.gov",
        "mckenziecountynd.gov",
        "alvordtx.gov",
        "cherrytownship.com",
        "franklin-twp.org",
    }:
        return "proudcity"
    return None


def _coverage_row(key: str, label: str, examples: list[dict]) -> dict:
    count = _PLATFORM_EXAMPLE_COUNTS.get(key, _DEFAULT_EXAMPLE_COUNT)
    selected = _select_examples(examples, count)
    return {
        "platform": key,
        "label": label,
        "examples": selected,
        # Kept for back-compat with any caller/test that reads a single
        # "best" example (same has_transcript-preferred pick as before) --
        # coverage.html itself now renders `examples` (plural).
        "example": selected[0] if selected else None,
        "page_count": len(examples),
    }


async def get_platform_coverage() -> dict:
    """Grouped rows for the public /coverage page: up to a few real example
    pages per platform (see _PLATFORM_EXAMPLE_COUNTS), preferring a good
    transcript and distinct jurisdictions. Returns {"direct": [...],
    "custom": [...], "fronts": [...]}.

    A meeting counts under its video host and, when it was posted on a page
    in FRONT_PLATFORMS or CUSTOM_PLATFORMS, under that page too. A page in
    WRAPPER_PLATFORMS counts under its vendor only.

    Every key is returned even with no example, and coverage.html shows only
    the rows that have one: a platform is claimed publicly once a real page
    proves it, and appears by itself when that page exists.
    """
    async with async_session() as session:
        stmt = select(
            MeetingPage.platform,
            MeetingPage.slug,
            MeetingPage.title,
            MeetingPage.jurisdiction,
            MeetingPage.source_url_normalized,
            TranscriptVersion.id,
            TranscriptVersion.transcript_warnings,
        ).outerjoin(
            TranscriptVersion,
            and_(
                TranscriptVersion.meeting_page_id == MeetingPage.id,
                TranscriptVersion.is_default.is_(True),
                TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
            ),
        )
        rows = (await session.execute(stmt)).all()

    shown = set(DIRECT_PLATFORMS) | set(CUSTOM_PLATFORMS) | set(FRONT_PLATFORMS)
    by_key: dict[str, list[dict]] = {}
    for platform, slug, title, jurisdiction, source_url, version_id, warnings in rows:
        has_transcript = version_id is not None and _has_real_warning_free_transcript(
            warnings
        )
        example = {
            "slug": slug,
            "title": title,
            "jurisdiction": jurisdiction,
            "has_transcript": has_transcript,
        }

        host = (
            WRAPPER_PLATFORMS[platform][0]
            if platform in WRAPPER_PLATFORMS
            else platform
        )
        posted_on = _entry_platform_from_source_url(source_url)
        # A raw pasted YouTube link matches neither: YouTube is excluded.
        for key in {host, posted_on} & shown:
            row = dict(example)
            if key in FRONT_PLATFORMS and host != key:
                row["video_host"] = (
                    "YouTube" if host == "youtube" else _PLATFORM_LABELS.get(host)
                )
            by_key.setdefault(key, []).append(row)

    def _rows(platforms: dict[str, str]) -> list[dict]:
        return [_coverage_row(k, v, by_key.get(k, [])) for k, v in platforms.items()]

    return {
        "direct": _rows(DIRECT_PLATFORMS),
        "custom": _rows(CUSTOM_PLATFORMS),
        "fronts": _rows(FRONT_PLATFORMS),
    }


async def get_jurisdiction_coverage() -> list[dict]:
    """One row per distinct jurisdiction (MeetingPage.jurisdiction) with
    at least one archived meeting -- a real "did you cover my city"
    roster meant to be Ctrl+F'd, complementing get_platform_coverage()'s
    per-platform summary above it on /coverage. That one groups by
    engineering detail (which vendor) most viewers don't think in terms
    of; user request 2026-08-12: "only software engineers think platform
    first... most people want to ctrl-f 'napa' or 'aurora'." Sorted
    alphabetically (case-insensitively), not by volume or recency, since
    Ctrl+F relies on the reader's own scan order matching what they
    typed, not this app's.

    No platform grouping/exclusion logic here (unlike
    get_platform_coverage()) -- a real archived meeting counts regardless
    of which platform or delegation path found it, since "did you cover
    my city" doesn't care how.
    """
    async with async_session() as session:
        stmt = (
            select(
                MeetingPage.jurisdiction,
                MeetingPage.slug,
                MeetingPage.title,
                TranscriptVersion.id,
                TranscriptVersion.transcript_warnings,
            )
            .outerjoin(
                TranscriptVersion,
                and_(
                    TranscriptVersion.meeting_page_id == MeetingPage.id,
                    TranscriptVersion.is_default.is_(True),
                    TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
                ),
            )
            .where(MeetingPage.jurisdiction.is_not(None))
        )
        rows = (await session.execute(stmt)).all()

    by_jurisdiction: dict[str, list[dict]] = {}
    for jurisdiction, slug, title, version_id, warnings in rows:
        has_transcript = version_id is not None and _has_real_warning_free_transcript(
            warnings
        )
        by_jurisdiction.setdefault(jurisdiction, []).append(
            {"slug": slug, "title": title, "has_transcript": has_transcript}
        )

    result = []
    for jurisdiction in sorted(by_jurisdiction, key=str.casefold):
        examples = by_jurisdiction[jurisdiction]
        example = next((e for e in examples if e["has_transcript"]), examples[0])
        result.append(
            {
                "jurisdiction": jurisdiction,
                "example": example,
                "page_count": len(examples),
            }
        )
    return result


async def count_transcribed_pages() -> int:
    """How many archived meetings (across every jurisdiction/platform,
    same inclusive population as get_jurisdiction_coverage() above --
    "did you cover my city" doesn't care which platform) have a real,
    non-garbled default transcript. Backs the dynamic count line in
    /coverage's lede. A single bounded SQL aggregate, not a Python loop
    over every page -- same reasoning as get_all50_page_data()'s
    transcript_count."""
    async with async_session() as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(MeetingPage)
                .where(
                    MeetingPage.jurisdiction.is_not(None),
                    _good_default_transcript_exists(),
                )
            )
        ).scalar_one()


# --- get_full_jurisdiction_coverage() and its helpers -----------------------
# BACKLOG.md's "Coverage page -- a public, sortable/filterable table" entry:
# one row per successfully-archived jurisdiction (same population as
# get_jurisdiction_coverage() above, sharing its `MeetingPage.jurisdiction
# is not None` gate), but with the fuller per-jurisdiction column spec that
# function was never meant to carry -- video/agenda/transcript yes-no
# columns, a two-column provider split, an outcome bucket, and a
# last-verified date. Deliberately a new function rather than growing
# get_jurisdiction_coverage() itself: that one backs the existing "Every
# place we've covered" table and its own tests, which should keep behaving
# exactly as before.


# The page a meeting was posted on, for the "Detail page" column: every page
# _entry_platform_from_source_url() knows, plus three calendar tools that
# have no /coverage row but keep their own address when they hand off.
def _wrapper_detail_label(source_url_normalized: str) -> Optional[str]:
    entry = _entry_platform_from_source_url(source_url_normalized)
    if entry:
        return _PLATFORM_LABELS[entry]
    netloc = urlparse(source_url_normalized).netloc.lower()
    if netloc.endswith("primegov.com"):
        return "PrimeGov"
    if netloc.endswith("civicweb.net"):
        return "CivicWeb"
    if netloc == "go.boarddocs.com":
        # WO-365: boarddocs.py keeps the original meeting address.
        return "BoardDocs"
    return None


_PLATFORM_LABELS: dict[str, str] = {
    **DIRECT_PLATFORMS,
    **CUSTOM_PLATFORMS,
    **FRONT_PLATFORMS,
    **{key: label for key, (_, label) in WRAPPER_PLATFORMS.items()},
}

# ResolvedMeeting.video_format values whose `video_url` is an iframe
# *embed page*, not a fetchable media file -- so on-demand Whisper can
# never run against them no matter what, and /coverage's "Audio
# transcript possible" column must say no. See the full reasoning at the
# one use site in get_full_jurisdiction_coverage() below. Keep this in
# sync with any new adapter that stores an embed URL as `video_url`:
# tests/test_coverage_platform_registry.py asserts the set stays
# non-empty and correctly typed, but only a human reading a new adapter
# can decide whether its format belongs here.
# Re-exported from archive/utils/video_formats.py so existing callers
# and tests keep working; that module is the single definition.
_IFRAME_EMBED_VIDEO_FORMATS = IFRAME_EMBED_VIDEO_FORMATS


def _platform_split(
    platform: str, source_url_normalized: str, video_url: Optional[str]
) -> tuple[str, str]:
    """Returns (detail_page_label, video_label) for one MeetingPage row.

    Only genuinely splits into two different labels when there's real
    recoverable evidence they differ (the YouTube-wrapper case, or a
    generic_fallback "unknown" row where the raw video host is at least
    visible even though it isn't a named platform this app has an adapter
    for) -- everywhere else both columns show the same label, which is the
    honest answer given what's actually stored. Per CLAUDE.md's
    wrapper-platform bullet, a Legistar/CivicPlus-delegated row's
    MeetingPage.platform is already overwritten to the delegated platform
    (e.g. "granicus") by the time it's ingested, and source_url_normalized
    is the delegated platform's own URL too -- this app genuinely has no
    stored way to tell, post-hoc, that a given Granicus row arrived via a
    Legistar page rather than a directly-pasted Granicus link. Showing
    "Detail page: Granicus; Video: Granicus" for that row isn't a missed
    split, it's the real limit of what's recoverable from stored data.
    """
    if platform == "youtube":
        wrapper = _wrapper_detail_label(source_url_normalized)
        if wrapper:
            return wrapper, "YouTube"
        return "YouTube", "YouTube"
    if platform == "unknown":
        # generic_fallback.py's own scan for a directly playable media URL
        # (no named platform/adapter involved) -- the raw host is real,
        # derivable signal even though it isn't a platform this app has
        # code for, so it's shown as-is rather than guessed at (e.g. never
        # labeled "Vimeo" without a confirmed vimeo.com host -- see
        # CLAUDE.md's "don't claim a data path works without a positive
        # example" convention).
        if video_url:
            host = urlparse(video_url).netloc or "Custom/Generic"
            return "Custom/Generic", host
        return "Custom/Generic", "Custom/Generic"
    label = _PLATFORM_LABELS.get(platform, platform)
    if platform in WRAPPER_PLATFORMS:
        return label, _PLATFORM_LABELS[WRAPPER_PLATFORMS[platform][0]]
    return _wrapper_detail_label(source_url_normalized) or label, label


# Mirrors app/db/outcomes.py's classify_outcome() bucket names/ordering, but
# reads MeetingPage/TranscriptVersion (archive/db/models.py) instead of a
# MeetingResolution row (app/db/models.py, a different schema on a
# different service's DB) -- archive/ deliberately doesn't import from
# app/ (see README's project-structure notes on other deliberately-
# duplicated utils), and the inputs differ anyway (a page's already-
# persisted state here vs. a fresh resolve() payload there). Same bucket
# keys, so a reader comparing the two /admin/stats-style views gets the
# same mental model.
_OUTCOME_LABELS: dict[str, str] = {
    "no_video": "No video",
    "blank_transcript": "Blank/no transcript",
    "agenda_fallback": "Agenda only",
    "garbled_transcript": "Garbled transcript",
    # Added 2026-08-23 alongside _GRANICUS_TRUNCATION_MARKER -- its own
    # bucket rather than folded into "garbled_transcript": the covered
    # portion is real, correct content (a government-provided caption,
    # not a hallucination), it just stops early -- a different problem
    # than garbled, worth telling apart in a report the same way
    # agenda_fallback is kept distinct from blank_transcript.
    #
    # Label deliberately does NOT name Granicus (renamed 2026-08-24).
    # The Granicus 36,000-cue cap is only the first *detected* form of
    # truncation, not the only one that exists, and a platform-specific
    # label invites a reader to assume a page in this bucket is a
    # Granicus page. Add new forms by extending _TRUNCATION_MARKERS
    # below rather than by minting a parallel bucket.
    "truncated_transcript": "Truncated transcript",
    # WO-1181: station captions with almost no words for the meeting's
    # length. Own bucket: the text is real but nearly empty, which is neither
    # garbled nor cut off.
    "sparse_captions": "Captions near-empty at the source",
    "non_english_transcript": "Transcript (non-English)",
    "success": "Transcript (English)",
    # Added 2026-09-09 (WO-135) alongside the two YouTube permanent-
    # failure transcript markers. Deliberately its own bucket rather than
    # folded into "blank_transcript": both look identical to a reader
    # scanning /internal/transcript-quality-audit (zero segments) but mean
    # very different things -- blank_transcript is "the government's own
    # source hasn't produced a transcript yet, might tomorrow";
    # captions_disabled is "confirmed, via a real yt-dlp metadata check,
    # that this will never happen on its own" -- and only one of those two
    # is worth a human's attention or a local Whisper run (WO-136).
    "captions_disabled": "Captions disabled / video unavailable",
    # WO-2042: the recording has no sound, or its source no longer serves it.
    "source_gone": "No sound or source gone",
}
# Lower is better -- used to pick which of a jurisdiction's several pages
# best represents it (same "prefer the most convincing real example"
# intent as _select_examples() above, just scored on the fuller bucket
# list instead of a single has_transcript bool). truncated_transcript
# ranks just above garbled_transcript -- most of a real transcript is
# arguably more useful to a reader than one that's full-length but
# possibly-hallucinated, though this ordering is a judgment call, not a
# measured one.
_OUTCOME_RANK: dict[str, int] = {
    "success": 0,
    "non_english_transcript": 1,
    "garbled_transcript": 2,
    "truncated_transcript": 3,
    # Near-empty captions are worse than a cut-off transcript, better than
    # nothing but an agenda (WO-1181).
    "sparse_captions": 4,
    "agenda_fallback": 5,
    "blank_transcript": 6,
    # Ranked worse than blank_transcript (which might still improve on its
    # own) but better than no_video (there's at least a real, playable
    # video here) -- added WO-135, 2026-09-09.
    "captions_disabled": 7,
    # WO-2042: no sound, or the source is gone -- the same tier as
    # captions_disabled (a known, lasting reason there is no transcript).
    "source_gone": 7,
    "no_video": 8,
}


def _classify_page_outcome(
    *,
    video_url: Optional[str],
    agenda_items: Optional[list],
    default_content_hash: Optional[str],
    default_transcript_warnings: Optional[list],
    default_transcript_language: Optional[str],
) -> str:
    if not video_url:
        return "no_video"
    # Checked BEFORE the empty-content branch below on purpose (WO-135):
    # both YouTube permanent-failure transcript markers only ever sit on
    # an empty-content default version (see record_youtube_video_status()),
    # so without this ordering they'd silently fall into
    # blank_transcript/agenda_fallback -- correct in the narrow "zero
    # segments" sense, but losing the one fact (this is CONFIRMED
    # permanent, not just not-yet-posted) that bucket exists to surface.
    if default_transcript_warnings and any(
        marker in w
        for w in default_transcript_warnings
        for marker in _YOUTUBE_PERMANENT_TRANSCRIPT_FAILURE_MARKERS
    ):
        return "captions_disabled"
    # WO-2042: same reasoning as captions_disabled just above -- these sit
    # on an empty default version, and the bucket keeps the known reason.
    if default_transcript_warnings and any(
        marker in w
        for w in default_transcript_warnings
        for marker in _SOURCE_GONE_MARKERS
    ):
        return "source_gone"
    if default_content_hash is None or default_content_hash == _EMPTY_CONTENT_HASH:
        if agenda_items:
            return "agenda_fallback"
        return "blank_transcript"
    if default_transcript_warnings and any(
        _GARBLED_MARKER in w or _HALLUCINATION_MARKER in w
        for w in default_transcript_warnings
    ):
        return "garbled_transcript"
    if default_transcript_warnings and any(
        marker in w
        for w in default_transcript_warnings
        for marker in _TRUNCATION_MARKERS
    ):
        return "truncated_transcript"
    if default_transcript_warnings and any(
        _SPARSE_CAPTIONS_MARKER in w for w in default_transcript_warnings
    ):
        return "sparse_captions"
    if default_transcript_language and default_transcript_language != "en":
        return "non_english_transcript"
    return "success"


def _agenda_text_chars(agenda_items) -> int:
    """Characters of real agenda text on a page, for sizing "is there
    enough here to be worth indexing?" against a measured floor rather
    than a guess.

    Counts item titles/text only -- never timestamps or URLs, which are
    navigation, not content. See get_thin_page_audit() for the floor this
    is compared against.
    """
    if not isinstance(agenda_items, list):
        return 0
    total = 0
    for item in agenda_items:
        if isinstance(item, dict):
            value = item.get("title") or item.get("text") or ""
        else:
            value = item
        if isinstance(value, str):
            total += len(value.strip())
    return total


# The boilerplate a page with no video and no transcript renders anyway,
# measured from meeting_page.html itself:
#
#    42  "No video link found on this Legistar page."   (video_warnings)
#    41  "No transcript available for this meeting."
#   ---
#    83  apology floor
#
# Ryan's framing (2026-08-25): the minimum characters on a real agenda
# should exceed the maximum characters of apology text. An agenda_link
# contributes zero characters of content -- it is a URL rendered as one
# "We think we found an agenda here" pointer -- so a page holding only
# that can never clear this, which is why _is_empty_page_condition() no
# longer counts it. Reported by get_thin_page_audit() rather than
# enforced as a threshold: nothing has yet measured whether trivially
# short real agendas exist in production, and inventing a cutoff before
# looking is exactly the guess this repo's conventions warn against.
_APOLOGY_FLOOR_CHARS = 83


async def get_thin_page_audit(slugs: Optional[set[str]] = None) -> dict:
    """Which archived pages hold nothing a reader can use, and why.

    Built 2026-08-25 (WO-62) to size the Soft 404 fix in the same pass
    that shipped it, rather than de-indexing an unknown number of live
    pages on a hunch. Google flagged /m/fairview-tn-2025-10-02-regular-
    meeting as a Soft 404; it turned out to hold only an agenda_link,
    which _is_empty_page_condition() used to count as content.

    Buckets:
      * "empty"            -- none of the four content signals. Already
                              excluded from browse/sitemap/feed before
                              WO-62; reported as a cross-check against the
                              17-of-~1,200 figure recorded when that
                              predicate was written.
      * "agenda_link_only" -- an agenda_link and nothing else. The newly
                              excluded set: exactly what WO-62 changed.
      * "has_content"      -- counted only.

    `platform` rides along on every thin row on purpose: a
    generic_fallback agenda_link is a best-effort guess, while a
    Legistar/Granicus one is usually a real agenda document. If this set
    turns out to be large, that distinction is how it gets narrowed --
    with real numbers rather than a second guess.

    `slugs`, if given, restricts to those pages, so a specific Search
    Console URL gets a straight answer instead of being inferred from a
    bucket total.

    Read-only. Reads only cheap columns, never TranscriptVersion.segments
    -- see MeetingPage.search_corpus's docstring on why that matters at
    this table's real production scale.
    """
    any_version = aliased(TranscriptVersion)
    has_any_version = (
        select(any_version.id)
        .where(any_version.meeting_page_id == MeetingPage.id)
        .correlate(MeetingPage)
        .exists()
    )

    stmt = select(
        MeetingPage.slug,
        MeetingPage.platform,
        MeetingPage.video_url,
        MeetingPage.agenda_items,
        MeetingPage.agenda_link,
        has_any_version.label("has_version"),
    )
    if slugs:
        stmt = stmt.where(MeetingPage.slug.in_(slugs))

    async with async_session() as session:
        rows = (await session.execute(stmt)).all()

    counts = {"empty": 0, "agenda_link_only": 0, "has_content": 0}
    thin_pages: list[dict] = []
    for slug, platform, video_url, agenda_items, agenda_link, has_version in rows:
        agenda_chars = _agenda_text_chars(agenda_items)
        # Same three signals _is_empty_page_condition() now tests, in the
        # same order. agenda_link is deliberately absent from this list.
        has_content = bool(video_url) or agenda_chars > 0 or bool(has_version)

        if has_content:
            counts["has_content"] += 1
            continue

        bucket = "agenda_link_only" if agenda_link else "empty"
        counts[bucket] += 1
        thin_pages.append(
            {
                "slug": slug,
                "platform": platform,
                "bucket": bucket,
                "agenda_link": agenda_link,
                "agenda_text_chars": agenda_chars,
            }
        )

    thin_pages.sort(key=lambda p: (p["bucket"], p["platform"] or "", p["slug"]))
    by_platform: dict[str, int] = {}
    for page in thin_pages:
        if page["bucket"] == "agenda_link_only":
            key = page["platform"] or "unknown"
            by_platform[key] = by_platform.get(key, 0) + 1

    return {
        "total_pages": len(rows),
        "apology_floor_chars": _APOLOGY_FLOOR_CHARS,
        "counts": counts,
        "agenda_link_only_by_platform": by_platform,
        "thin_pages": thin_pages,
    }


async def get_transcript_quality_audit(
    list_outcomes: Optional[set[str]] = None,
) -> dict:
    """Aggregate page counts per outcome bucket (same buckets as
    _classify_page_outcome above / app/db/outcomes.py's classify_outcome())
    across EVERY archived page, not just one best-example-per-jurisdiction
    row like get_full_jurisdiction_coverage() below returns -- for
    answering "how many archived meetings have a low-quality/garbled/
    non-English/missing transcript" without needing direct DATABASE_URL
    access (same reasoning as /internal/schema-info). Reads only the same
    cheap columns _classify_page_outcome already needs, never
    TranscriptVersion.segments -- see MeetingPage.search_corpus's own
    docstring on why that matters at this table's real production scale.

    `list_outcomes`, if given, also returns identifying rows (slug, real
    source URL, platform, language, warnings) for every page landing in
    one of those buckets -- e.g. {"garbled_transcript"} to get the real
    list of garbled pages to target directly (scripts/
    transcribe_backlog_locally.py --url), rather than just their count.
    Still never touches segments.
    """
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.slug,
                    MeetingPage.source_url_normalized,
                    MeetingPage.platform,
                    MeetingPage.video_url,
                    MeetingPage.agenda_items,
                    TranscriptVersion.content_hash,
                    TranscriptVersion.transcript_warnings,
                    TranscriptVersion.language,
                ).outerjoin(
                    TranscriptVersion,
                    and_(
                        TranscriptVersion.meeting_page_id == MeetingPage.id,
                        TranscriptVersion.is_default.is_(True),
                    ),
                )
            )
        ).all()

    counts: dict[str, int] = {}
    examples: list[dict] = []
    for (
        slug,
        source_url_normalized,
        platform,
        video_url,
        agenda_items,
        content_hash,
        transcript_warnings,
        language,
    ) in rows:
        outcome = _classify_page_outcome(
            video_url=video_url,
            agenda_items=agenda_items,
            default_content_hash=content_hash,
            default_transcript_warnings=transcript_warnings,
            default_transcript_language=language,
        )
        if list_outcomes and outcome in list_outcomes:
            examples.append(
                {
                    "slug": slug,
                    "source_url_normalized": source_url_normalized,
                    "platform": platform,
                    "outcome": outcome,
                    "language": language,
                    "transcript_warnings": transcript_warnings,
                }
            )
        counts[outcome] = counts.get(outcome, 0) + 1
    result = {"total_pages": len(rows), "by_outcome": counts}
    if list_outcomes:
        result["examples"] = examples
    return result


async def get_meeting_date_format_audit(limit: int = 200) -> dict:
    """Read-only audit answering, in one call, the question BACKLOG.md's
    Google Search Console entry has left open since 2026-08-12: does any
    real production row hold a `MeetingPage.date` that isn't a plain
    "YYYY-MM-DD"? That's what the `uploadDate` "invalid datetime value"
    flag would need to be caused by a stored value, and the entry
    explicitly notes it has never been cross-checked against production.

    Why nothing already answers it: `date` is an unvalidated free string
    the whole way down -- `Optional[str]` on ResolvedMeeting
    (app/platforms/models.py), `Optional[str]` on IngestRequest
    (archive/main.py), a `String(20)` column here -- so no layer would have
    rejected a bad value on the way in. Every *adapter* is structurally
    constrained to emit "YYYY-MM-DD" or None today (each goes through
    strftime("%Y-%m-%d") or an anchored ISO regex), but that says nothing
    about rows written by an older adapter version, or pushed by one of
    the scripts/ ingest paths.

    Buckets every page by shape:
      - `null` -- no date at all (legitimate; emits no uploadDate)
      - `iso_date` -- a clean "YYYY-MM-DD"
      - `parseable_non_iso` -- normalizes to a real date but isn't stored
        bare (e.g. a stored "2026-08-03T00:00:00"); the template's
        iso_date filter now repairs these on render
      - `unparseable` -- the real smoking gun, if any exist

    Returns identifying rows (capped by `limit`) for the last two buckets
    only, so this stays a small response on a table of any size. Reads two
    cheap columns, never TranscriptVersion.segments -- see
    get_transcript_quality_audit()'s own docstring on why that matters
    here. Never writes anything; a human decides what (if anything) to
    backfill.
    """
    async with async_session() as session:
        rows = (await session.execute(select(MeetingPage.slug, MeetingPage.date))).all()

    counts = {
        "null": 0,
        "iso_date": 0,
        "parseable_non_iso": 0,
        "unparseable": 0,
    }
    suspect_rows: list[dict] = []
    for slug, raw in rows:
        if not raw:
            counts["null"] += 1
            continue
        normalized = iso_meeting_date(raw)
        if normalized == raw:
            counts["iso_date"] += 1
            continue
        bucket = "parseable_non_iso" if normalized else "unparseable"
        counts[bucket] += 1
        if len(suspect_rows) < limit:
            suspect_rows.append(
                {
                    "slug": slug,
                    "stored_date": raw,
                    "normalized_date": normalized,
                    "bucket": bucket,
                }
            )

    return {
        "total_pages": len(rows),
        "by_shape": counts,
        "suspect_rows": suspect_rows,
        "suspect_rows_truncated": (counts["parseable_non_iso"] + counts["unparseable"])
        > len(suspect_rows),
    }


async def get_full_jurisdiction_coverage() -> list[dict]:
    """One row per distinct jurisdiction, same population as
    get_jurisdiction_coverage() above, with the full column spec from
    BACKLOG.md's "Coverage page" entry: video-embeds / agenda-embedded /
    instant-transcript-from-source / transcript-from-audio-possible
    (yes/no each), a two-column "detail page" vs "video" provider split
    (see _platform_split()), an outcome bucket (see _classify_page_outcome,
    mirroring app/db/outcomes.py's classify_outcome()), and a last-verified
    date. A jurisdiction with several archived pages gets its yes/no
    columns computed as "true if ANY of its pages has this" (this is a
    "did we ever manage this for this city" roster, not a per-meeting
    one), but its platform-split/outcome/example columns come from
    whichever single page best represents it (lowest _OUTCOME_RANK, i.e.
    the most convincing real example) -- same spirit as
    get_jurisdiction_coverage()'s own has_transcript-preferred example
    pick, just scored on the fuller outcome bucket instead of one bool.

    Reads only the columns each computation actually needs (never
    TranscriptVersion.segments, the heavy JSON column -- see
    MeetingPage.search_corpus's own docstring on why that matters at this
    table's real production scale) via an EXISTS subquery for "a real
    source-provided (source='sourced') transcript exists on ANY version of
    this page" (not just the default one -- a page's default can be
    promoted to a later 'transcribed' version via
    manually_promote_transcript_version() without deleting the original
    sourced one, so checking only the default would wrongly say "no" for
    a page that still has a real sourced transcript sitting non-default),
    plus a plain outerjoin on the default version for the outcome-bucket
    fields (content_hash/transcript_warnings/language), which are always
    about "what does /m/{slug} show by default right now."
    """
    # Aliased + explicitly correlated to MeetingPage only, same reason as
    # _is_empty_page_condition()'s identical pattern above: the outer query
    # below already outerjoins TranscriptVersion (the default version), so
    # without the alias SQLAlchemy auto-correlates that join away too,
    # leaving this subquery with no FROM at all.
    any_sourced_version = aliased(TranscriptVersion)
    has_sourced_transcript = (
        select(any_sourced_version.id)
        .where(
            any_sourced_version.meeting_page_id == MeetingPage.id,
            # Not `== "sourced"`: any non-AI source counts as a real
            # source-provided transcript, so a page whose only version was
            # re-labeled (e.g. "deduped", 2026-08-22) keeps counting here.
            # Same allowlist-to-fallback fix as meeting_page.html's
            # disclaimer branch.
            any_sourced_version.source != "transcribed",
            any_sourced_version.content_hash != _EMPTY_CONTENT_HASH,
        )
        .correlate(MeetingPage)
        .exists()
    )
    async with async_session() as session:
        stmt = (
            select(
                MeetingPage.jurisdiction,
                MeetingPage.slug,
                MeetingPage.title,
                MeetingPage.platform,
                MeetingPage.source_url_normalized,
                MeetingPage.video_url,
                MeetingPage.video_format,
                MeetingPage.agenda_items,
                MeetingPage.updated_at,
                has_sourced_transcript.label("has_sourced_transcript"),
                TranscriptVersion.content_hash,
                TranscriptVersion.transcript_warnings,
                TranscriptVersion.language,
            )
            .outerjoin(
                TranscriptVersion,
                and_(
                    TranscriptVersion.meeting_page_id == MeetingPage.id,
                    TranscriptVersion.is_default.is_(True),
                ),
            )
            .where(MeetingPage.jurisdiction.is_not(None))
        )
        rows = (await session.execute(stmt)).all()

    by_jurisdiction: dict[str, list[dict]] = {}
    for (
        jurisdiction,
        slug,
        title,
        platform,
        source_url_normalized,
        video_url,
        video_format,
        agenda_items,
        updated_at,
        has_sourced,
        content_hash,
        transcript_warnings,
        language,
    ) in rows:
        detail_label, video_label = _platform_split(
            platform, source_url_normalized, video_url
        )
        outcome = _classify_page_outcome(
            video_url=video_url,
            agenda_items=agenda_items,
            default_content_hash=content_hash,
            default_transcript_warnings=transcript_warnings,
            default_transcript_language=language,
        )
        by_jurisdiction.setdefault(jurisdiction, []).append(
            {
                "slug": slug,
                "title": title,
                "video_embeds": video_url is not None,
                "agenda_embedded": bool(agenda_items),
                "instant_transcript": bool(has_sourced),
                # Mirrors app/main.py's own _unreadable_media_message()
                # reasoning: a video_format=="youtube" result is
                # structurally unprobeable by ffprobe (an iframe-embed
                # page, never a real media file), so the on-demand
                # Whisper path can never succeed for it regardless of
                # whether anyone has actually tried yet -- see that
                # function's own docstring for the full trace. "vimeo"
                # (added 2026-08-21, WO-29) is the same shape for the
                # same reason: a player.vimeo.com iframe page, with the
                # real media behind a signed config that 403s every
                # non-browser client. "viebit" (added 2026-08-21, WO-35 --
                # the WO-29 residual BACKLOG.md flagged as "cheap and
                # safe to fix") completes the set: viebit.py stores
                # `video_url` as the platform's own `/embed/vod?v={id}`
                # embed page, deliberately rebuilt as that path on every
                # resolve so the frontend can iframe it (see that
                # adapter's docstring on `video_format="viebit"` and
                # reload-based seeking). The BACKLOG entry wondered
                # whether Viebit's underlying `master.m3u8` might be
                # probeable after all; that question doesn't apply here,
                # because the stored `video_url` is never that stream --
                # it's an HTML page, so ffprobe can't read it regardless
                # of the CDN's Referer check. Every other real
                # `video_format` this app stores (mp4/m3u8/mp3/wav --
                # confirmed by grepping every adapter's `video_format=`
                # assignment) is a genuine fetchable media URL, so this
                # exclusion list is complete as of today.
                #
                # A live ffprobe check per row here would be far too
                # expensive for a full coverage table; this is the same
                # structural approximation the resolver itself already
                # relies on.
                "audio_transcript_possible": video_url is not None
                and video_format not in _IFRAME_EMBED_VIDEO_FORMATS,
                "detail_platform": detail_label,
                "video_platform": video_label,
                "outcome": outcome,
                "updated_at": updated_at,
            }
        )

    result = []
    for jurisdiction in sorted(by_jurisdiction, key=str.casefold):
        pages = by_jurisdiction[jurisdiction]
        best = min(pages, key=lambda p: _OUTCOME_RANK[p["outcome"]])
        last_verified = max(p["updated_at"] for p in pages)
        result.append(
            {
                "jurisdiction": jurisdiction,
                "video_embeds": any(p["video_embeds"] for p in pages),
                "agenda_embedded": any(p["agenda_embedded"] for p in pages),
                "instant_transcript": any(p["instant_transcript"] for p in pages),
                "audio_transcript_possible": any(
                    p["audio_transcript_possible"] for p in pages
                ),
                "detail_platform": best["detail_platform"],
                "video_platform": best["video_platform"],
                "outcome": best["outcome"],
                "outcome_label": _OUTCOME_LABELS[best["outcome"]],
                "last_verified": last_verified,
                "example": {"slug": best["slug"], "title": best["title"]},
                "page_count": len(pages),
            }
        )
    return result


def _jurisdiction_in_state(abbr: str):
    """SQL for "this page's display name ends in state `abbr`" -- the
    plain `, AB` suffix, plus the two shapes a two-province name takes
    (`, AB/SK` and `, AB/SK` seen from the SK side). Always re-checked in
    Python with `state_abbrs_from_jurisdiction()` because SQLite's LIKE
    is case-insensitive."""
    return or_(
        MeetingPage.jurisdiction.like(f"%, {abbr}"),
        MeetingPage.jurisdiction.like(f"%, {abbr}/%"),
        MeetingPage.jurisdiction.like(f"%/{abbr}"),
    )


async def get_state_coverage_index() -> list[dict]:
    """One row per US state or Canadian province/territory with >= 1
    indexable archived meeting, for the /state/{slug} landing pages:
    /coverage's "Browse by state" section and sitemap.xml's per-state
    entries. Excludes platform == "unknown" (generic_fallback) pages --
    state pages are an indexable SEO surface and carry the same trust
    posture as the sitemap (see list_all_page_slugs() below).
    Jurisdictions without a recognized ", ST" suffix (school districts,
    state agencies, non-US/non-Canada) simply don't group into any state
    -- a documented limitation, not a bug. Sorted by name within each of
    two country groups (US first, matching /coverage's existing "Browse
    by state" heading; Canada second under its own "country": "CA" rows)
    -- each row's "country" field ("US"/"CA", from is_canadian_abbr())
    is what lets coverage.html render the two as separate sections
    without a second query."""
    async with async_session() as session:
        stmt = select(MeetingPage.jurisdiction, MeetingPage.updated_at).where(
            MeetingPage.jurisdiction.is_not(None),
            MeetingPage.platform != "unknown",
        )
        rows = (await session.execute(stmt)).all()

    by_state: dict[str, dict] = {}
    for jurisdiction, updated_at in rows:
        # A two-province name (Lloydminster, AB/SK) counts for both.
        for abbr in state_abbrs_from_jurisdiction(jurisdiction):
            entry = by_state.setdefault(
                abbr,
                {"jurisdictions": set(), "page_count": 0, "last_updated": updated_at},
            )
            entry["jurisdictions"].add(jurisdiction)
            entry["page_count"] += 1
            if updated_at > entry["last_updated"]:
                entry["last_updated"] = updated_at

    result = [
        {
            "abbr": abbr,
            "name": US_STATE_ABBR_TO_NAME[abbr],
            "slug": state_slug_from_abbr(abbr),
            "country": "CA" if is_canadian_abbr(abbr) else "US",
            "jurisdiction_count": len(entry["jurisdictions"]),
            "page_count": entry["page_count"],
            "last_updated": entry["last_updated"],
        }
        for abbr, entry in by_state.items()
    ]
    result.sort(key=lambda s: (s["country"] != "US", s["name"]))
    return result


# --- State/hub page highlights, topics and activity -----------------------
#
# How many recent transcribed meetings a state page scans for featured
# snippets and topic counts. Deliberately a *recent* pool rather than the
# whole state: "which subjects are live here right now" is the useful
# question, and an all-time count would be dominated by whichever
# jurisdictions happened to be bulk-ingested first. Also bounds the JSON
# decoded per render -- topic_moments is small per row but 400+ rows of
# it would not be.
STATE_HIGHLIGHT_POOL = 150
STATE_FEATURED_COUNT = 12
# WO-947: Full Context entries shown on /state/{slug}'s "Seen on social
# media" section -- a state pools every government in it, same reasoning
# as STATE_FEATURED_COUNT being 4x HUB_FEATURED_COUNT below, just smaller
# since this section is secondary to the featured cards, not the page's
# lead content.
STATE_CONTEXT_ENTRIES = 6
# "Most active governments" is meaningless for a state with a handful of
# governments (the list would just be the whole state, reordered), so the
# section renders only above this threshold.
# Chips are a way in, not an index: past a dozen they stop being
# scannable and start being another wall of links. The curated list can
# grow past this without the page getting noisier.
MAX_TOPIC_CHIPS = 12
# At most this many featured cards may share a topic, so one busy subject
# can't take over the page (see _build_featured()). Never shrinks the
# set -- skipped cards backfill any slots left over.
MAX_FEATURED_PER_TOPIC = 2
# Distinct topics marked per snippet in the default (no-topic) view.
# Marking every match turned a quote about flock cameras into three
# highlighted "playground"s, burying the word the reader came for.
# One topic marked per snippet in the default (no-topic) view.
#
# Marking every match buried the point: the Darth Vader flock-camera
# quote also matched `libraries-parks` on the word "playground", so it
# rendered with `flock` highlighted twice and `playground` three times.
# A rarity *ratio* guard was tried first and rejected by measurement --
# rarity here is counted over the page's own pool, and in a six-meeting
# hub pool both topics have a count of 1, so no ratio can separate them.
# Marking the single best topic needs no archive-wide count query and is
# what a reader wants anyway: with `?topic=` selected exactly that topic
# is marked, and without one, the rarest/most newsworthy is.
MAX_MARKED_TOPICS = 1
MOST_ACTIVE_MIN_GOVERNMENTS = 8
MOST_ACTIVE_WINDOW_DAYS = 90
MOST_ACTIVE_COUNT = 6
FRESHNESS_WINDOW_DAYS = 7


def format_timestamp_label(seconds: float) -> str:
    """`1:23:45` / `4:07` -- the deep link's target, shown next to a
    snippet so a reader knows they are jumping into a long meeting rather
    than starting it over."""
    total = max(0, int(seconds or 0))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


async def _load_highlights(session, page_ids: Sequence[int]) -> dict[int, dict]:
    """meeting_page_id -> stored highlight row, for the pages given."""
    if not page_ids:
        return {}
    rows = (
        await session.execute(
            select(
                MeetingHighlight.meeting_page_id,
                MeetingHighlight.start_seconds,
                MeetingHighlight.text,
                MeetingHighlight.topics,
                MeetingHighlight.topic_moments,
            ).where(MeetingHighlight.meeting_page_id.in_(list(page_ids)))
        )
    ).all()
    return {
        page_id: {
            "start": start,
            "text": text,
            "topics": topics or [],
            "topic_moments": moments or {},
        }
        for page_id, start, text, topics, moments in rows
    }


def _featured_entry(
    page: dict,
    highlight: dict,
    topic_slug: Optional[str],
    topic_counts: Optional[dict[str, int]] = None,
):
    """One rendered featured-meeting card, or None when this page has
    nothing to show for the requested topic.

    With a topic selected the quote comes from that topic's stored
    moment (so the snippet actually contains the thing the reader
    clicked); with no topic it is the meeting's default highlight, and
    the *rarest* topics in it get marked (see
    `_rank_topics_by_rarity()`)."""
    # An untitled page renders as a card headed "Untitled meeting", which
    # is fine in a dense list but reads as broken as a *featured* card on
    # an indexed page -- and featuring is optional, so decline rather than
    # publish a placeholder. Real case (2026-08-23): nine PrimeGov pages
    # ingested on one bad day carried no title and one reached
    # /state/california as a featured card. Deliberately a render-time
    # guard, not a fix: the underlying rows still want re-resolving (see
    # BACKLOG.md), and this just stops the gap being user-visible while
    # they wait.
    if not (page.get("title") or "").strip():
        return None

    if topic_slug:
        moment = (highlight.get("topic_moments") or {}).get(topic_slug)
        if not moment:
            return None
        start, text, marks = moment["start"], moment["text"], [topic_slug]
    else:
        start, text = highlight["start"], highlight["text"]
        marks = _marks_for(highlight.get("topics") or [], topic_counts)
    return {
        "_page_id": page["id"],
        "slug": page["slug"],
        "title": page["title"],
        "jurisdiction": page["jurisdiction"],
        # Display forms rendered here rather than by Jinja filters, so
        # the shared featured-card partial stays self-contained. It is
        # included by BOTH services (shared_templates/, WO-50), and the
        # resolver's Jinja environment has neither the
        # jurisdiction_display nor the meeting_date_html filter -- a
        # dependency on the host env's filters made the partial 500 the
        # home page while every test still passed. These also survive the
        # JSON hop to the resolver, which a Jinja filter could not.
        #
        # effective_jurisdiction(), not a bare format_jurisdiction_display()
        # of the raw stored string -- a card's jurisdiction must not drift
        # from the same government its own /j/ hub already live-derives
        # text from (see that function's docstring).
        "jurisdiction_display": effective_jurisdiction(
            page.get("gov_id"), page["jurisdiction"]
        ),
        # Contains a <time> element: rendered with |safe, sound because
        # Markup.format() escapes the stored date before interpolating.
        "date_html": str(meeting_date_html(page.get("date"))),
        # Not rendered -- carried so _build_featured()'s body cap can see
        # it without re-reading the pool.
        "meeting_body": page.get("meeting_body"),
        "hub_slug": _hub_identity(page.get("gov_id"), page["jurisdiction"])[1],
        "date": page["date"],
        "start_seconds": start,
        "timestamp_label": format_timestamp_label(start),
        # The whole point of the archive, on the hub page: a link into
        # the exact second being quoted.
        "deep_link": f"/m/{page['slug']}?t={int(start)}",
        "snippet_html": highlight_html(text, marks),
        # The same quote as plain text, for JSON-LD (which must not
        # contain markup) and any non-HTML consumer.
        "snippet_text": display_text(text),
        "topics": marks,
        # Filled in by _attach_thumbnails() once the bulk existence check
        # has run -- never assumed.
        "card_url": None,
    }


def _attach_thumbnails(featured: Sequence[dict], page_ids_with_cards: set) -> None:
    """Point each featured card at its stored frame *at the quoted
    moment* -- the card route takes the same `?t=` the deep link does, so
    the image a reader sees is the one from the second being quoted."""
    for entry in featured:
        if entry["_page_id"] in page_ids_with_cards:
            entry["card_url"] = (
                f"/m/{entry['slug']}/card.jpg?t={int(entry['start_seconds'])}"
            )


def _rank_topics_by_rarity(
    slugs: Sequence[str], topic_counts: Optional[dict[str, int]]
) -> list[str]:
    """Topic slugs ordered rarest-first within this page's own pool.

    Rarity is a decent proxy for newsworthiness: "property taxes" appears
    in 450 archived meetings and "surveillance cameras" in a handful, so
    when one snippet contains both, the surveillance mention is the one a
    reader came for. Ties fall back to TOPICS order so the result is
    deterministic (a stored highlight must render identically on every
    request).
    """
    order = {topic.slug: index for index, topic in enumerate(TOPICS)}
    counts = topic_counts or {}
    return sorted(slugs, key=lambda slug: (counts.get(slug, 0), order.get(slug, 999)))


def _marks_for(
    slugs: Sequence[str], topic_counts: Optional[dict[str, int]]
) -> list[str]:
    """Which topics in a snippet actually get `<mark>`ed.

    Rarest first (see `_rank_topics_by_rarity()`), capped at
    MAX_MARKED_TOPICS -- see that constant for the real case behind the
    cap, and for why a rarity-ratio filter was tried and rejected.

    Note the tiebreak does real work here: within a small pool every
    topic has a count of 1, so ranking falls through to curated TOPICS
    order -- which is roughly newsworthiness-ordered, putting
    `surveillance-cameras` ahead of `libraries-parks`.
    """
    return _rank_topics_by_rarity(slugs, topic_counts)[:MAX_MARKED_TOPICS]


def _build_featured(
    pages: Sequence[dict],
    highlights: dict[int, dict],
    topic_slug: Optional[str],
    limit: int,
    topic_counts: Optional[dict[str, int]] = None,
    max_per_body: Optional[int] = None,
    max_per_jurisdiction: Optional[int] = None,
) -> list[dict]:
    """Featured cards for the newest pages that have a usable highlight.

    Date-ordered, but with **diversity caps**, so one busy subject (or
    one busy committee) cannot take over the page. Real case that
    prompted the topic cap (San Diego's hub, 2026-08-23): six cards, two
    cannabis and two housing, while a public comment delivered *in
    character as Darth Vader* about flock camera surveillance sat in the
    same pool. Recency alone had no way to prefer the interesting one.

    Three caps, and **which ones apply is a property of the surface, not
    a default** -- they answer different questions and the wrong one
    actively hurts:

    - **topic** (`MAX_FEATURED_PER_TOPIC`), always on in the default
      view. Skipped when a topic is explicitly selected, where every card
      is about that topic by construction and capping is self-defeating.
    - **meeting body** (`max_per_body`), for a *jurisdiction hub*. One
      government, many bodies: six City Council cards where the Planning
      Commission and the school board were also available is a worse
      page. Deliberately NOT used on a state page, where a dozen cards
      from a dozen different cities are nearly all "City Council" and
      capping would exclude most of the state to manufacture variety
      that means nothing.
    - **jurisdiction** (`max_per_jurisdiction`), the mirror image: for
      pools spanning many governments (a state page, and the national
      feed) where the risk is six meetings from whichever city was
      bulk-ingested last. Meaningless on a hub, where every card is the
      same government.

    Two passes rather than a sort, so recency still drives the result:
    pass one takes cards not yet at any applicable cap, pass two
    backfills remaining slots from what was skipped, in the original date
    order. That means a cap never *shrinks* the featured set -- a page
    whose meetings genuinely all share one topic (or one body) still
    fills up.

    A card with no topics at all is never constrained by the topic cap:
    it cannot cluster, and excluding it would quietly bias the page
    toward topic-tagged meetings. Same reasoning for a card with no
    recorded meeting body or jurisdiction.
    """
    candidates: list[dict] = []
    for page in pages:
        highlight = highlights.get(page["id"])
        if not highlight:
            continue
        entry = _featured_entry(page, highlight, topic_slug, topic_counts)
        if entry is not None:
            candidates.append(entry)

    used_topic: dict[str, int] = {}
    used_body: dict[str, int] = {}
    used_jurisdiction: dict[str, int] = {}

    def _at_cap(entry: dict) -> bool:
        topics = entry["topics"]
        if (
            not topic_slug
            and topics
            and all(
                used_topic.get(slug, 0) >= MAX_FEATURED_PER_TOPIC for slug in topics
            )
        ):
            return True
        body = (entry.get("meeting_body") or "").strip()
        if max_per_body and body and used_body.get(body, 0) >= max_per_body:
            return True
        jurisdiction = (entry.get("jurisdiction") or "").strip()
        if (
            max_per_jurisdiction
            and jurisdiction
            and used_jurisdiction.get(jurisdiction, 0) >= max_per_jurisdiction
        ):
            return True
        return False

    def _record(entry: dict) -> None:
        for slug in entry["topics"]:
            used_topic[slug] = used_topic.get(slug, 0) + 1
        body = (entry.get("meeting_body") or "").strip()
        if body:
            used_body[body] = used_body.get(body, 0) + 1
        jurisdiction = (entry.get("jurisdiction") or "").strip()
        if jurisdiction:
            used_jurisdiction[jurisdiction] = used_jurisdiction.get(jurisdiction, 0) + 1

    featured: list[dict] = []
    skipped: list[dict] = []
    for entry in candidates:
        if len(featured) >= limit:
            break
        if _at_cap(entry):
            skipped.append(entry)
            continue
        featured.append(entry)
        _record(entry)
    if len(featured) < limit:
        featured.extend(skipped[: limit - len(featured)])
    return featured


def _pool_topic_counts(highlights: dict[int, dict]) -> dict[str, int]:
    """topic slug -> how many meetings in this pool carry a moment for it.
    Shared by the chips (which rank by it) and the featured cards (which
    mark the rarest topics), so the two can never disagree."""
    counts: dict[str, int] = {}
    for highlight in highlights.values():
        for slug in highlight.get("topic_moments") or {}:
            counts[slug] = counts.get(slug, 0) + 1
    return counts


def _topic_chips(highlights: dict[int, dict], active_slug: Optional[str]) -> list[dict]:
    """Curated topics that actually appear in this pool, most-covered
    first, with the meeting count behind each one.

    A topic with no meetings behind it is omitted rather than rendered
    as an empty chip -- a chip that leads to "no results" is worse than
    no chip, both for a reader and for a crawler following it."""
    counts = _pool_topic_counts(highlights)
    chips = []
    for topic in TOPICS:
        count = counts.get(topic.slug, 0)
        if not count:
            continue
        chips.append(
            {
                "slug": topic.slug,
                "label": topic.label,
                "count": count,
                "selected": topic.slug == active_slug,
            }
        )
    chips.sort(key=lambda chip: (-chip["count"], chip["label"]))
    # Pinned topics (archive/topics.py) keep their chip even when they
    # rank below the cutoff -- they are surfaced for being newsworthy,
    # not frequent. "Data centers" and "Flock cameras" are exactly the
    # subjects a reader comes looking for and exactly the ones that lose
    # a pure popularity contest to "property taxes". Still subject to the
    # count > 0 rule above, so a state with none of either shows neither.
    pinned = [chip for chip in chips if TOPICS_BY_SLUG[chip["slug"]].pinned]
    rest = [chip for chip in chips if not TOPICS_BY_SLUG[chip["slug"]].pinned]
    chips = (pinned + rest)[:MAX_TOPIC_CHIPS]
    chips.sort(key=lambda chip: (-chip["count"], chip["label"]))
    # The selected topic always stays visible, even if it ranks below the
    # cut -- otherwise following a ?topic= link lands on a page whose own
    # chip row doesn't show what is currently selected.
    if active_slug and not any(chip["selected"] for chip in chips):
        topic = TOPICS_BY_SLUG[active_slug]
        chips.append(
            {
                "slug": topic.slug,
                "label": topic.label,
                "count": counts.get(active_slug, 0),
                "selected": True,
            }
        )
    return chips


def _group_governments(jurisdictions: Sequence[dict]) -> list[dict]:
    """The flat government list split into sections, empty ones dropped.

    `row["gov_type"]` is the Census-of-Governments type the registry
    assigned and the ingest stored, not a regex guess over the display
    name -- see archive/utils/gov_groups.py for what that replaced and
    the 388 rows the two disagreed on."""
    buckets: dict[str, list[dict]] = {key: [] for key in GROUP_ORDER}
    for row in jurisdictions:
        buckets[group_for_page(row["gov_type"], row.get("jurisdiction"))].append(row)
    return [
        {"key": key, "label": GROUP_LABELS[key], "rows": buckets[key]}
        for key in GROUP_ORDER
        if buckets[key]
    ]


# --- Home page (the resolver renders it; this is the data behind it) ----

# How many recent transcribed meetings the national feed picks from.
# Same size as STATE_HIGHLIGHT_POOL, but the composition is different in
# a way that matters: nationally these are simply the newest meetings
# anywhere, so the pool skews hard toward whichever jurisdiction was
# bulk-ingested most recently.
HOME_HIGHLIGHT_POOL = 150
# Fewer cards than a state page's 12. The home page's job is still the
# lookup box at the top; the feed is evidence that the archive is real
# and browsable, not the page's main event.
HOME_FEATURED_COUNT = 6
# One card per government, nationally. Without it the feed is six
# meetings from whatever city was ingested last week -- which reads as a
# site about one city. This is the cap that matters here; the per-topic
# one alone does not fix it, since a single city's meetings routinely
# span six different topics (measured on hubs, WO-49).
MAX_FEATURED_PER_JURISDICTION = 1


async def get_home_highlights(topic_slug: Optional[str] = None) -> dict:
    """Topic chips, a national recent-moments feed, and the browse-by-
    state list -- everything the resolver's home page renders below the
    lookup box.

    **Bounded in SQL, unlike get_state_page_data().** That function pulls
    every page for one state and filters in Python, which is fine at a
    state's scale and would be a corpus-wide scan here. This joins
    `meeting_highlights` (so every row is featurable by construction) and
    LIMITs, touching no `segments` blob at any point.

    Undated meetings are excluded rather than sorted around: a "recent
    moments" feed cannot honestly place a meeting with no date, and
    dropping them also avoids depending on NULL ordering behaviour that
    differs between Postgres and SQLite.

    Returns a dict even when the archive is empty (empty chips/featured),
    so the caller renders nothing rather than handling a None.
    """
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.jurisdiction,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.date,
                    MeetingPage.meeting_body,
                    MeetingPage.gov_id,
                )
                .join(
                    MeetingHighlight,
                    MeetingHighlight.meeting_page_id == MeetingPage.id,
                )
                .where(
                    MeetingPage.platform != "unknown",
                    MeetingPage.jurisdiction.is_not(None),
                    MeetingPage.date.is_not(None),
                    MeetingPage.date != "",
                    _good_default_transcript_exists(),
                )
                .order_by(MeetingPage.date.desc(), MeetingPage.id.desc())
                .limit(HOME_HIGHLIGHT_POOL)
            )
        ).all()

        pool = [
            {
                "id": page_id,
                "jurisdiction": jurisdiction,
                "slug": slug,
                "title": title,
                "date": date,
                "meeting_body": meeting_body,
                "gov_id": gov_id,
            }
            for page_id, jurisdiction, slug, title, date, meeting_body, gov_id in rows
        ]
        highlights = await _load_highlights(session, [p["id"] for p in pool])
        carded = await pages_with_thumbnails(session, [p["id"] for p in pool])

    active_slug = topic_slug if topic_slug in TOPICS_BY_SLUG else None
    topic_counts = _pool_topic_counts(highlights)
    featured = _build_featured(
        pool,
        highlights,
        active_slug,
        HOME_FEATURED_COUNT,
        topic_counts,
        max_per_jurisdiction=MAX_FEATURED_PER_JURISDICTION,
    )
    # Same "never strand the reader on an empty page" fallback the state
    # and hub pages use: a topic with nothing behind it falls back to the
    # unfiltered feed rather than rendering a heading over nothing.
    if active_slug and not featured:
        featured = _build_featured(
            pool,
            highlights,
            None,
            HOME_FEATURED_COUNT,
            topic_counts,
            max_per_jurisdiction=MAX_FEATURED_PER_JURISDICTION,
        )
        active_slug = None
    _attach_thumbnails(featured, carded)

    return {
        "topic_chips": _topic_chips(highlights, active_slug),
        "active_topic": active_slug,
        "featured": featured,
        # 50-ish rows, not the 574-government list -- and every one is a
        # link to a /state/{slug} page, which is where the indexing
        # problem this whole rebuild addresses actually lives.
        "states": await get_state_coverage_index(),
        # Google indexing test (2026-12-29): plain links to ~50 recent
        # main-body meetings. Empty list when the test is off.
        "recent_meetings": await get_indexing_test_links(),
    }


def _state_scope_condition(abbr: str):
    """Every page belonging to one state or province.

    The anchored ", CA" suffix on the display name, which
    normalize_state_suffix() guarantees at write time, plus the state's
    OWN government by id. That second arm exists because decision D1
    makes the State of California one government whose Senate and
    departments are `meeting_body` rows under it -- so its display name
    is "State of California", with no suffix to anchor on. Found in a
    browser check of the rebuilt page: the new "State government" heading
    could never have held a row without this.
    """
    conditions = [_jurisdiction_in_state(abbr)]
    gov_id = state_gov_id(abbr)
    if gov_id:
        conditions.append(MeetingPage.gov_id == gov_id)
    return or_(*conditions)


async def get_state_page_data(
    abbr: str, topic_slug: Optional[str] = None
) -> Optional[dict]:
    """Everything /state/{slug} renders, or None when the state/province
    has no indexable pages (the route 404s). `abbr` works for either a US
    state or a Canadian province/territory -- US_STATE_ABBR_TO_NAME
    combines both (see jurisdiction_format.py), so no country-specific
    branch is needed here just to resolve a display name; a Canadian
    jurisdiction's own ", AB"-style suffix already carries a "(Canada)"
    display marker wherever it's rendered through the jurisdiction_display
    filter (see format_jurisdiction_display()). Anchored suffix match on
    the stored jurisdiction -- normalize_state_suffix() guarantees the
    canonical ", CA" form at write time, so LIKE '%, CA' can't
    false-positive the way list_pages()'s substring ilike would
    ("Decatur, GA" contains "ca"). Same platform != "unknown" exclusion
    and default-version transcript-badge join as get_jurisdiction_coverage().

    Beyond the coverage table this also returns what the page leads with:
    featured meetings carrying **real transcript snippets** deep-linked
    to the moment quoted, topic chips ranked over the recent pool, the
    most active governments, and a freshness count. `topic_slug` (from
    `?topic=`) swaps the featured set to that subject; an unknown slug is
    treated as no topic by the caller.
    """
    async with async_session() as session:
        stmt = (
            select(
                MeetingPage.id,
                MeetingPage.jurisdiction,
                MeetingPage.slug,
                MeetingPage.title,
                MeetingPage.date,
                MeetingPage.meeting_body,
                MeetingPage.created_at,
                MeetingPage.gov_id,
                MeetingPage.gov_type,
                TranscriptVersion.id,
                TranscriptVersion.transcript_warnings,
            )
            .outerjoin(
                TranscriptVersion,
                and_(
                    TranscriptVersion.meeting_page_id == MeetingPage.id,
                    TranscriptVersion.is_default.is_(True),
                    TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
                ),
            )
            .where(
                _state_scope_condition(abbr),
                MeetingPage.platform != "unknown",
            )
        )
        rows = (await session.execute(stmt)).all()

        pages = []
        for (
            page_id,
            jurisdiction,
            slug,
            title,
            date,
            meeting_body,
            created_at,
            gov_id,
            gov_type,
            version_id,
            warnings,
        ) in rows:
            # LIKE is case-insensitive on SQLite (dev/tests), so re-check
            # the suffix exactly -- keeps dev and prod (case-sensitive
            # Postgres LIKE) behaving identically. A state government is
            # matched by its id instead and skips the suffix check, since
            # "State of California" deliberately has no ", CA" on it.
            if gov_id != state_gov_id(abbr) and (
                abbr not in state_abbrs_from_jurisdiction(jurisdiction)
            ):
                continue
            has_transcript = (
                version_id is not None and _has_real_warning_free_transcript(warnings)
            )
            hub_key, hub_slug_, hub_display, registry_type = _hub_identity(
                gov_id, jurisdiction
            )
            pages.append(
                {
                    "id": page_id,
                    "jurisdiction": jurisdiction,
                    # For recent_pages (the "nothing has a highlight yet"
                    # fallback list): the same gov_id-derived name as the
                    # jurisdictions/most_active tables below (hub_display),
                    # finished with format_jurisdiction_display() the same
                    # way effective_jurisdiction() itself does -- this is
                    # an individual meeting row, not a grouped-by-
                    # government one, so it gets the same " (Canada)"
                    # treatment /m/{slug} and /meetings do rather than the
                    # grouped tables' bare registry name.
                    "jurisdiction_display": format_jurisdiction_display(
                        hub_display or jurisdiction
                    ),
                    "slug": slug,
                    "title": title,
                    "date": date,
                    "meeting_body": meeting_body,
                    "created_at": created_at,
                    "gov_id": gov_id,
                    "gov_type": registry_type or gov_type,
                    "hub_key": hub_key,
                    "hub_slug": hub_slug_,
                    "hub_display": hub_display,
                    "has_transcript": has_transcript,
                }
            )
        if not pages:
            return None

        by_date = sorted(pages, key=lambda p: p["date"] or "", reverse=True)
        # Only transcribed meetings can be featured -- the snippet *is*
        # the feature, so a meeting without one has nothing to show.
        pool = [p for p in by_date if p["has_transcript"]][:STATE_HIGHLIGHT_POOL]
        highlights = await _load_highlights(session, [p["id"] for p in pool])
        carded = await pages_with_thumbnails(session, [p["id"] for p in pool])
        # WO-947 ("Seen on social media"): entries whose meeting is in
        # `pages` -- the exact, already-verified set of pages this state
        # page shows (built above from _state_scope_condition() PLUS the
        # per-row case-check right after it, not the raw SQL condition
        # alone -- see that check's own comment on why SQLite's
        # case-insensitive LIKE needs it). Reusing this final id set,
        # rather than re-deriving a condition from the entry's own stored
        # jurisdiction text, is what STATE_HUB_PAGES.md's "Which pages a
        # hub shows" section asks for (a text match already put unrelated
        # video on four real governments' hubs once). Bare view only,
        # same reasoning as the hub's own gate: `?topic=` is an alternate,
        # untagged cut of the page. Wrapped so a problem here can never
        # take the whole state page down.
        context_entries = []
        if not topic_slug:
            context_entries = await _context_entries_for_page_ids(
                {p["id"] for p in pages},
                limit=STATE_CONTEXT_ENTRIES,
                label=f"state {abbr}",
            )

    # Grouped by GOVERNMENT (`gov_id`), not by the slug of a display
    # string -- WO-99. Each row links to its /j/{slug} hub, and every
    # spelling of one government ("City of Napa, CA" / "Napa, CA",
    # "County of Fresno, CA" / "Fresno County, CA") must be one row
    # pointing at one hub. Grouping by the display slug got most of that
    # right and the county pairs wrong, because both spellings are
    # legitimate display forms of different strings.
    #
    # `jurisdiction` on the row is the registry display name when the
    # page resolved, and the stored string otherwise -- see
    # `_hub_identity()` for the fallbacks.
    by_hub: dict[str, list[dict]] = {}
    for p in pages:
        by_hub.setdefault(p["hub_key"], []).append(p)
    jurisdictions = []
    for hub_key in sorted(
        by_hub,
        key=lambda k: (
            by_hub[k][0]["hub_display"] or by_hub[k][0]["jurisdiction"] or ""
        ).casefold(),
    ):
        examples = by_hub[hub_key]
        # The linked example must belong to *this* government: pick the
        # newest transcribed meeting, falling back to the newest at all.
        ordered = sorted(examples, key=lambda e: e["date"] or "", reverse=True)
        example = next((e for e in ordered if e["has_transcript"]), ordered[0])
        jurisdictions.append(
            {
                "jurisdiction": examples[0]["hub_display"]
                or examples[0]["jurisdiction"],
                "hub_slug": examples[0]["hub_slug"] or None,
                "example": example,
                "page_count": len(examples),
                "gov_type": examples[0]["gov_type"],
            }
        )

    active_slug = topic_slug if topic_slug in TOPICS_BY_SLUG else None
    topic_counts = _pool_topic_counts(highlights)
    featured = _build_featured(
        pool, highlights, active_slug, STATE_FEATURED_COUNT, topic_counts
    )
    # A topic chip is only offered when it has meetings behind it, so an
    # empty featured set here means the pool changed under a cached chip
    # list; fall back to the untopiced set rather than an empty page.
    if active_slug and not featured:
        featured = _build_featured(
            pool, highlights, None, STATE_FEATURED_COUNT, topic_counts
        )
        active_slug = None
    _attach_thumbnails(featured, carded)

    now = datetime.now(timezone.utc)

    def _within(page: dict, days: int) -> bool:
        created = page.get("created_at")
        if created is None:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (now - created) <= timedelta(days=days)

    active_counts: dict[str, int] = {}
    for p in pages:
        if _within(p, MOST_ACTIVE_WINDOW_DAYS):
            slug_key = p["hub_key"]
            active_counts[slug_key] = active_counts.get(slug_key, 0) + 1
    most_active = []
    if len(jurisdictions) >= MOST_ACTIVE_MIN_GOVERNMENTS:
        for slug_key, count in sorted(
            active_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )[:MOST_ACTIVE_COUNT]:
            group = by_hub.get(slug_key)
            if not group or not group[0]["hub_slug"]:
                continue
            most_active.append(
                {
                    "hub_slug": group[0]["hub_slug"],
                    "jurisdiction": group[0]["hub_display"] or group[0]["jurisdiction"],
                    "recent_count": count,
                    "total_count": len(group),
                }
            )

    return {
        "abbr": abbr,
        "name": US_STATE_ABBR_TO_NAME[abbr],
        "jurisdictions": jurisdictions,
        "government_groups": _group_governments(jurisdictions),
        "recent_pages": by_date[:25],
        "featured": featured,
        "topic_chips": _topic_chips(highlights, active_slug),
        "active_topic": active_slug,
        "active_topic_label": (
            TOPICS_BY_SLUG[active_slug].label if active_slug else None
        ),
        "most_active": most_active,
        "most_active_days": MOST_ACTIVE_WINDOW_DAYS,
        "recently_added_count": sum(
            1 for p in pages if _within(p, FRESHNESS_WINDOW_DAYS)
        ),
        "freshness_days": FRESHNESS_WINDOW_DAYS,
        "transcript_count": sum(1 for p in pages if p["has_transcript"]),
        # Biggest governments by meeting count, for the meta description:
        # "San Diego, Napa and Long Beach" is what people actually search,
        # and a description naming them beats one that names none. The
        # ", CA" suffix is stripped because the description already says
        # "California" -- repeating it three more times reads as machine
        # output and burns characters Google may truncate.
        "top_jurisdictions": [
            format_jurisdiction_display(j["jurisdiction"]).rsplit(",", 1)[0].strip()
            for j in sorted(jurisdictions, key=lambda j: -j["page_count"])[:3]
        ],
        "total_pages": len(pages),
        "jurisdiction_count": len(jurisdictions),
        # WO-947. Always present (possibly []) -- see the comment where
        # it's built, above, for the membership rule and why it's
        # bare-view-only.
        "context_entries": context_entries,
    }


# --- /state/all-50 (national hub, 50 US states only) ----------------------
#
# The counterpart to /coverage's flat, unpartitioned "receipts" table
# (get_jurisdiction_coverage() above, which must stay alphabetical and
# unfiltered by design -- see CLAUDE.md). This one groups by government
# type and counts only the 50 US states: no DC, no Canada, no territories
# -- a deliberately narrower scope than "every jurisdiction" for a first
# cut (broader "all jurisdictions"/"all states + territories" pages are
# later work).
#
# Deliberately NOT get_state_page_data() with its per-state WHERE simply
# dropped: that function's own sibling get_home_highlights() already
# documents why an unfiltered version of it would be a corpus-wide scan
# (it pulls every matching MeetingPage row into Python, fine at one
# state's scale, not at national scale). The pieces below are each
# bounded in SQL instead.

ALL50_HIGHLIGHT_POOL = HOME_HIGHLIGHT_POOL
ALL50_FEATURED_COUNT = STATE_FEATURED_COUNT


def _us50_jurisdiction_condition():
    """OR'd anchored-suffix LIKE across the 50 US states -- same idiom
    get_state_page_data() uses for one state's ", XX" suffix, just
    unioned. Anchoring on the suffix (not a substring match on a state
    *name*) avoids the same false-positive risk get_state_page_data()'s
    own docstring warns about for a bare 2-letter abbreviation."""
    return or_(
        *(MeetingPage.jurisdiction.like(f"%, {abbr}") for abbr in US_50_STATE_ABBRS)
    )


async def get_national_government_list() -> list[dict]:
    """Government list for /state/all-50: the same lightweight query
    shape as get_jurisdiction_coverage() above (jurisdiction/slug/title/
    transcript-flag only, no highlights/thumbnails -- already proven at
    full-corpus scale on /coverage today), not get_state_page_data()'s
    heavy per-row pipeline. Extends the select with meeting_body so
    classify_government() can bucket results the way get_state_page_data()
    does for one state.

    Scoped to the 50 US states, and to platform != "unknown" --
    get_state_page_data()'s indexable-page bar, stricter than
    get_jurisdiction_coverage()'s deliberate inclusion of unknown-platform
    rows (this feeds a "browse casually" list, not the receipts table).

    Grouped by `gov_id`, same as get_state_page_data(), so every spelling
    of one government collapses into one row and the result feeds
    straight into _group_governments() unchanged.
    """
    async with async_session() as session:
        stmt = (
            select(
                MeetingPage.jurisdiction,
                MeetingPage.slug,
                MeetingPage.title,
                MeetingPage.meeting_body,
                MeetingPage.gov_id,
                MeetingPage.gov_type,
                TranscriptVersion.id,
                TranscriptVersion.transcript_warnings,
            )
            .outerjoin(
                TranscriptVersion,
                and_(
                    TranscriptVersion.meeting_page_id == MeetingPage.id,
                    TranscriptVersion.is_default.is_(True),
                    TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
                ),
            )
            .where(
                MeetingPage.jurisdiction.is_not(None),
                MeetingPage.platform != "unknown",
                _us50_jurisdiction_condition(),
            )
        )
        rows = (await session.execute(stmt)).all()

    by_hub: dict[str, list[dict]] = {}
    for (
        jurisdiction,
        slug,
        title,
        meeting_body,
        gov_id,
        gov_type,
        version_id,
        warnings,
    ) in rows:
        # Same SQLite case-insensitive-LIKE re-check get_state_page_data()
        # does for its own single-abbr suffix match.
        if state_abbr_from_jurisdiction(jurisdiction) not in US_50_STATE_ABBRS:
            continue
        has_transcript = version_id is not None and _has_real_warning_free_transcript(
            warnings
        )
        hub_key, hub_slug_, hub_display, registry_type = _hub_identity(
            gov_id, jurisdiction
        )
        by_hub.setdefault(hub_key, []).append(
            {
                "jurisdiction": hub_display or jurisdiction,
                "slug": slug,
                "title": title,
                "meeting_body": meeting_body,
                "hub_slug": hub_slug_,
                "gov_type": registry_type or gov_type,
                "has_transcript": has_transcript,
            }
        )

    result = []
    for hub_key in sorted(
        by_hub, key=lambda k: by_hub[k][0]["jurisdiction"].casefold()
    ):
        examples = by_hub[hub_key]
        example = next((e for e in examples if e["has_transcript"]), examples[0])
        result.append(
            {
                "jurisdiction": examples[0]["jurisdiction"],
                "hub_slug": examples[0]["hub_slug"] or None,
                "example": example,
                "page_count": len(examples),
                "gov_type": examples[0]["gov_type"],
            }
        )
    return result


async def get_all50_page_data(topic_slug: Optional[str] = None) -> dict:
    """The bounded, 50-US-states-only equivalent of get_state_page_data().
    Three separately-bounded pieces, not one unbounded per-row fetch:

    1. **Featured feed** -- same shape as get_home_highlights() (join
       MeetingHighlight, ORDER BY date DESC LIMIT), scoped to the 50
       states. Topic chips fall out of this same bounded pool for free,
       via the existing _pool_topic_counts()/_topic_chips().
    2. **Recent-activity window** (freshness count + most-active ranking)
       -- the piece that would otherwise force an unbounded per-row scan.
       Bounded by MOST_ACTIVE_WINDOW_DAYS (the wider of the two existing
       windows): "how much has been archived in the last 90 days,
       nationally" is a real, small bound, unlike "everything ever
       archived". most_active groups by jurisdiction_hub_slug() in
       Python, same correctness as the per-state version, just applied to
       this pre-bounded window instead of the whole corpus.
    3. **Government list** -- get_national_government_list() +
       _group_governments(), no per-row highlight/thumbnail work.

    `recent_pages` (the state page's "nothing has a highlight yet"
    fallback) needs its own query, run only when `featured` actually ends
    up empty -- it can't be derived from the highlight pool above, since
    that pool is exactly what's missing in the case this fallback exists
    to cover (a page with no MeetingHighlight row yet doesn't pass the
    pool's own join). A small `LIMIT 25` query, no MeetingHighlight join,
    kept out of the common case entirely.
    """
    async with async_session() as session:
        highlight_rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.jurisdiction,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.date,
                    MeetingPage.meeting_body,
                    MeetingPage.gov_id,
                )
                .join(
                    MeetingHighlight,
                    MeetingHighlight.meeting_page_id == MeetingPage.id,
                )
                .where(
                    MeetingPage.platform != "unknown",
                    MeetingPage.jurisdiction.is_not(None),
                    MeetingPage.date.is_not(None),
                    MeetingPage.date != "",
                    _us50_jurisdiction_condition(),
                    _good_default_transcript_exists(),
                )
                .order_by(MeetingPage.date.desc(), MeetingPage.id.desc())
                .limit(ALL50_HIGHLIGHT_POOL)
            )
        ).all()
        pool = [
            {
                "id": page_id,
                "jurisdiction": jurisdiction,
                "slug": slug,
                "title": title,
                "date": date,
                "meeting_body": meeting_body,
                "gov_id": gov_id,
            }
            for page_id, jurisdiction, slug, title, date, meeting_body, gov_id in highlight_rows
            if state_abbr_from_jurisdiction(jurisdiction) in US_50_STATE_ABBRS
        ]
        highlights = await _load_highlights(session, [p["id"] for p in pool])
        carded = await pages_with_thumbnails(session, [p["id"] for p in pool])

        window_cutoff = datetime.now(timezone.utc) - timedelta(
            days=MOST_ACTIVE_WINDOW_DAYS
        )
        recent_rows = (
            await session.execute(
                select(
                    MeetingPage.jurisdiction,
                    MeetingPage.gov_id,
                    MeetingPage.created_at,
                ).where(
                    MeetingPage.jurisdiction.is_not(None),
                    MeetingPage.platform != "unknown",
                    MeetingPage.created_at.is_not(None),
                    MeetingPage.created_at >= window_cutoff,
                    _us50_jurisdiction_condition(),
                )
            )
        ).all()

        transcript_count = (
            await session.execute(
                select(func.count())
                .select_from(MeetingPage)
                .where(
                    MeetingPage.jurisdiction.is_not(None),
                    MeetingPage.platform != "unknown",
                    _us50_jurisdiction_condition(),
                    _good_default_transcript_exists(),
                )
            )
        ).scalar_one()

        active_slug = topic_slug if topic_slug in TOPICS_BY_SLUG else None
        topic_counts = _pool_topic_counts(highlights)
        featured = _build_featured(
            pool,
            highlights,
            active_slug,
            ALL50_FEATURED_COUNT,
            topic_counts,
            max_per_jurisdiction=MAX_FEATURED_PER_JURISDICTION,
        )
        if active_slug and not featured:
            featured = _build_featured(
                pool,
                highlights,
                None,
                ALL50_FEATURED_COUNT,
                topic_counts,
                max_per_jurisdiction=MAX_FEATURED_PER_JURISDICTION,
            )
            active_slug = None
        _attach_thumbnails(featured, carded)

        recent_pages: list[dict] = []
        if not featured:
            fallback_rows = (
                await session.execute(
                    select(
                        MeetingPage.jurisdiction,
                        MeetingPage.slug,
                        MeetingPage.title,
                        MeetingPage.date,
                        MeetingPage.gov_id,
                        TranscriptVersion.id,
                        TranscriptVersion.transcript_warnings,
                    )
                    .outerjoin(
                        TranscriptVersion,
                        and_(
                            TranscriptVersion.meeting_page_id == MeetingPage.id,
                            TranscriptVersion.is_default.is_(True),
                            TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
                        ),
                    )
                    .where(
                        MeetingPage.platform != "unknown",
                        MeetingPage.jurisdiction.is_not(None),
                        MeetingPage.date.is_not(None),
                        MeetingPage.date != "",
                        _us50_jurisdiction_condition(),
                    )
                    .order_by(MeetingPage.date.desc())
                    .limit(25)
                )
            ).all()
            recent_pages = [
                {
                    "jurisdiction": jurisdiction,
                    "jurisdiction_display": effective_jurisdiction(
                        gov_id, jurisdiction
                    ),
                    "slug": slug,
                    "title": title,
                    "date": date,
                    "has_transcript": version_id is not None
                    and _has_real_warning_free_transcript(warnings),
                }
                for jurisdiction, slug, title, date, gov_id, version_id, warnings in fallback_rows
                if state_abbr_from_jurisdiction(jurisdiction) in US_50_STATE_ABBRS
            ]

    now = datetime.now(timezone.utc)

    def _within(created_at, days: int) -> bool:
        if created_at is None:
            return False
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return (now - created_at) <= timedelta(days=days)

    recently_added_count = sum(
        1
        for _, _, created_at in recent_rows
        if _within(created_at, FRESHNESS_WINDOW_DAYS)
    )
    active_counts: dict[str, int] = {}
    hub_examples: dict[str, tuple] = {}
    for jurisdiction, gov_id, created_at in recent_rows:
        if not _within(created_at, MOST_ACTIVE_WINDOW_DAYS):
            continue
        _key, hub_slug_, hub_display, _type = _hub_identity(gov_id, jurisdiction)
        if not hub_slug_:
            continue
        active_counts[hub_slug_] = active_counts.get(hub_slug_, 0) + 1
        hub_examples.setdefault(hub_slug_, hub_display or jurisdiction)

    jurisdictions = await get_national_government_list()
    total_by_hub = {
        j["hub_slug"]: j["page_count"] for j in jurisdictions if j["hub_slug"]
    }

    most_active = []
    if len(jurisdictions) >= MOST_ACTIVE_MIN_GOVERNMENTS:
        for slug_key, count in sorted(
            active_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )[:MOST_ACTIVE_COUNT]:
            most_active.append(
                {
                    "hub_slug": slug_key,
                    "jurisdiction": hub_examples[slug_key],
                    "recent_count": count,
                    "total_count": total_by_hub.get(slug_key, count),
                }
            )

    return {
        "jurisdictions": jurisdictions,
        "government_groups": _group_governments(jurisdictions),
        "recent_pages": recent_pages,
        "featured": featured,
        "topic_chips": _topic_chips(highlights, active_slug),
        "active_topic": active_slug,
        "active_topic_label": (
            TOPICS_BY_SLUG[active_slug].label if active_slug else None
        ),
        "most_active": most_active,
        "most_active_days": MOST_ACTIVE_WINDOW_DAYS,
        "recently_added_count": recently_added_count,
        "freshness_days": FRESHNESS_WINDOW_DAYS,
        "transcript_count": transcript_count,
        "top_jurisdictions": [
            format_jurisdiction_display(j["jurisdiction"]).rsplit(",", 1)[0].strip()
            for j in sorted(jurisdictions, key=lambda j: -j["page_count"])[:3]
        ],
        "total_pages": sum(j["page_count"] for j in jurisdictions),
        "jurisdiction_count": len(jurisdictions),
    }


# --- Jurisdiction search (lightweight, /api/jurisdictions) ----------------

_JURISDICTION_SEARCH_MIN_LENGTH = 2
_JURISDICTION_SEARCH_ROW_LIMIT = 200
_JURISDICTION_SEARCH_MAX_RESULTS = 25


async def _top_jurisdictions_in_state(abbr: str, limit: int) -> list[tuple[str, str]]:
    """Real governments in one US state or Canadian province, grouped by
    hub and ranked by how many archived meetings each has -- the "most
    popular" list /coverage's search box shows under a state/province
    name match. Bounded at state scale (one anchored-suffix fetch, same
    as get_state_page_data()'s own per-state query, already proven fine
    at that scale), not a corpus-wide scan."""
    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.jurisdiction, MeetingPage.gov_id).where(
                    MeetingPage.jurisdiction.is_not(None),
                    _jurisdiction_in_state(abbr),
                )
            )
        ).all()
    counts: dict[str, int] = {}
    examples: dict[str, str] = {}
    for jurisdiction, gov_id in rows:
        # Same SQLite case-insensitive-LIKE re-check as elsewhere.
        if abbr not in state_abbrs_from_jurisdiction(jurisdiction):
            continue
        _key, hub_slug, hub_display, _type = _hub_identity(gov_id, jurisdiction)
        if not hub_slug:
            continue
        counts[hub_slug] = counts.get(hub_slug, 0) + 1
        examples.setdefault(hub_slug, hub_display or jurisdiction)
    capped_limit = min(max(limit, 1), _JURISDICTION_SEARCH_MAX_RESULTS)
    top = sorted(counts.items(), key=lambda kv: (-kv[1], examples[kv[0]].casefold()))[
        :capped_limit
    ]
    return [(examples[hub_slug], hub_slug) for hub_slug, _ in top]


async def search_jurisdictions(q: str, limit: int = 10) -> list[dict]:
    """Bounded jurisdiction-name lookup for /coverage's search box
    (GET /api/jurisdictions?q=). No existing precedent anywhere in this
    codebase for a jurisdiction autocomplete endpoint.

    A term that's exactly a recognized US state or Canadian province/
    territory name or abbreviation (`match_us_state_or_province()`) gets
    special-cased: typing "California" returns a `kind: "state"` entry
    linking to `/state/california`, followed by that state's
    most-covered governments (`_top_jurisdictions_in_state()`) -- a plain
    substring match against jurisdiction *names* would mostly miss this,
    since stored jurisdictions hold the abbreviation, not the full state
    name (see `jurisdiction_search_terms()`'s own docstring on the same
    gap for /meetings' filter).

    Otherwise: reuses `jurisdiction_search_terms()`'s state-name-expansion
    plus the exact ILIKE-substring idiom `list_pages()` already uses for
    its own jurisdiction filter. No anchored-suffix guard is needed the
    way `get_state_page_data()` needs one for a 2-letter abbreviation
    match -- this is free-text substring search against a full
    jurisdiction name, the same shape `list_pages()` already ships
    without that guard. Grouped by `jurisdiction_hub_slug()` so a match
    returns one row per real government with a working `/j/{slug}` link.
    SQL-`LIMIT`-capped on the raw row fetch first (a live-typed box must
    never risk scanning/returning the full jurisdiction roster), then
    capped again on the grouped/deduped result at `limit` (itself capped
    server-side regardless of what a caller requests).
    """
    q = (q or "").strip()
    if len(q) < _JURISDICTION_SEARCH_MIN_LENGTH:
        return []

    state_abbr = match_us_state_or_province(q)
    if state_abbr:
        results: list[dict] = [
            {
                "kind": "state",
                "label": US_STATE_ABBR_TO_NAME[state_abbr],
                "link": f"/state/{state_slug_from_abbr(state_abbr)}",
            }
        ]
        results.extend(
            {"kind": "jurisdiction", "label": jurisdiction, "link": f"/j/{hub_slug}"}
            for jurisdiction, hub_slug in await _top_jurisdictions_in_state(
                state_abbr, limit
            )
        )
        return results

    terms = jurisdiction_search_terms(q)
    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.jurisdiction, MeetingPage.gov_id)
                .where(
                    MeetingPage.jurisdiction.is_not(None),
                    or_(*(MeetingPage.jurisdiction.ilike(f"%{t}%") for t in terms)),
                )
                .distinct()
                .limit(_JURISDICTION_SEARCH_ROW_LIMIT)
            )
        ).all()

    seen: dict[str, str] = {}
    for jurisdiction, gov_id in rows:
        _key, hub_slug, hub_display, _type = _hub_identity(gov_id, jurisdiction)
        if not hub_slug or hub_slug in seen:
            continue
        seen[hub_slug] = hub_display or jurisdiction

    capped_limit = min(max(limit, 1), _JURISDICTION_SEARCH_MAX_RESULTS)
    return [
        {"kind": "jurisdiction", "label": jurisdiction, "link": f"/j/{hub_slug}"}
        for hub_slug, jurisdiction in sorted(
            seen.items(), key=lambda kv: kv[1].casefold()
        )[:capped_limit]
    ]


# --- Jurisdiction hub pages: /j/{slug} -----------------------------------
#
# One landing page per government ("Napa, CA -- public meeting video &
# transcripts"), grouped by jurisdiction_hub_slug() (the display form's
# slug, so raw-string variants of one government consolidate) rather than
# by the raw stored string. Built 2026-08-17 on top of the state pages;
# same posture as those and the sitemap: platform == "unknown" and empty
# pages are excluded throughout.
#
# The archive is wide and shallow (measured 2026-08-17 from the live
# /state/* tables: 574 stateful jurisdictions, 439 with exactly ONE
# meeting, 110 with two, 25 with three+, two with 10+ -- San Diego 42,
# Napa 24). A one-meeting "hub" is a near-duplicate of that meeting's own
# page, i.e. thin/doorway content to a crawler. So every hub *renders*
# (useful navigation, and every /m/* page links to its hub) but only hubs
# with >= JURISDICTION_HUB_MIN_INDEXABLE meetings are indexable (no
# noindex) and listed in sitemap.xml. Evaluated live per request, so a
# singleton hub becomes indexable by itself the moment a second meeting
# lands -- the bulk-ingest scripts add depth over time and this tracks
# it with no code change. One dial; 3 is the conservative alternative.
#
# WO-1003: OR at least one published Full Context entry. A Full Context
# entry is unique, hand-written text about that government -- exactly
# what separates a thin templated hub from a page worth indexing
# (STATE_HUB_PAGES.md §1's diagnosis of what Google was actually
# declining). A hub with one meeting and a real entry is no longer a
# near-duplicate of that meeting's own page; it has its own content. See
# get_jurisdiction_hub_data() and list_indexable_hub_entries() below for
# where the OR is applied -- one place for the page's own noindex verdict,
# one for the sitemap's list, both reusing _hub_page_condition()'s exact
# membership rule rather than any text match.
JURISDICTION_HUB_MIN_INDEXABLE = 2

# Fewer featured cards than a state page: a hub is one government, so
# after a handful of snippets the reader is better served by the full
# meeting list directly below them.
HUB_FEATURED_COUNT = 6
# WO-947: Full Context entries shown on /j/{slug}'s "Seen on social
# media" section. Smaller than STATE_CONTEXT_ENTRIES for the same reason
# HUB_FEATURED_COUNT is smaller than STATE_FEATURED_COUNT -- one
# government has fewer entries to choose from than a whole state, and
# this section is secondary to the page's own featured cards and meeting
# list, not the lead content.
HUB_CONTEXT_ENTRIES = 3
# WO-1002: Full Context entries shown on /m/{slug} itself -- "this moment
# was clipped on social media" (BACKLOG.md). Smaller than HUB_CONTEXT_
# ENTRIES: a hub pools every meeting a government has ever had, but this
# section only ever has entries citing ONE specific meeting, so there is
# rarely more than a handful to show at all.
MEETING_CONTEXT_ENTRIES = 5
# At most this many featured cards on a hub may come from the same
# meeting body. A hub is one government, so its cards routinely all read
# "City Council" while the Planning Commission, the school board and the
# transit authority sit unshown in the same pool -- and a reader looking
# for the body that actually decides their issue has no way in. Two, not
# one: a council genuinely does meet most often, and forcing a single
# card would misrepresent the hub as much as six would.
#
# Hub-only on purpose -- see _build_featured()'s docstring. On a state
# page a dozen cards from a dozen cities are nearly all "City Council",
# where the same cap would exclude most of the state to manufacture
# variety that means nothing.
MAX_FEATURED_PER_BODY = 2


def _hub_base_conditions():
    return (
        MeetingPage.jurisdiction.is_not(None),
        MeetingPage.platform != "unknown",
        ~_is_empty_page_condition(),
    )


def live_hub_slug(gov_id: Optional[str], jurisdiction: Optional[str]) -> Optional[str]:
    """The slug this government's hub would be COMPUTED as right now --
    the registry's current display name for a `gov_id` it knows, else the
    page's own cleaned jurisdiction text.

    This is what `_hub_identity()` used to return unconditionally, and it
    is still the answer for a government with no stored row. Split out as
    its own function (WO-256) because it is now also what every *writer*
    stores: `hub_slugs.record_government()` takes this value, so the
    frozen slug is by definition "whatever the live computation said at
    freeze time" -- which is what makes the cutover change zero URLs.
    """
    gov = registry_governments().get(gov_id) if hub_slugs._usable(gov_id) else None
    if gov:
        return gov_hub_slug(gov)
    return jurisdiction_hub_slug(jurisdiction)


def _hub_identity(gov_id: Optional[str], jurisdiction: Optional[str]) -> tuple:
    """(key, slug, display, gov_type) for one page's hub.

    **The slug is the government's STORED one whenever it has been frozen**
    (WO-256, `docs/investigations/hub_architecture_audit.md` §4): a
    `gov_id` lookup against `hub_slugs`, never a recomputation from the
    page's text or the government's current name. A rename, a Census
    correction, an override or a backfill can still change *which*
    government a page belongs to; it can no longer move the URL of the hub
    that government already has. `archive/db/hub_slugs.py` holds the read
    path (a process-level cache, because this function is sync) and the
    7-day/2-page gate that decides when a slug stops being provisional.

    Everything below is what happens for a government with no frozen row
    -- every government before `scripts/freeze_hub_slugs.py` has run, and
    every brand-new one since. Three cases, and the fallbacks matter as
    much as the happy path because a hub has to keep working for every
    page in the archive, not only the resolved ones:

    1. **A `gov_id` with a registry row** -- the normal case after the
       backfill. The key is the id, and the slug and display name are
       *generated from the registry row*, which is the entire point: it
       is what makes "County of Fresno, CA" and "Fresno County, CA" one
       hub instead of two, and what stops a re-ingest with a slightly
       different spelling forking a hub in half.
    2. **A `gov_id` with no registry row** -- a freshly-minted `rtr:` id
       for a government that has not been through a scoring run yet, so
       `governments.csv` does not carry it. Still keyed on the id (two
       such pages are still one government), with the slug and name
       falling back to the stored string, which for a minted row IS the
       cleaned name.
    3. **No `gov_id`** -- a page the resolver declined to key, or one
       not yet backfilled. Falls back to exactly today's behaviour,
       `jurisdiction_hub_slug()` over the display form, so nothing goes
       missing during a partial backfill and an unresolvable page still
       has a hub to belong to.
    """
    # `rtr:unknown:<host>` has a registry row (the scoring snapshot writes
    # one per host it saw) whose display form is "Unidentified government
    # (host)". Rendering that was the one placeholder a reader ever saw
    # -- on 289 live pages by 2026-09-09 -- and it linked to a `/j/` hub
    # that `_hub_base_conditions()` never builds (a blank page stores an
    # empty `jurisdiction`), so the link 404'd. Two code paths disagreed
    # about the same page; this is the one that gave way. A blank page
    # now falls through to case 3: no government shown, no hub link,
    # exactly like a page with no id at all.
    known = bool(gov_id) and not gov_id.startswith("rtr:unknown:")
    # The frozen slug wins over both cases below, and over nothing else:
    # the DISPLAY name still comes from the registry (so a rename still
    # shows up in the page's text, which is the whole point of separating
    # the name from the URL).
    frozen = hub_slugs.frozen_hub_slug(gov_id) if known else None
    gov = registry_governments().get(gov_id) if known else None
    if gov:
        return (
            gov.gov_id,
            frozen or gov_hub_slug(gov),
            gov_display_name(gov),
            gov.gov_type,
        )
    slug = frozen or jurisdiction_hub_slug(jurisdiction)
    display = format_jurisdiction_display(jurisdiction)
    return (gov_id or slug or ""), slug, display, None


def hub_slug_for_page(
    gov_id: Optional[str],
    jurisdiction: Optional[str],
    source_url: Optional[str] = None,
):
    """The `/j/{slug}` a single page belongs to -- the public shape of
    `_hub_identity()`, for archive/main.py's meeting-page render. The slug
    half of `hub_link_for_page()`."""
    return hub_link_for_page(gov_id, jurisdiction, source_url)[0]


def hub_link_for_page(
    gov_id: Optional[str],
    jurisdiction: Optional[str],
    source_url: Optional[str] = None,
) -> tuple:
    """(slug, adopting hub's display name or None) for one page's
    "More {Jurisdiction} meetings" link. The display name is set only when
    the page was adopted by host, so a page with no text of its own can
    still name the hub it links to.

    For an un-keyed page (no `gov_id`, or the `rtr:unknown:` placeholder)
    pass its `source_url` too, so the link follows the same host rule
    `_hub_groups()` uses to decide whether the page is on a hub at all
    (WO-256 part 2's two leftover asymmetries, backlog triage 2026-10-16):

      * a page adopted onto a government's hub by shared host links to
        that hub, even with no jurisdiction text of its own;
      * a page NOT adopted, whose own text lands on a hub a real
        government owns, links nowhere -- that hub does not list it.

    No query: it reads the membership `_hub_groups()` last cached in
    `hub_slugs`. When that cache is cold, it decides exactly as before.
    """
    slug = _hub_identity(gov_id, jurisdiction)[1]
    if hub_slugs._usable(gov_id) or not source_url:
        return slug, None
    membership = hub_slugs.unkeyed_membership()
    if membership is None:
        return slug, None
    adopted_hosts, government_slugs = membership
    host = (urlparse(source_url).netloc or "").lower().split(":")[0]
    if host in adopted_hosts:
        return adopted_hosts[host]
    if slug and slug in government_slugs:
        return None, None
    return slug, None


def effective_jurisdiction(
    gov_id: Optional[str], jurisdiction: Optional[str]
) -> Optional[str]:
    """The DISPLAY text for one page's jurisdiction -- the non-hub
    counterpart of `hub_slug_for_page()` above, sharing `_hub_identity()`'s
    exact three-case rule (see that function's docstring) so a page's own
    displayed jurisdiction can never drift from the identity its `/j/` hub
    already live-derives text from.

    Real bug this closes: a `MeetingPage.jurisdiction` TEXT column read
    and shown directly wherever a page's raw stored string predates (or
    was written before) some now-fixed convention -- e.g. two
    `manual_override` pages for Kansas City (`gov_id=us:place:2938000`)
    stored as bare "Kansas City" because they were overridden before the
    override endpoint always wrote the full `display_name()`. A
    `manual_override`d row is not a special case here: the override
    endpoint's job is fixing which government a page is assigned to, not
    freezing whatever display text happened to get written at override
    time -- re-running the override (or fixing `governments.csv`) is the
    way to change the wording later, same as any other tier.

    Finished with format_jurisdiction_display() rather than returning
    `_hub_identity()`'s display form as-is: that function's own case 1
    (a real registry row) returns gov_display_name(gov) verbatim, which
    carries no " (Canada)" marker -- fine for a `/j/` hub title, which
    has never shown one, but a regression for a single page display like
    /m/{slug}, which always has (real test:
    test_meeting_page_links_canadian_province_page). Idempotent on
    case 2/3's output, which already went through the same function
    inside `_hub_identity()`.
    """
    return format_jurisdiction_display(_hub_identity(gov_id, jurisdiction)[2])


def effective_state_abbr(
    gov_id: Optional[str], jurisdiction: Optional[str]
) -> Optional[str]:
    """The state/province abbreviation for a page's jurisdiction -- the
    "More {State} meetings" link's counterpart to effective_jurisdiction()
    above, and not just `state_abbr_from_jurisdiction(effective_jurisdiction(
    ...))`: that display text ends in " (Canada)" for a Canadian
    government (see effective_jurisdiction()'s own docstring), which
    state_abbr_from_jurisdiction() -- an exact-suffix match -- would
    then fail to parse. Reading `gov.state` directly off the registry row
    when one exists sidesteps that round-trip entirely, and is exactly
    the value effective_jurisdiction()'s own case 1 built its suffix
    from in the first place. Falls back to parsing the raw stored string
    the same way `state_abbr_from_jurisdiction()` always has, for the
    same two cases effective_jurisdiction() falls back for.
    """
    gov = registry_governments().get(gov_id) if gov_id else None
    if gov and gov.state:
        # A two-province registry state ("AB/SK") yields its first code
        # here, like state_abbr_from_jurisdiction() does for the display
        # form -- the meeting page has one "More ... meetings" link.
        return gov.state.upper().split("/")[0]
    return state_abbr_from_jurisdiction(jurisdiction)


async def _hub_groups(session, *, bypass_cache: bool = False) -> dict[str, dict]:
    """slug -> {key, display, gov_ids, jurisdictions: [raw strings],
    page_count, last_updated, state_abbr, gov_type}, from one GROUP BY
    over indexable, non-empty pages.

    Grouped by `gov_id` (WO-99), not by the slug of a display string.

    **Cached, single-flight, WO-1083.** This function's own "a few
    hundred rows -- cheap enough to run per request (no cache, so nothing
    can go stale)" claim was true when it was written and stale by
    2026-09-26, when a crawler burst against `/j/*-ut` hub pages ran this
    GROUP BY dozens of times a second, exhausted the Postgres connection
    pool (5 + 2 overflow per worker), and took the whole Archive down --
    every route failed with `QueuePool ... timeout 30.00`, not just `/j/`.
    The result is now cached process-wide for `HUB_GROUPS_CACHE_TTL_SECONDS`
    (default 60, same TTL `hub_slugs.py`'s frozen-slug cache already uses)
    via `archive/db/hub_groups_cache.py`, which also makes concurrent
    misses share one real query instead of each starting their own -- see
    that module's docstring for the full reasoning, the staleness this
    trades for (a page can take up to the TTL to appear on its hub after
    being ingested/overridden), and which write paths invalidate it
    immediately instead of waiting out the TTL. Keyed by SLUG because the
    slug is the URL, while the identity inside each group is the
    `gov_id`. Two different governments resolving to one slug would merge
    here; measured against the whole 5,053-page export on 2026-09-02 that
    happens zero times, because a registry display name carries its state
    and its LSAD disambiguator ("Cottage Grove (village), WI"). If it
    ever does happen the symptom is two governments on one hub, which
    `splits.csv` in the scoring report is exactly the thing that would
    show it.

    `bypass_cache=True` forces a fresh computation (and refreshes the
    cache for everyone else too) -- for tests, and for any caller that
    cannot tolerate the TTL's staleness window.
    """

    async def _compute() -> dict[str, dict]:
        # WO-256: load the frozen slugs before `_hub_identity()` is called
        # for the first time in this request. This is the main entry
        # point for the whole cache -- `/j/`, `/state/*`, the home page
        # and `sitemap.xml` all come through here.
        await hub_slugs.refresh(session)
        stmt = (
            select(
                MeetingPage.gov_id,
                MeetingPage.gov_type,
                MeetingPage.jurisdiction,
                func.count(),
                func.max(MeetingPage.updated_at),
            )
            .where(*_hub_base_conditions())
            .group_by(
                MeetingPage.gov_id, MeetingPage.gov_type, MeetingPage.jurisdiction
            )
        )
        rows = (await session.execute(stmt)).all()
        groups: dict[str, dict] = {}

        def _group(
            slug, key, display, jurisdiction, registry_type, gov_type, last_updated
        ):
            g = groups.setdefault(
                slug,
                {
                    "slug": slug,
                    "key": key,
                    "display": display,
                    "gov_ids": [],
                    # Display only, for the /meetings?jurisdiction= "search
                    # all" link -- NOT a membership test any more (WO-256).
                    "jurisdictions": [],
                    # Ids of the un-keyed pages that belong here, worked
                    # out in Python by `_unkeyed_membership()` below.
                    "page_ids": [],
                    "page_count": 0,
                    "last_updated": last_updated,
                    "state_abbr": state_abbr_from_jurisdiction(display or jurisdiction),
                    "gov_type": registry_type or gov_type,
                },
            )
            g["jurisdictions"].append(jurisdiction)
            if last_updated and (
                g["last_updated"] is None or last_updated > g["last_updated"]
            ):
                g["last_updated"] = last_updated
            return g

        # Pass 1: the real governments. An `rtr:unknown:<host>` id is NOT
        # one -- it means "we do not know whose meeting this is" -- and
        # letting it into `gov_ids` is exactly how 47 unrelated pages
        # ended up on four real hubs (Orem UT, Tooele UT, Box Elder
        # County UT, Caledonia Township MI, measured 2026-09-11): one
        # such page whose raw text happened to slugify onto a real hub
        # put the shared placeholder id into that hub's id list, which
        # then matched EVERY page carrying the same placeholder.
        unkeyed_seen = False
        for gov_id, gov_type, jurisdiction, count, last_updated in rows:
            if not hub_slugs._usable(gov_id):
                unkeyed_seen = True
                continue
            key, slug, display, registry_type = _hub_identity(gov_id, jurisdiction)
            if not slug:
                continue
            g = _group(
                slug, key, display, jurisdiction, registry_type, gov_type, last_updated
            )
            if gov_id not in g["gov_ids"]:
                g["gov_ids"].append(gov_id)
            g["page_count"] += count

        if not unkeyed_seen:
            # Nothing un-keyed is on a hub: no membership to hand on, so
            # a single page's link decides as it did before WO-256.
            hub_slugs.set_unkeyed_membership(None, ())
            return groups

        # Pass 2: the un-keyed pages, by HOST rather than by raw text
        # (WO-256, the audit's §5). Both queries behind this are small:
        # the first returns only un-keyed pages (418 of 8,222 in the
        # 2026-09-11 export), the second only pages sharing one of their
        # hosts.
        adoption, unkeyed = await _unkeyed_membership(session)
        gov_group = {gov_id: g for g in groups.values() for gov_id in g["gov_ids"]}
        # Hand the same decision to `hub_slug_for_page()` (a `/m/` page's
        # hub link), which is sync and must not query: which hub each
        # adopting host lands on, and which slugs a real government owns.
        hub_slugs.set_unkeyed_membership(
            {
                host: (gov_group[owner]["slug"], gov_group[owner]["display"])
                for host, owner in adoption.items()
                if owner in gov_group
            },
            [slug for slug, g in groups.items() if g["gov_ids"]],
        )
        for page_id, gov_id, jurisdiction, host, gov_type, last_updated in unkeyed:
            owner = adoption.get(host)
            g = gov_group.get(owner) if owner else None
            if g is None:
                # Not adopted, so it keeps the hub its own raw text has
                # always given it -- UNLESS that slug already belongs to
                # a real government, in which case this is one of the
                # contamination cases above and the page belongs nowhere
                # until it is keyed.
                _key, slug, display, _registry_type = _hub_identity(
                    gov_id, jurisdiction
                )
                if not slug or (slug in groups and groups[slug]["gov_ids"]):
                    continue
                g = _group(
                    slug,
                    gov_id or slug,
                    display,
                    jurisdiction,
                    None,
                    gov_type,
                    last_updated,
                )
            elif last_updated and (
                g["last_updated"] is None or last_updated > g["last_updated"]
            ):
                g["last_updated"] = last_updated
            g["page_ids"].append(page_id)
            g["page_count"] += 1
        return groups

    return await hub_groups_cache.get_or_compute(
        "hub_groups", _compute, bypass_cache=bypass_cache
    )


async def _unkeyed_membership(session):
    """(host -> the one government that owns it, [un-keyed page rows]).

    WO-256, the audit's §5. An un-keyed page -- no `gov_id` at all, or the
    `rtr:unknown:<host>` placeholder -- joins a real government's hub only
    when it shares a tenant HOST with a page already keyed to that
    government, and only when that host is not a `MULTI_GOV_HOSTS` host.
    Never by raw text.

    Why a host and not the text: the text is a coincidence ("Orem, UT" on
    a YouTube video says nothing about whose video it is), while a host is
    the same evidence WO-210/214/215/221 already established as the
    trustworthy signal for shared-tenant identity. Measured against the
    2026-09-11 export: 31 un-keyed pages gain a real hub under this rule
    (20 with a blank id, 11 with the placeholder), and the 4 contamination
    hubs stop carrying pages of unrelated YouTube video.

    A host with TWO keyed governments on it adopts nothing -- that is a
    shared tenant this code cannot split, and guessing is the thing the
    rule exists to stop.
    """
    unkeyed = []
    hosts: set = set()
    rows = (
        await session.execute(
            select(
                MeetingPage.id,
                MeetingPage.gov_id,
                MeetingPage.jurisdiction,
                MeetingPage.source_url_normalized,
                MeetingPage.gov_type,
                MeetingPage.updated_at,
            ).where(
                *_hub_base_conditions(),
                or_(
                    MeetingPage.gov_id.is_(None),
                    MeetingPage.gov_id.like("rtr:unknown:%"),
                ),
            )
        )
    ).all()
    for page_id, gov_id, jurisdiction, url, gov_type, updated_at in rows:
        host = (urlparse(url or "").netloc or "").lower().split(":")[0]
        unkeyed.append((page_id, gov_id, jurisdiction, host, gov_type, updated_at))
        if host and not is_multi_gov_host(host):
            hosts.add(host)
    if not hosts:
        return {}, unkeyed

    owners: dict = {}
    keyed = (
        await session.execute(
            select(MeetingPage.gov_id, MeetingPage.source_url_normalized).where(
                MeetingPage.gov_id.is_not(None),
                ~MeetingPage.gov_id.like("rtr:unknown:%"),
                _host_url_condition(hosts),
            )
        )
    ).all()
    for gov_id, url in keyed:
        host = (urlparse(url or "").netloc or "").lower().split(":")[0]
        if host in hosts:
            owners.setdefault(host, set()).add(gov_id)
    return (
        {host: next(iter(ids)) for host, ids in owners.items() if len(ids) == 1},
        unkeyed,
    )


def _host_url_condition(hosts):
    """SQL for "this page's URL is on one of these hosts".

    `source_url_normalized` is canonicalised to `https://` with the host
    lowercased (`archive/utils/url_normalize.py`), so this is a prefix
    match -- written as three explicit shapes rather than one
    `https://{host}%`, because that one would also match
    `https://example.com.somewhere-else.test/...`.
    """
    arms = []
    for host in sorted(hosts):
        base = f"https://{host}"
        arms += [
            MeetingPage.source_url_normalized == base,
            MeetingPage.source_url_normalized.like(f"{base}/%"),
            MeetingPage.source_url_normalized.like(f"{base}?%"),
        ]
    return or_(*arms) if arms else false()


def _hub_page_condition(group: dict):
    """Every page belonging to one hub group.

    Two arms, because a hub can hold both kinds of page at once: rows
    keyed to one of this government's `gov_id`s, and un-keyed rows that
    `_unkeyed_membership()` has already decided belong here -- by shared
    tenant HOST, never by raw text (WO-256, the audit's §5).

    **What the second arm used to be, and why it changed.** It was
    `gov_id IS NULL AND jurisdiction IN (this hub's raw strings)` -- a
    text match, added so an un-keyed page could still join its hub during
    a partial backfill. Measured on 2026-09-11 it was also letting
    unrelated video ride onto four real governments' hubs by pure
    spelling coincidence, and (through `_hub_groups()` putting the shared
    `rtr:unknown:<host>` placeholder into a hub's id list) dragging in
    every other page that carried the same placeholder. A page id list
    computed from host evidence answers the original question -- "is this
    un-keyed page this government's?" -- with the same signal WO-210
    already trusts for shared hosts, and none of the coincidence.
    """
    arms = []
    if group["gov_ids"]:
        arms.append(MeetingPage.gov_id.in_(group["gov_ids"]))
    if group["page_ids"]:
        arms.append(MeetingPage.id.in_(group["page_ids"]))
    return or_(*arms) if arms else false()


async def _state_topic_chips(session, abbr: Optional[str]) -> list[dict]:
    """Topic chips computed over the *state's* recent pool, for a hub
    whose own pool is too thin to produce any.

    Reads only `topic_moments` (never `segments`) for the state's newest
    highlights, so this costs one indexed join and no blob decoding --
    and it only runs on the hubs that would otherwise show nothing.
    """
    if not abbr:
        return []
    rows = (
        await session.execute(
            select(
                MeetingHighlight.meeting_page_id,
                MeetingHighlight.topic_moments,
                MeetingPage.jurisdiction,
            )
            .join(MeetingPage, MeetingPage.id == MeetingHighlight.meeting_page_id)
            .where(
                _jurisdiction_in_state(abbr),
                MeetingPage.platform != "unknown",
            )
            .order_by(MeetingPage.date.desc(), MeetingPage.id.desc())
            .limit(STATE_HIGHLIGHT_POOL)
        )
    ).all()
    # LIKE is case-insensitive on SQLite (dev/tests), so re-check exactly
    # -- same guard get_state_page_data() uses, for the same reason.
    highlights = {
        page_id: {"topic_moments": moments or {}}
        for page_id, moments, jurisdiction in rows
        if abbr in state_abbrs_from_jurisdiction(jurisdiction)
    }
    return _topic_chips(highlights, None)


async def get_jurisdiction_hub_data(
    slug: str, topic_slug: Optional[str] = None, *, bypass_cache: bool = False
) -> Optional[dict]:
    """Everything /j/{slug} renders, or None when no indexable page maps to
    this slug (the route 404s). Every meeting for the hub's government --
    by `gov_id` since WO-99, so "County of Fresno, CA" and "Fresno
    County, CA" are one page -- newest first; counts, date range, transcript
    count, a by-body breakdown (meeting_body, e.g. "City Council" x 30 --
    None when the split never happened); the state for the breadcrumb and
    "Part of {State}" link; and `indexable`, the threshold verdict the
    template turns into a robots meta and the sitemap uses to include the
    hub. Loads every meeting for one government -- San Diego's 42 is the
    current maximum, so no pagination; the "search all" link to
    /meetings?jurisdiction= covers a future 500-meeting city.

    `bypass_cache` forces a fresh `_hub_groups()` read -- see that
    function's docstring and `archive/db/hub_groups_cache.py` (WO-1083).
    """
    async with async_session() as session:
        groups = await _hub_groups(session, bypass_cache=bypass_cache)
        group = groups.get(slug)
        if group is None:
            return None
        stmt = (
            select(
                MeetingPage.id,
                MeetingPage.slug,
                MeetingPage.title,
                MeetingPage.date,
                MeetingPage.jurisdiction,
                MeetingPage.meeting_body,
                MeetingPage.gov_id,
                TranscriptVersion.id,
                TranscriptVersion.transcript_warnings,
                MeetingPage.video_url,
            )
            .outerjoin(
                TranscriptVersion,
                and_(
                    TranscriptVersion.meeting_page_id == MeetingPage.id,
                    TranscriptVersion.is_default.is_(True),
                    TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
                ),
            )
            .where(
                _hub_page_condition(group),
                *_hub_base_conditions(),
            )
            .order_by(
                MeetingPage.date.desc().nulls_last(), MeetingPage.created_at.desc()
            )
        )
        rows = (await session.execute(stmt)).all()

        pages = [
            {
                "id": page_id,
                "slug": page_slug,
                "title": title,
                "date": date,
                "jurisdiction": jurisdiction,
                "meeting_body": meeting_body,
                # Carried so _featured_entry() (via _build_featured() below)
                # can derive this card's jurisdiction/hub_slug from the same
                # gov_id its own /j/ hub is keyed on, rather than the raw
                # per-row spelling -- see effective_jurisdiction().
                "gov_id": gov_id,
                "has_transcript": version_id is not None
                and _has_real_warning_free_transcript(warnings),
            }
            for page_id, page_slug, title, date, jurisdiction, meeting_body, gov_id, version_id, warnings, _video_url in rows
        ]
        if not pages:
            return None
        # og:image fallback when no featured meeting has a card: the
        # newest of this hub's own meetings whose card.jpg would serve
        # now (a stored frame, or a YouTube thumbnail redirect), so a
        # shared hub link never previews another government's meeting
        # (the site-wide generic card). Never a URL that would 404.
        page_ids_with_frames = await pages_with_thumbnails(
            session, [p["id"] for p in pages]
        )
        hub_card_url = next(
            (
                f"/m/{row[1]}/card.jpg"
                for row in rows
                if row[0] in page_ids_with_frames or youtube_thumbnail_url(row[9])
            ),
            None,
        )
        # `pages` is already newest-first from the query's ORDER BY, so
        # the transcribed subset is too. A hub is one government -- San
        # Diego's 44 meetings is the current maximum -- so the whole
        # transcribed set is the pool, no STATE_HIGHLIGHT_POOL cap needed.
        pool = [p for p in pages if p["has_transcript"]]
        highlights = await _load_highlights(session, [p["id"] for p in pool])
        carded = await pages_with_thumbnails(session, [p["id"] for p in pool])
        own_chips = _topic_chips(
            highlights, topic_slug if topic_slug in TOPICS_BY_SLUG else None
        )
        # A hub with nothing of its own to show gets its state's chips
        # instead. The archive is wide and shallow -- 439 of 574 stateful
        # jurisdictions had exactly one meeting when that was last
        # measured -- so "no chips at all" is the common case here rather
        # than an edge one, and it leaves a reader with no way further in.
        # They link to /state/{slug}?topic=, never to this hub: the hub
        # has no meetings for those topics by construction, so a
        # hub-local link would land on a guaranteed-empty page, which is
        # worse than showing nothing.
        inherited_chips = (
            [] if own_chips else await _state_topic_chips(session, group["state_abbr"])
        )
        # WO-947 ("Seen on social media"): entries whose meeting belongs to
        # THIS hub's own page set -- reusing _hub_page_condition(group), the
        # exact condition the meeting-list query above already applies,
        # rather than a jurisdiction-TEXT match (STATE_HUB_PAGES.md's
        # "Which pages a hub shows" section is why: a text match already put
        # unrelated video on four real governments' hubs once). Bare view
        # only: `?topic=` is an alternate cut of the page about one subject,
        # and entries aren't topic-tagged, so showing them under a topic
        # filter would be unrelated to that cut. Wrapped in try/except (like
        # sitemap()'s own context calls) so a problem here can never take
        # the whole hub page down -- this section is secondary, the meeting
        # list above it is not.
        context_entries = []
        has_context_entry = False
        if not topic_slug:
            context_entries = await _context_entries_isolated(
                _hub_page_condition(group),
                limit=HUB_CONTEXT_ENTRIES,
                label=f"hub {slug}",
            )
            has_context_entry = bool(context_entries)
        else:
            # WO-1003: a `?topic=` view skips the DISPLAY list entirely
            # (WO-947's "Bare view only" -- entries aren't topic-tagged,
            # so showing them under a topic filter would be unrelated to
            # that cut) but `indexable` below is a property of the
            # government, not of which query string this render was
            # requested with, so it must reach the SAME verdict the bare
            # view would for the identical hub. One small existence-only
            # query -- no columns/joins the display list needs -- isolated
            # the same way _context_entries_isolated() is.
            has_context_entry = await _context_entry_exists_isolated(
                _hub_page_condition(group), label=f"hub {slug}"
            )

    active_slug = topic_slug if topic_slug in TOPICS_BY_SLUG else None
    topic_counts = _pool_topic_counts(highlights)
    featured = _build_featured(
        pool,
        highlights,
        active_slug,
        HUB_FEATURED_COUNT,
        topic_counts,
        max_per_body=MAX_FEATURED_PER_BODY,
    )
    if active_slug and not featured:
        featured = _build_featured(
            pool,
            highlights,
            None,
            HUB_FEATURED_COUNT,
            topic_counts,
            max_per_body=MAX_FEATURED_PER_BODY,
        )
        active_slug = None
    _attach_thumbnails(featured, carded)
    body_counts: dict[str, int] = {}
    for p in pages:
        if p["meeting_body"]:
            body_counts[p["meeting_body"]] = body_counts.get(p["meeting_body"], 0) + 1
    bodies = sorted(body_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    dates = sorted(p["date"] for p in pages if p["date"])
    abbr = group["state_abbr"]
    return {
        "slug": slug,
        "display": group["display"],
        "pages": pages,
        "total_pages": len(pages),
        "transcript_count": sum(1 for p in pages if p["has_transcript"]),
        "bodies": [{"name": n, "count": c} for n, c in bodies],
        "earliest_date": dates[0] if dates else None,
        "latest_date": dates[-1] if dates else None,
        "state_abbr": abbr,
        "state_name": US_STATE_ABBR_TO_NAME.get(abbr) if abbr else None,
        "state_slug": state_slug_from_abbr(abbr) if abbr else None,
        "featured": featured,
        "hub_card_url": hub_card_url,
        "topic_chips": own_chips or inherited_chips,
        # Drives the honest label and link target in the template: these
        # are the state's topics, not this government's.
        "chips_inherited": bool(inherited_chips),
        "active_topic": active_slug,
        "active_topic_label": (
            TOPICS_BY_SLUG[active_slug].label if active_slug else None
        ),
        # WO-1003: OR a real, hand-written Full Context entry -- see the
        # module-level comment above JURISDICTION_HUB_MIN_INDEXABLE for
        # why. `has_context_entry` reaches the same verdict on a `?topic=`
        # render as on the bare one (see the branch above).
        "indexable": (
            len(pages) >= JURISDICTION_HUB_MIN_INDEXABLE or has_context_entry
        ),
        "min_indexable": JURISDICTION_HUB_MIN_INDEXABLE,
        # The raw strings, for the /meetings?jurisdiction= "search all" link
        # (the first is as good as any -- list_pages()'s jurisdiction
        # filter is a substring match).
        "search_jurisdiction": group["jurisdictions"][0],
        # The identity, for anything downstream that wants to join rather
        # than match a name (and for the 301 alias lookup on this route).
        "gov_id": group["key"],
        "gov_type": group["gov_type"],
        # WO-947. Always present (possibly []) -- see the comment where
        # it's built, above, for the membership rule and why it's
        # bare-view-only.
        "context_entries": context_entries,
    }


async def _context_hub_membership_ids() -> tuple[set, set]:
    """(gov_ids, page_ids) of every meeting page carrying >= 1 published
    Full Context entry -- WO-1003, backing list_indexable_hub_entries()'s
    OR-entries check below.

    One small query for the WHOLE sitemap build, not one per hub: a hub's
    own two-arm membership rule (_hub_page_condition() -- a keyed page by
    `gov_id`, or an un-keyed page adopted by its own `id`) is checked in
    Python against this pair of sets instead of running that condition
    once per hub group. Same rule either way, so a contamination case
    _hub_page_condition() already refuses (STATE_HUB_PAGES.md's "Which
    pages a hub shows") can't sneak a hub past the threshold through this
    path: an un-keyed page's id only lands in `page_ids` here if it was
    also adopted into that hub's own `page_ids` by `_hub_groups()`.

    Table missing, or the query failing for any other reason -> (set(),
    set()) -- same tolerance every other context reader in this file
    already has for an optional signal that must never break the
    sitemap."""
    # Its OWN session, deliberately -- see _context_entries_isolated(): a
    # failed statement inside the sitemap's session would abort that whole
    # transaction on Postgres and take the sitemap down with it.
    try:
        async with async_session() as ctx_session:
            if not await _context_available(ctx_session):
                return set(), set()
            rows = (
                await ctx_session.execute(
                    select(MeetingPage.gov_id, MeetingPage.id)
                    .join(ContextEntry, ContextEntry.meeting_page_id == MeetingPage.id)
                    .where(ContextEntry.status == "published")
                    .distinct()
                )
            ).all()
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to load Full Context hub-membership ids for the sitemap."
        )
        return set(), set()
    return (
        {gov_id for gov_id, _page_id in rows if gov_id},
        {page_id for _gov_id, page_id in rows},
    )


async def list_indexable_hub_entries() -> list[dict]:
    """[{slug, display, last_updated}] for every hub at or above
    JURISDICTION_HUB_MIN_INDEXABLE, OR carrying >= 1 published Full
    Context entry (WO-1003 -- see the module comment above
    JURISDICTION_HUB_MIN_INDEXABLE for why an entry counts) -- sitemap.xml's
    /j/ entries (real lastmod, same as the state entries). The entries
    check costs one extra small query for the whole build
    (_context_hub_membership_ids()), not one per hub. Sorted by slug for a
    stable file."""
    async with async_session() as session:
        groups = await _hub_groups(session)
        entry_gov_ids, entry_page_ids = await _context_hub_membership_ids()
    return sorted(
        (
            {
                "slug": g["slug"],
                "display": g["display"],
                "last_updated": g["last_updated"],
            }
            for g in groups.values()
            if g["page_count"] >= JURISDICTION_HUB_MIN_INDEXABLE
            or (set(g["gov_ids"]) & entry_gov_ids)
            or (set(g["page_ids"]) & entry_page_ids)
        ),
        key=lambda g: g["slug"],
    )


async def list_all_page_slugs(exclude_slugs: Iterable[str] = ()) -> list[dict]:
    """Every indexable page's slug + updated_at, unpaginated -- for
    sitemap.xml. Excludes platform == "unknown" (generic_fallback) pages:
    meeting_page.html noindexes exactly those, so listing them in the
    sitemap sends Google contradictory signals (the real Search Console
    "Excluded by 'noindex' tag ... in a sitemap" alert, 2026-08-17).
    Same reasoning for empty pages (_is_empty_page_condition()): the
    template noindexes those too, and they're the likeliest source of
    Search Console's "Page indexed without content" (see
    CLAUDE_BACKLOG.md); a page that later fills in reappears here on its
    own since the predicate is evaluated live.
    Fine as a single query at hundreds/thousands of rows; revisit (batching,
    a sitemap index + sub-sitemaps) only once actually approaching the
    ~50k-URL point where Google expects that split.
    `exclude_slugs`: old slugs that 301 elsewhere (archive/main.py's
    `_SLUG_REDIRECTS` keys) -- a redirecting URL in a sitemap is a Search
    Console "Page with redirect" flag (2026-09-16)."""
    conditions = [MeetingPage.platform != "unknown", ~_is_empty_page_condition()]
    excluded = list(exclude_slugs)
    if excluded:
        conditions.append(MeetingPage.slug.notin_(excluded))
    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, MeetingPage.updated_at)
                .where(*conditions)
                .order_by(MeetingPage.updated_at.desc())
            )
        ).all()
    return [{"slug": slug, "updated_at": updated_at} for slug, updated_at in rows]


async def get_indexing_test_links(state_abbr: Optional[str] = None) -> list[dict]:
    """The Google indexing test's linked meetings (see
    archive/utils/indexing_test.py), for the home page or for one state's
    page when `state_abbr` is given.

    Filtered through the same predicate as sitemap.xml
    (list_all_page_slugs()), so a listed page that was deleted, emptied
    or noindexed since the list was drawn simply drops out instead of
    becoming a link to a 404 or a noindexed page. One small `IN` query
    over at most ~50 slugs; no `segments` blob is touched.
    """
    from archive.utils.indexing_test import linked_meetings

    rows = [
        r
        for r in linked_meetings()
        if state_abbr is None or r["state"] == state_abbr.upper()
    ]
    if not rows:
        return []
    async with async_session() as session:
        live = set(
            (
                await session.execute(
                    select(MeetingPage.slug).where(
                        MeetingPage.slug.in_([r["slug"] for r in rows]),
                        MeetingPage.platform != "unknown",
                        ~_is_empty_page_condition(),
                    )
                )
            )
            .scalars()
            .all()
        )
    return [dict(r) for r in rows if r["slug"] in live]


async def list_recent_pages_for_feed(
    *, jurisdiction: Optional[str] = None, limit: int = 50
) -> list[dict]:
    """Most-recently-archived pages for feed.xml -- a separate, deliberately
    simple query rather than reusing list_pages()'s pagination/multi-filter
    machinery, since a feed only ever wants "the last N, optionally scoped
    to one jurisdiction," newest first, with no page number to track.
    Empty pages are excluded, same as list_pages()'s default browse -- a
    feed entry a subscriber can't watch or read anything on is just
    noise (and a subscriber's reader would never re-fetch it once the
    source fills the page in)."""
    limit = max(1, min(limit, 100))
    stmt = (
        select(MeetingPage)
        .where(~_is_empty_page_condition())
        .order_by(MeetingPage.created_at.desc())
        .limit(limit)
    )
    if jurisdiction:
        terms = jurisdiction_search_terms(jurisdiction)
        stmt = stmt.where(
            or_(*(MeetingPage.jurisdiction.ilike(f"%{t}%") for t in terms))
        )

    async with async_session() as session:
        rows = (await session.execute(stmt)).scalars().all()

    return [
        {
            "slug": mp.slug,
            "title": mp.title,
            "date": mp.date,
            # effective_jurisdiction() -- feed.xml.jinja renders this
            # verbatim (no jurisdiction_display filter), so the raw stored
            # string must not be handed to it directly.
            "jurisdiction": effective_jurisdiction(mp.gov_id, mp.jurisdiction),
            "created_at": mp.created_at,
        }
        for mp in rows
    ]


# --- On-demand transcription -------------------------------------------
#
# A job moves pending_confirmation -> queued -> in_progress -> completed |
# failed. pending_confirmation and queued/in_progress are both "active" for
# the purposes of blocking a duplicate request against the same page, but
# only queued/in_progress count toward MAX_CONCURRENT_TRANSCRIPTION_JOBS --
# an unconfirmed request isn't spending any worker/transcription time yet.
#
# A pending_confirmation job older than PENDING_CONFIRMATION_EXPIRY is
# treated as abandoned: it no longer blocks a fresh request for the same
# page (create_transcription_job), and a stale confirmation-email link for
# it no longer works (confirm_transcription_job) -- both need to agree,
# otherwise a late click on an abandoned link could resurrect a job after
# a newer one already superseded it, leaving two active jobs for the same
# page. The row itself is left as-is (still pending_confirmation forever,
# never flipped to some new "expired" status) -- it's dead weight, not
# correctness-affecting, since both read paths already skip it by age.

PENDING_CONFIRMATION_EXPIRY = timedelta(hours=48)
SPENDING_JOB_STATUSES = ("queued", "in_progress")
MAX_CONCURRENT_TRANSCRIPTION_JOBS = 15  # was 3; raised 2026-08-08, see BACKLOG_DONE.md

# claim_next_chunk() orders by priority.desc() first -- higher claimed
# first, FIFO within the same tier. Named constants, not raw numbers
# scattered through call sites, with room for a higher tier later without
# a schema change (the column's just an int). PRIORITY_MEDIUM's value
# must match TranscriptionJob.priority's model-level default/server_default
# in models.py (kept as a literal there, not imported, to avoid a
# models->crud import cycle) -- update both together if this ever changes.
PRIORITY_LOW = 0  # reserved for future self-generated/idle-time batch work
PRIORITY_MEDIUM = 10  # every real user-submitted request today
# Was 10 minutes; shortened live 2026-08-08 after a real OOM-crash-loop
# meant the countdown kept resetting (each auto-restart re-claimed the
# job, pushing "stale" 10 more minutes out every time) -- annoying to
# wait out mid-debugging. This is purely crash detection, not a
# concurrent-worker guard -- that's claim_next_chunk()'s own FOR UPDATE
# SKIP LOCKED below, which already stops two worker processes (a second
# one is real now, see render.yaml's rtr-transcription-worker-2) from
# double-claiming the same row.
#
# **It now means what it always claimed to mean (WO-57, 2026-08-25).**
# It used to rest on "5 minutes is comfortably longer than a single chunk
# should ever legitimately take" -- an assumption nothing enforced, and
# one that a slow source could break silently. Nothing distinguished a
# worker that had *crashed* from one still working, so a chunk running
# past this window was reclaimed while its original worker kept going;
# both then reported success, and report_chunk_result() APPENDS, so the
# transcript got that window twice and the job skipped a real chunk.
# Silent, and found by reasoning about the budget for WO-54 rather than
# from a report.
#
# heartbeat_claim() below closes it: a live worker refreshes claimed_at
# while it genuinely works, so reaching this window now means the worker
# stopped, which is exactly the case this timer is for. A chunk may
# legitimately take as long as it needs.
STALE_CLAIM_AFTER = timedelta(minutes=5)
MAX_CONSECUTIVE_CHUNK_FAILURES = 3

# WO-936: the shared "this job is stuck" threshold -- used both to flag a
# job in list_stuck_transcription_jobs() (surfaced in the daily worker
# report) and, in worker/main.py, to cap how long a live process may keep
# refreshing its own claim (see CLAIM_HEARTBEAT_SECONDS' own comment
# there). One number, one meaning, used both places on purpose: a job
# whose heartbeat stops here is exactly a job this report would already
# be calling out, so capping the heartbeat at this threshold does not add
# a new risk, it just lets STALE_CLAIM_AFTER's existing reclaim path
# finally reach a case it couldn't reach before (WO-57 made the heartbeat
# unconditional with no ceiling at all).
#
# Sized with a wide margin over any legitimate per-chunk pace, the same
# standard WO-57's own backlog entry sets: job 911 (Detroit, 21 chunks,
# see that entry) was the slowest real chunk ever measured, at ~15
# min/chunk on the production pool -- itself already 3x STALE_CLAIM_AFTER.
# 3 hours clears that by 12x. A wide margin matters here specifically
# because reclaiming a job that is NOT actually stuck reopens the exact
# duplicate-segment corruption WO-57 shipped to stop (two workers both
# reporting success for the same chunk) -- nothing legitimate observed
# has ever run remotely close to this, so in practice this only ever
# fires on a job that is genuinely wedged or OOM-looping.
STUCK_JOB_THRESHOLD = timedelta(hours=3)

# Escalating-backoff retry for a real user-submitted (PRIORITY_MEDIUM+) job
# that's exhausted MAX_CONSECUTIVE_CHUNK_FAILURES -- added 2026-08-19 after
# a real case (job 256, Redwood City CA, requested by an early user)
# failed on a single ffmpeg timeout and a later manual re-run of the exact
# same source succeeded outright, confirming the source wasn't genuinely
# broken. A PRIORITY_LOW auto-generated job deliberately does NOT use
# this -- it keeps the older immediate-"failed" behavior, since it already
# has its own separate page-level escalating cooldown
# (AUTO_TRANSCRIPTION_BASE_COOLDOWN) that re-tries the page later anyway;
# duplicating both mechanisms on the same job would just double-count the
# backoff. Doubling per retry, same shape as that cooldown, scaled to
# hours instead of days since a stalled *specific request* someone is
# waiting on deserves a much faster second look than idle backlog work.
MAX_JOB_RETRIES = 3
JOB_RETRY_BASE_DELAY = timedelta(hours=1)
JOB_RETRY_MAX_DELAY = timedelta(hours=6)

# Escalating backoff for auto-generated transcription jobs (worker/main.py's
# idle-time candidate search) -- decided 2026-08-09 over a flat cooldown or
# a hard give-up-forever cap: each consecutive failure for the same page
# doubles the wait before it's tried again, capped at
# AUTO_TRANSCRIPTION_MAX_COOLDOWN (matches ARCHIVE_RECHECK_AFTER's existing
# 30-day precedent) rather than escalating forever -- a page that's failed
# many times still gets retried eventually, on the theory that a broken
# source might work again later (a transient outage, an adapter bug fixed
# in a later deploy), just far less often than a page that's never failed.
AUTO_TRANSCRIPTION_BASE_COOLDOWN = timedelta(days=1)
AUTO_TRANSCRIPTION_MAX_COOLDOWN = timedelta(days=30)


def _duration_words(seconds: float, *, attributive: bool = False) -> str:
    """`"3 hours 40 minutes"`, or `"3 hour 40 minute"` when it is being
    used as a compound adjective in front of a noun ("a 3 hour 40 minute
    meeting"), where English drops the plural. Minutes only under an hour.

    Rounds to the nearest minute and floors at 1: a reader told a
    transcript covers "0 minutes" learns nothing, and this only ever runs
    on a job that finished at least one real chunk.
    """
    total_minutes = max(1, round(max(0.0, seconds) / 60))
    hours, minutes = divmod(total_minutes, 60)

    def unit(value: int, word: str) -> str:
        if attributive or value == 1:
            return f"{value} {word}"
        return f"{value} {word}s"

    if not hours:
        return unit(minutes, "minute")
    if not minutes:
        return unit(hours, "hour")
    return f"{unit(hours, 'hour')} {unit(minutes, 'minute')}"


def _partial_transcription_warning(
    *, covered_seconds: float, total_seconds: Optional[float]
) -> str:
    """The reader-facing sentence on a transcript that stops early because
    the transcription itself was interrupted (Ryan's wording, 2026-08-24).

    Says *where* it stops rather than only that it does: a transcript that
    ends with no explanation reads as broken, while one that names its own
    coverage reads as honest. Falls back to the coverage-free form when
    the probed duration is missing or implausible (not greater than what
    we transcribed) -- a wrong number is worse than no number -- and the
    marker substring is present either way, so the quality gates behave
    identically for both forms.
    """
    # No time claim, deliberately (2026-08-24). The first draft ended
    # "We'll try to finish it again soon." A retry genuinely is queued --
    # the marker keeps this page in the auto-transcription pool -- but
    # _cooldown_active()'s backoff starts at a day and doubles per
    # consecutive failure up to thirty, so "soon" quietly stops being
    # true on exactly the pages that fail most.
    #
    # Printing the real delay instead was considered and rejected for the
    # same reason, not for difficulty: it is computable here, but this
    # string is written once and never revised, so any "in about a day"
    # or "after August 25" is wrong from the second day onward -- and a
    # stale date reads worse than no date at all. The only version that
    # stays true would be computed at render time, which is a query on
    # the meeting-page path for a sentence nobody is waiting on.
    tail = (
        "the transcription was interrupted before we could finish it. "
        "We'll try to finish it again."
    )
    if total_seconds and total_seconds > covered_seconds > 0:
        return (
            f"This transcript covers {_duration_words(covered_seconds)} of a "
            f"{_duration_words(total_seconds, attributive=True)} meeting \u2014 {tail}"
        )
    return f"This transcript is incomplete \u2014 {tail}"


async def _publish_partial_transcript(session, job) -> Optional[int]:
    """Publish the chunks a terminally-failed job *did* finish, instead of
    discarding them. Returns the version id, or None when there is nothing
    worth publishing.

    Called only on the terminal `failed` transition -- never on
    `retry_scheduled`, where the same job is about to resume from
    `chunks_completed` and finish properly.

    Three things here are load-bearing, and each is what would otherwise
    turn this feature into a bug:

    1. **The version carries _PARTIAL_TRANSCRIPTION_MARKER.** That single
       fact routes it correctly everywhere at once: it reports as
       `truncated_transcript`, it does not earn the "has transcript"
       badge in search, and the page stays an auto-transcription
       candidate rather than looking finished forever.
    2. **The job stays `failed`.** The caller sets that before calling
       here, and this must not change it. `_cooldown_active()`'s
       escalating backoff counts consecutive *failed* jobs, and that
       backoff is the only thing stopping a page that reliably dies at
       chunk 18 from republishing the same 18 chunks forever -- the exact
       infinite re-queue shape fixed for blank transcripts on 2026-08-23.
    3. **It only becomes the page's default if nothing better is there.**
       A partial Whisper transcript must never displace a real, complete
       scraped one; in that case it still lands as a non-default version,
       reachable through the existing `?version=` picker.

    Content-hash dedup sits on top of (2): a retry that dies at the same
    chunk reproduces the same segments, and re-linking the existing
    version beats stacking identical ones.
    """
    if not job.partial_segments:
        return None

    # WO-2042: a short Whisper loop is collapsed rather than flagging the
    # whole transcript -- same call the finalize path makes below.
    stored_segments, hallucination_warnings = trim_short_repetition_loops(
        job.partial_segments
    )
    content_hash = _content_hash(stored_segments)
    existing_id = (
        await session.execute(
            select(TranscriptVersion.id).where(
                TranscriptVersion.meeting_page_id == job.meeting_page_id,
                TranscriptVersion.content_hash == content_hash,
            )
        )
    ).scalar_one_or_none()
    if existing_id is not None:
        job.transcript_version_id = existing_id
        return existing_id

    probed = float(job.probed_duration_seconds or 0)
    covered_seconds = float(job.chunks_completed * job.chunk_size_seconds)
    if probed:
        covered_seconds = min(covered_seconds, probed)
    warnings = [
        _partial_transcription_warning(
            covered_seconds=covered_seconds,
            total_seconds=job.probed_duration_seconds,
        ),
        # A partial transcript can hallucinate exactly as readily as a
        # complete one -- same check the finalize path runs below, for the
        # same reason (see its own comment there).
        *hallucination_warnings,
    ]
    version = TranscriptVersion(
        meeting_page_id=job.meeting_page_id,
        language=detect_language_from_texts(s["text"] for s in stored_segments),
        source="transcribed",
        is_default=False,
        segments=sorted(stored_segments, key=lambda s: s["start"]),
        transcript_warnings=warnings,
        content_hash=content_hash,
    )
    session.add(version)
    await session.flush()  # assigns version.id

    if not await _has_good_transcript(session, job.meeting_page_id):
        await promote_transcript_version(session, job.meeting_page_id, version.id)
        page = await session.get(MeetingPage, job.meeting_page_id)
        if page is not None:
            # Only worth refreshing when this actually became the default
            # -- the search corpus is built from the default version.
            await _refresh_search_corpus(session, page)

    job.transcript_version_id = version.id
    return version.id


async def promote_transcript_version(session, page_id: int, version_id: int) -> None:
    """Make `version_id` the one /m/{slug} renders by default, demoting
    whichever version held that spot before -- never deletes anything, the
    demoted version stays reachable via the existing `?version=` picker.
    Real gap this closes: previously only the very first TranscriptVersion
    a page ever got was set is_default, and nothing later ever promoted a
    subsequent one (see BACKLOG_DONE.md). Caller must be inside an existing
    session/transaction (this doesn't commit) -- both call sites below
    (finalize) already are.
    """
    # One UPDATE, not a SELECT of every full version row (segments and
    # all) just to flip this flag -- see _page_segment_texts()'s docstring
    # for the out-of-memory kill this was part of. "fetch" keeps any
    # version already loaded in this session in step with the new value.
    await session.execute(
        update(TranscriptVersion)
        .where(TranscriptVersion.meeting_page_id == page_id)
        .values(is_default=(TranscriptVersion.id == version_id))
        .execution_options(synchronize_session="fetch")
    )


async def manually_promote_transcript_version(
    *, slug: str, version_id: int, clear_warnings: bool = False
) -> Optional[dict]:
    """Admin action: make `version_id` this page's default TranscriptVersion.
    Real gap this closes -- found 2026-08-12 fixing a real stale ALL-CAPS
    transcript (Minneapolis City Council): `promote_transcript_version()`
    only ever fires automatically from inside `ingest_resolution()`'s own
    `_is_real_improvement()` check (no segments yet, or no language yet on
    the current default), which doesn't cover "a fresh push is simply
    better-quality than what's already there" -- a manually-pushed
    replacement for an already-has-segments-and-language default has no
    path to become the default at all without this. Standalone
    session/commit, same "always a top-level admin action" reasoning as
    `correct_transcript_version_language()` right below.

    `clear_warnings=True` also strips any `_GARBLED_MARKER`/`_HALLUCINATION_MARKER`
    entries from the *promoted* version's own `transcript_warnings` --
    deliberately a filter, not a wipe (see 2026-08-20 correction below).
    Real gap this closes -- found 2026-08-20 investigating why several
    YouTube pages (e.g. nashua-2025-05-28-committee-on-infrastructure)
    stayed permanently flagged `garbled_transcript` despite
    scripts/fetch_youtube_transcripts.py successfully re-fetching and
    promoting them every day: `ingest_resolution()` dedupes by content
    hash, so a re-fetch of the same underlying caption track (via a
    different library than the original resolve) reuses the existing,
    already-garbled-flagged version row instead of creating a fresh one --
    promoting it alone never cleared that stale flag, even though the
    caller's whole point in promoting was "trust this over whatever's
    already there." Never touches the *demoted* version's warnings -- same
    "never destroys history" spirit as the rest of this function; only the
    version now being vouched for gets its flag reset.

    Correction same day: the first version of this simply reset
    `transcript_warnings` to `[]` outright, which also silently discarded
    unrelated, still-true informational warnings on the same list (e.g.
    "These are YouTube's auto-generated captions..." from
    app/platforms/youtube.py) -- a real regression caught live on the
    first 6 pages this ran against in production, fixed here by filtering
    only the two quality-blocking markers instead. See
    `correct_transcript_version_warnings()` below for how those 6 pages'
    dropped disclaimer text was restored.
    """
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        version = await session.get(TranscriptVersion, version_id)
        if version is None or version.meeting_page_id != page.id:
            return None

        await promote_transcript_version(session, page.id, version_id)
        if clear_warnings:
            version.transcript_warnings = [
                w
                for w in (version.transcript_warnings or [])
                if _GARBLED_MARKER not in w and _HALLUCINATION_MARKER not in w
            ]
        await session.commit()
        return {"slug": slug, "promoted_version_id": version_id}


# A4 (WO-1960): a copy of a version's own segments with corrected times.
_TIME_CORRECTED_SOURCE = "aligned"
# Segment keys a time correction may change; every other key must match.
_TIME_KEYS = ("start", "end")
# The largest shift accepted, either way (a whole recording is rarely off by
# more; the audit's worst page was 868 s).
MAX_TIME_SHIFT_SECONDS = 3600.0


async def add_time_corrected_version(
    *,
    slug: str,
    base_version_id: int,
    segments: list,
    note: str,
    promote: bool = True,
    dry_run: bool = True,
) -> Optional[dict]:
    """Add a "time-corrected" copy of one TranscriptVersion (A4, WO-1960):
    the same segments, in the same order, with the same text and every
    other field, and only `start`/`end` moved to match the video. Made by
    scripts/align_page_timing.py from the meeting's own audio.

    Why a new version and not an edit. The source captions are a record of
    what the government published. The time-corrected copy sits beside
    them, labelled, and the original stays one `?version=` away, the same
    shape as WO-34's "de-duplicated" versions. Promoting it makes every
    surface that reads the default version (the page, its deep links,
    search, highlights, exports) use the corrected times at once.

    Refuses (returns {"error": ...}) when the base is not this page's, the
    segment count differs, any segment's text or other fields differ, a
    time is negative or not a number, a segment would move by more than
    MAX_TIME_SHIFT_SECONDS, or nothing moved at all. A re-ingest of the
    source captions dedupes against the base version (same `source`), so
    it does not undo this. `note` is kept as a transcript warning on the
    new version so a reader sees why the times differ from the source."""
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None
        base = await session.get(TranscriptVersion, base_version_id)
        if base is None or base.meeting_page_id != page.id:
            return None
        old = base.segments or []
        if len(segments) != len(old):
            return {
                "error": "segment_count_differs",
                "base": len(old),
                "new": len(segments),
            }
        moved = 0
        biggest = 0.0
        for i, (a, b) in enumerate(zip(old, segments)):
            if not isinstance(b, dict):
                return {"error": "bad_segment", "index": i}
            keys = (set(a) | set(b)) - set(_TIME_KEYS)
            if any(a.get(k) != b.get(k) for k in keys):
                return {"error": "segment_changed", "index": i}
            for k in _TIME_KEYS:
                v = b.get(k)
                if not isinstance(v, (int, float)) or v != v or v < 0:
                    return {"error": "bad_time", "index": i, "key": k}
                if a.get(k) is not None:
                    shift = abs(float(v) - float(a[k]))
                    biggest = max(biggest, shift)
                    if shift > MAX_TIME_SHIFT_SECONDS:
                        return {
                            "error": "shift_too_large",
                            "index": i,
                            "seconds": round(shift, 1),
                        }
            if any(b.get(k) != a.get(k) for k in _TIME_KEYS):
                moved += 1
        if moved == 0:
            return {"error": "nothing_moved"}
        summary = {
            "slug": slug,
            "base_version_id": base.id,
            "segments": len(segments),
            "segments_moved": moved,
            "largest_shift_seconds": round(biggest, 1),
            "promote": promote,
            "dry_run": dry_run,
        }
        if dry_run:
            return summary
        version = TranscriptVersion(
            meeting_page_id=page.id,
            language=base.language,
            source=_TIME_CORRECTED_SOURCE,
            is_default=False,
            segments=segments,
            transcript_warnings=list(base.transcript_warnings or [])
            + ([note] if note else []),
            content_hash=_content_hash(segments),
        )
        session.add(version)
        await session.flush()
        if promote:
            await promote_transcript_version(session, page.id, version.id)
        await _refresh_search_corpus(session, page)
        await session.commit()
        return {**summary, "version_id": version.id}


async def record_youtube_video_status(
    *,
    slug: str,
    transcript_marker: Optional[str] = None,
    video_marker: Optional[str] = None,
) -> Optional[dict]:
    """Admin write backing POST /internal/pages/{slug}/video-status
    (WO-135, 2026-09-09): records a PERMANENT-failure reason on a
    YouTube-backed page, confirmed via a real yt-dlp metadata check (see
    app/platforms/youtube.py and scripts/fetch_youtube_transcripts.py),
    so scripts/fetch_youtube_transcripts.py's daily run can skip this page
    forever afterward instead of re-queuing (and re-failing, and burning
    its request budget on) it every single day.

    Why this can't go through the ordinary POST /internal/ingest ->
    ingest_resolution() path: that function only ever creates or touches a
    TranscriptVersion `if segments:` is truthy (see its own docstring) --
    a permanently-empty transcript (captions disabled, video gone) has no
    real segments to push, so there is no way to record *why* through the
    normal ingest pipeline. This is the narrow, explicit write that closes
    that gap, kept off ingest_resolution() itself so its shared, heavily-
    depended-on segment-gating logic doesn't need touching for a YouTube-
    specific case.

    Two independent, optional appends -- passing neither is a no-op that
    still returns the page's identity, so a caller can use this as a plain
    existence check too:

      * `video_marker` appends to MeetingPage.video_warnings, deduped
        (calling this twice with the same marker is a no-op the second
        time -- the daily script calls this unconditionally on every
        matching page, not just the first time a reason is confirmed).
        Deliberately additive, unlike IngestRequest.video_warnings' own
        truthy-gated wholesale-*replace* semantics (_find_or_create_page())
        -- this write's whole purpose is to ADD a newly-confirmed permanent
        reason onto a page a normal resolve already gave up on, not to
        redo a full resolve's worth of warnings.

      * `transcript_marker` appends to the page's default TranscriptVersion's
        transcript_warnings, also deduped. Creates an empty-content
        (segments=[], content_hash==_EMPTY_CONTENT_HASH) default version if
        the page has none yet -- the same "no good transcript" outcome
        `_has_good_transcript()`/`_good_default_transcript_exists()` already
        give a page with zero segments, so this changes no gating decision,
        only which (if any) TranscriptVersion the marker is recorded on.
        Appending rather than replacing is safe even if the existing
        default already carries unrelated real content or other quality
        markers: this only ever fires for a page already confirmed to lack
        a good transcript (see list_youtube_pages_missing_transcripts()),
        so a marker saying "no real YouTube captions exist" is an
        additional true fact, never a contradiction of what's already
        there (e.g. a lower-quality Whisper fallback transcript).

    Returns None if no MeetingPage matches `slug`.
    """
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        if video_marker:
            existing_video_warnings = page.video_warnings or []
            if video_marker not in existing_video_warnings:
                page.video_warnings = [*existing_video_warnings, video_marker]

        version_id = None
        if transcript_marker:
            default_version = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id,
                            TranscriptVersion.is_default.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            if default_version is None:
                default_version = TranscriptVersion(
                    meeting_page_id=page.id,
                    language=None,
                    source="sourced",
                    is_default=True,
                    segments=[],
                    transcript_warnings=[transcript_marker],
                    content_hash=_EMPTY_CONTENT_HASH,
                )
                session.add(default_version)
            else:
                existing_transcript_warnings = default_version.transcript_warnings or []
                if transcript_marker not in existing_transcript_warnings:
                    default_version.transcript_warnings = [
                        *existing_transcript_warnings,
                        transcript_marker,
                    ]
            await session.flush()  # assigns default_version.id when newly created
            version_id = default_version.id

        page.updated_at = datetime.now(timezone.utc)
        await session.commit()
        return {"slug": slug, "page_id": page.id, "version_id": version_id}


async def create_segment_drop_version(
    *, slug: str, expected_srt_hash: str, drop_segment_indices: list[int]
) -> Optional[dict]:
    """Generic admin action, deliberately not tied to one defect type:
    creates a new TranscriptVersion identical to the page's current
    default except with `drop_segment_indices` removed, and promotes it.
    Same "never destroys history" shape as `manually_promote_transcript_
    version()` above -- the old default stays reachable via `?version=`.

    Why this exists (WO-22 residual, "repair stored segments instead of
    bulk re-transcribing", Ryan's 2026-08-22 decision -- see BACKLOG.md's
    matching `[BIG]` entry): the codebase settled on retroactive-repair
    scripts for defects where the correct content is already sitting in
    the stored segments and only needs a clean removal, rather than
    re-running Whisper to reproduce output that would be mostly
    identical to what's already there. Two callers so far, both a plain
    "drop N segments, keep the rest exactly as-is" operation with no
    other field touched: `scripts/repair_seam_duplication.py` (a
    multi-chunk transcription's HLS seam restating the previous chunk's
    last sentence) and `scripts/repair_repetition_loops.py` (WO-36's
    detector finding a hallucinated repeated-cue run, collapsed to its
    first occurrence). A future defect of the same shape -- confirmed
    duplicate/garbage content at known segment indices, nothing else
    needing to change -- can reuse this directly instead of a new
    endpoint.

    `expected_srt_hash` is optimistic concurrency, not a formality: the
    dry-run script that computes `drop_segment_indices` reads the page's
    transcript once (via its own public `/m/{slug}/transcript.srt`
    export) and the write can land much later (a human reviews the
    report first) -- if anything else repromoted a different version,
    retranscribed the page, or a previous repair run already applied in
    the meantime, the indices computed against the old content would
    silently corrupt whatever is live now. Hashing `to_srt()`'s own
    TranscriptVersion.content_hash is deliberate: content_hash is a hash
    of joined segment *text* only, computed from the original JSON, while
    the caller only ever sees this page's data as the literal bytes
    `/m/{slug}/transcript.srt` returned -- which are exactly `to_srt(this
    same segments list)`, byte for byte, no other route. Comparing
    against anything else risks a spurious mismatch from format
    differences that were never a real staleness. Refusing on a real
    mismatch is still the only safe response; the caller re-scans and
    retries with fresh indices rather than being handed a merge to
    resolve.

    Returns None if the page or its default version doesn't exist,
    `{"error": "stale", ...}` if expected_srt_hash doesn't match the
    current default's own to_srt() output, `{"error": "empty_result",
    ...}` if dropping every named index would leave zero segments
    (refused -- a transcript must never go fully empty), or
    `{"version_id": ..., "dropped": N, "kept": M}` on success.
    """
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        default_version = (
            (
                await session.execute(
                    select(TranscriptVersion).where(
                        TranscriptVersion.meeting_page_id == page.id,
                        TranscriptVersion.is_default.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )
        if default_version is None:
            return None

        current_srt_hash = hashlib.sha256(
            to_srt(default_version.segments).encode("utf-8")
        ).hexdigest()
        if current_srt_hash != expected_srt_hash:
            return {
                "error": "stale",
                "message": "The page's default transcript has changed since "
                "this repair was computed -- re-scan and retry with fresh "
                "segment indices.",
            }

        drop_set = set(drop_segment_indices)
        new_segments = [
            seg for i, seg in enumerate(default_version.segments) if i not in drop_set
        ]
        if not new_segments:
            return {
                "error": "empty_result",
                "message": "Dropping every named index would leave zero "
                "segments -- refused.",
            }

        content_hash = _content_hash(new_segments)
        existing_id = (
            await session.execute(
                select(TranscriptVersion.id).where(
                    TranscriptVersion.meeting_page_id == page.id,
                    TranscriptVersion.content_hash == content_hash,
                )
            )
        ).scalar_one_or_none()
        if existing_id is not None:
            # Already repaired (e.g. this apply run is a retry, or a
            # previous run already fixed this exact page) -- reuse the
            # existing version rather than stacking an identical one,
            # same dedup convention as ingest_resolution().
            await promote_transcript_version(session, page.id, existing_id)
            await session.commit()
            return {
                "version_id": existing_id,
                "dropped": len(drop_set),
                "kept": len(new_segments),
            }

        version = TranscriptVersion(
            meeting_page_id=page.id,
            language=default_version.language,
            source=default_version.source,
            is_default=False,
            segments=new_segments,
            transcript_warnings=default_version.transcript_warnings,
            content_hash=content_hash,
        )
        session.add(version)
        await session.flush()  # assigns version.id

        await promote_transcript_version(session, page.id, version.id)
        await _refresh_search_corpus(session, page)
        await session.commit()
        return {
            "version_id": version.id,
            "dropped": len(drop_set),
            "kept": len(new_segments),
        }


async def correct_transcript_version_warnings(
    *, slug: str, warnings: list[str], version_id: Optional[int] = None
) -> Optional[dict]:
    """Admin correction for a TranscriptVersion's `transcript_warnings` list
    -- same "public report, admin fixes" shape as
    `correct_transcript_version_language()` right below (targets the
    page's current default when `version_id` isn't given). Built 2026-08-20
    specifically to restore informational warnings (e.g. the YouTube
    auto-caption disclaimer) that `manually_promote_transcript_version()`'s
    first `clear_warnings=True` implementation had wiped outright on 6 real
    production pages before that was corrected to filter instead -- see
    its docstring. General-purpose beyond that one-time fix: any other
    future case needing a direct warnings correction (mirroring how
    `correct_transcript_version_language()` already exists for the
    language field) can reuse this rather than a new one-off.
    """
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        if version_id is not None:
            version = await session.get(TranscriptVersion, version_id)
            if version is None or version.meeting_page_id != page.id:
                return None
        else:
            version = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id,
                            TranscriptVersion.is_default.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            if version is None:
                return None

        version.transcript_warnings = warnings
        await session.commit()
        return {
            "slug": slug,
            "version_id": version.id,
            "transcript_warnings": version.transcript_warnings,
        }


async def correct_transcript_version_language(
    *, slug: str, language: str, version_id: Optional[int] = None
) -> Optional[dict]:
    """Admin correction for a wrong/mis-detected TranscriptVersion.language
    -- the "public report, admin fixes" flow decided 2026-08-09 (see
    BACKLOG_DONE.md's language-picker entry). Applies to any version's
    source, not just self-transcribed ones: a scraped caption's
    source-provided language can be just as wrong as langdetect's guess.

    Targets the page's current default version when version_id isn't
    given, since that's almost always what a reporter was actually
    looking at when they filed the report -- correcting a specific
    non-default version needs its id looked up first (e.g. via
    get_page_by_slug()'s versions list). Manages its own session/commit,
    unlike promote_transcript_version() -- this is always a standalone
    top-level admin action, never chained inside another write.
    """
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        if version_id is not None:
            version = await session.get(TranscriptVersion, version_id)
            if version is None or version.meeting_page_id != page.id:
                return None
        else:
            version = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id,
                            TranscriptVersion.is_default.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            if version is None:
                return None

        version.language = language
        await session.commit()
        return {"slug": slug, "version_id": version.id, "language": version.language}


async def correct_transcript_segment_text(
    *,
    slug: str,
    segment_index: int,
    old_text: str,
    new_text: str,
    version_id: Optional[int] = None,
) -> Optional[dict]:
    """Admin correction for a wrong word or name in one stored segment
    (WO-1964). Same targeting as `correct_transcript_version_language()`
    above: the page's current default version unless `version_id` is given.

    Why it edits in place rather than adding a new version (the shape
    `create_segment_drop_version()` uses): the search corpus is built from
    *every* version of a page, so a new version would leave the wrong
    word searchable through the old one. The history is kept anyway: each
    change is appended to that segment's own `corrections` list
    (`{"old", "new", "at"}`), inside the existing `segments` JSON, so no
    migration is needed and a later drop-segments copy carries it along.

    `content_hash` is left as it was on purpose. It is the hash of the
    text as ingested, and ingest_resolution() dedups on it, so a re-push
    of the same uncorrected transcript lands on this corrected version
    instead of creating a new one that brings the wrong word back.

    `old_text` must occur exactly once in the segment's text. That is the
    guard against a stale or wrong edit: zero matches means the text is
    not what the caller saw, more than one means the edit is ambiguous.

    Returns None if the page or version does not exist, an
    `{"error": ...}` dict for a refused edit, or the updated segment.
    """
    if not old_text:
        return {"error": "empty_old_text", "message": "old_text must not be empty."}
    if old_text == new_text:
        return {
            "error": "no_change",
            "message": "new_text is the same as old_text.",
        }

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        if page is None:
            return None

        if version_id is not None:
            version = await session.get(TranscriptVersion, version_id)
            if version is None or version.meeting_page_id != page.id:
                return None
        else:
            version = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id,
                            TranscriptVersion.is_default.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            if version is None:
                return None

        segments = list(version.segments or [])
        if segment_index < 0 or segment_index >= len(segments):
            return {
                "error": "bad_segment_index",
                "message": f"segment_index must be 0 to {len(segments) - 1}.",
            }

        segment = dict(segments[segment_index])
        text = segment.get("text") or ""
        count = text.count(old_text)
        if count != 1:
            return {
                "error": "old_text_not_unique" if count else "old_text_not_found",
                "message": f"old_text occurs {count} times in that segment; "
                "it must occur exactly once.",
                "segment_text": text,
            }

        segment["text"] = text.replace(old_text, new_text, 1)
        segment["corrections"] = [
            *(segment.get("corrections") or []),
            {
                "old": old_text,
                "new": new_text,
                "at": datetime.now(timezone.utc).isoformat(),
            },
        ]
        segments[segment_index] = segment
        # A new list object, so SQLAlchemy sees the JSON column change.
        version.segments = segments

        await session.flush()
        await _refresh_search_corpus(session, page)
        await session.commit()
        return {
            "slug": slug,
            "version_id": version.id,
            "segment_index": segment_index,
            "text": segment["text"],
            "corrections": segment["corrections"],
        }


def _last_segment_end_seconds(segments: list) -> float:
    """Latest `end` (falling back to `start`) across all segments, 0.0 for
    an empty list. Segments aren't guaranteed sorted chronologically (see
    _publish_partial_transcript's own explicit sort before storing), so
    this takes the max rather than assuming the last list entry is the
    last one chronologically."""
    if not segments:
        return 0.0
    return max(float(s.get("end", s.get("start", 0.0)) or 0.0) for s in segments)


def _looks_truncated_early(
    last_segment_end_seconds: float, probed_duration_seconds: Optional[float]
) -> bool:
    """True when a transcript's last segment ends well before the video's
    own real (ffprobed) duration -- see _EARLY_TRUNCATION_MARKER's own
    comment for the threshold and its known false-positive risk."""
    if not probed_duration_seconds or probed_duration_seconds <= 0:
        return False
    return (
        probed_duration_seconds - last_segment_end_seconds
        >= _EARLY_TRUNCATION_SHORTFALL_SECONDS
    )


async def _flag_default_transcript_if_truncated_early(
    session, page: MeetingPage, probed_duration_seconds: float
) -> None:
    """Opportunistic check, called from create_transcription_job() the
    moment a fresh, real probed video duration becomes known for a page:
    does the page's CURRENT default transcript already look like it stops
    well short of that duration -- the one truncation shape nothing else
    catches (see _EARLY_TRUNCATION_MARKER above)? No-op if there's no
    default version, it has no real content, it's already flagged with
    this marker, or it doesn't look truncated. Caller is responsible for
    committing -- this only stages the change on `session`."""
    version = (
        await session.execute(
            select(TranscriptVersion).where(
                TranscriptVersion.meeting_page_id == page.id,
                TranscriptVersion.is_default.is_(True),
            )
        )
    ).scalar_one_or_none()
    if version is None or version.content_hash == _EMPTY_CONTENT_HASH:
        return
    existing_warnings = version.transcript_warnings or []
    if any(_EARLY_TRUNCATION_MARKER in w for w in existing_warnings):
        return
    last_end = _last_segment_end_seconds(version.segments)
    if not _looks_truncated_early(last_end, probed_duration_seconds):
        return
    covered = _duration_words(last_end)
    total = _duration_words(probed_duration_seconds, attributive=True)
    version.transcript_warnings = [
        *existing_warnings,
        f"This transcript may end before the meeting did — it covers "
        f"about {covered} of what looks like a {total} recording.",
    ]


def _as_seconds(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def normalize_video_parts(raw: Any) -> Optional[list[dict[str, Any]]]:
    """The stored `MeetingPage.video_parts` list from an ingest payload's
    `video_segments` (ResolvedMeeting.video_segments, WO-79), or None when
    the meeting is one file.

    Ordered by the source's own `seq` where there is one, else by payload
    order (the same rule media_probe.probe_multi_clip_chunk_plan() uses).
    A repeated file address is kept once. `start`/`duration` pass through
    when the caller knows them and are None otherwise."""
    if not isinstance(raw, list):
        return None
    parts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip() or url in seen:
            continue
        seen.add(url)
        seq = item.get("seq")
        parts.append(
            {
                "url": url,
                "title": item.get("title") or None,
                "seq": seq if isinstance(seq, int) else None,
                "start": _as_seconds(item.get("start")),
                "duration": _as_seconds(item.get("duration")),
                "_order": index,
            }
        )
    if len(parts) < 2:
        return None
    parts.sort(key=lambda p: (p["seq"] is None, p["seq"] or 0, p["_order"]))
    for part in parts:
        del part["_order"]
    return parts


def merge_video_parts(
    incoming: list[dict[str, Any]], stored: Optional[list]
) -> list[dict[str, Any]]:
    """`incoming` with any start/duration it lacks filled from `stored`,
    matched by file address. A re-ingest from the adapter carries no
    lengths; it must not erase lengths a transcription job measured."""
    known = {
        p.get("url"): p for p in (stored or []) if isinstance(p, dict) and p.get("url")
    }
    merged = []
    for part in incoming:
        previous = known.get(part["url"]) or {}
        merged.append(
            {
                **part,
                "start": part["start"]
                if part["start"] is not None
                else previous.get("start"),
                "duration": part["duration"]
                if part["duration"] is not None
                else previous.get("duration"),
            }
        )
    return merged


def video_parts_from_chunk_plan(chunk_plan: Any) -> Optional[list[dict[str, Any]]]:
    """Files, start times and lengths from a WO-79 chunk plan, or None when
    the plan covers fewer than two files (every ordinary job).

    A plan entry is a window of one file (WO-95: a long file is cut into
    several windows), so entries are grouped by `media_url`. A file starts
    at its first window's meeting time minus that window's offset inside
    the file, and lasts until the end of its last window."""
    if not isinstance(chunk_plan, list):
        return None
    by_url: dict[str, dict[str, Any]] = {}
    for entry in chunk_plan:
        if not isinstance(entry, dict) or not entry.get("media_url"):
            continue
        start = _as_seconds(entry.get("start"))
        duration = _as_seconds(entry.get("duration"))
        media_start = _as_seconds(entry.get("media_start")) or 0.0
        if start is None or duration is None:
            return None
        url = entry["media_url"]
        part = by_url.get(url)
        if part is None:
            part = by_url[url] = {
                "url": url,
                "title": entry.get("title") or None,
                "seq": entry.get("seq") if isinstance(entry.get("seq"), int) else None,
                "start": start - media_start,
                "_end": media_start + duration,
            }
        else:
            part["start"] = min(part["start"], start - media_start)
            part["_end"] = max(part["_end"], media_start + duration)
    if len(by_url) < 2:
        return None
    parts = sorted(by_url.values(), key=lambda p: p["start"])
    for part in parts:
        part["start"] = round(part["start"], 3)
        part["duration"] = round(part.pop("_end"), 3)
    return parts


async def create_transcription_job(
    *,
    payload: dict[str, Any],
    input_url_normalized: str,
    requester_email: str,
    media_url: str,
    media_kind: str,
    probed_duration_seconds: float,
    chunk_size_seconds: int,
    skip_confirmation: bool,
    priority: int = PRIORITY_MEDIUM,
    chunk_plan: Optional[list[dict]] = None,
    auto_candidate_page_id: Optional[int] = None,
) -> dict:
    """Find-or-create the MeetingPage (a request can be the very first thing
    that ever creates a permanent page for a meeting -- the ephemeral
    resolver page doesn't require one to exist first), then create the job
    -- unless one's already active for this page, in which case that
    existing job's status is returned instead of creating a duplicate.

    `skip_confirmation` is decided by the caller (archive/main.py, after
    checking Resend audience membership) -- this function doesn't reach out
    to Resend itself, keeping external API calls out of the DB layer.
    `priority` defaults to PRIORITY_MEDIUM (every real user-submitted
    request) -- worker/main.py's auto-generation path is the one real
    caller that passes PRIORITY_LOW instead.

    `chunk_plan` (WO-79, optional): a per-clip chunk plan from
    app/platforms/media_probe.py's probe_multi_clip_chunk_plan(), for a
    meeting whose adapter found more than one real video file with no
    combined recording available (see TranscriptionJob.chunk_plan's own
    docstring). When given (and non-empty), `total_chunks` is
    `len(chunk_plan)` instead of the usual ceil(duration/chunk_size)
    windowing -- the caller is responsible for having already probed
    each clip and set `probed_duration_seconds` to their real summed
    total, same as it always sets that field from a real probe.

    Also opportunistically flags the page's *existing* default transcript
    if it looks truncated early against this freshly-probed duration (see
    _flag_default_transcript_if_truncated_early()) -- runs regardless of
    which branch below actually creates a new job, since it only depends
    on the page and the duration, not on job creation succeeding.

    `auto_candidate_page_id` (WO-1981): the page the worker's
    auto-generation picked. The re-resolve can land on a DIFFERENT page
    (a duplicate page for the same meeting). The candidate search applies
    the failure cooldown to the candidate page only, so before this check
    every job and every failure landed on the other page, the candidate
    never cooled down, and a new job was made the moment the last one was
    retired. When the landed-on page is live or cooling down, no job is
    made; a failed job is recorded on the candidate page instead, so the
    candidate cools down on the same schedule as any other failure.
    """
    async with async_session() as session:
        page, _ = await _find_or_create_page(session, payload, input_url_normalized)
        await _flag_default_transcript_if_truncated_early(
            session, page, probed_duration_seconds
        )
        # A multi-file meeting's chunk plan measures where each file starts
        # and how long it is -- exactly what the page's player needs to
        # turn a meeting time into "file 2, minute 14".
        measured_parts = video_parts_from_chunk_plan(chunk_plan)
        if measured_parts:
            page.video_parts = measured_parts

        if auto_candidate_page_id is not None and page.id != auto_candidate_page_id:
            history = (
                await session.execute(
                    select(
                        TranscriptionJob.status,
                        TranscriptionJob.updated_at,
                        TranscriptionJob.error_message,
                    )
                    .where(TranscriptionJob.meeting_page_id == page.id)
                    .order_by(TranscriptionJob.created_at.desc())
                )
            ).all()
            if _cooldown_active(
                [tuple(r) for r in history], datetime.now(timezone.utc)
            ):
                session.add(
                    TranscriptionJob(
                        meeting_page_id=auto_candidate_page_id,
                        requester_email=requester_email,
                        status="failed",
                        media_url="",
                        media_kind="video",
                        probed_duration_seconds=0,
                        chunk_size_seconds=1,
                        total_chunks=1,
                        error_message=(
                            f"This meeting resolves to another page ({page.slug}), "
                            "which already has a job running or is cooling down "
                            "after a failure."
                        ),
                        priority=PRIORITY_LOW,
                    )
                )
                await session.commit()
                return {
                    "error": "resolved_page_cooling_down",
                    "slug": page.slug,
                    "meeting_page_id": page.id,
                }

        not_expired_pending = or_(
            TranscriptionJob.status.in_(SPENDING_JOB_STATUSES),
            # A job waiting out its retry backoff is still "this page has
            # an active request in flight" -- a fresh submit during that
            # window should find the existing job, not start a second one
            # racing it once the retry fires.
            TranscriptionJob.status == "retry_scheduled",
            and_(
                TranscriptionJob.status == "pending_confirmation",
                TranscriptionJob.created_at
                >= datetime.now(timezone.utc) - PENDING_CONFIRMATION_EXPIRY,
            ),
        )
        existing = (
            (
                await session.execute(
                    select(TranscriptionJob)
                    .where(
                        TranscriptionJob.meeting_page_id == page.id, not_expired_pending
                    )
                    .order_by(TranscriptionJob.created_at.desc())
                )
            )
            .scalars()
            .first()
        )
        if existing:
            await (
                session.commit()
            )  # persist the page if it was just created, even though no job was
            return _job_dict(existing, page)

        active_spend_count = (
            (
                await session.execute(
                    select(TranscriptionJob).where(
                        TranscriptionJob.status.in_(SPENDING_JOB_STATUSES)
                    )
                )
            )
            .scalars()
            .all()
        )
        if len(active_spend_count) >= MAX_CONCURRENT_TRANSCRIPTION_JOBS:
            await session.commit()
            return {"error": "too_many_active_jobs", "slug": page.slug}

        total_chunks = (
            len(chunk_plan)
            if chunk_plan
            else math.ceil(probed_duration_seconds / chunk_size_seconds)
        )
        job = TranscriptionJob(
            meeting_page_id=page.id,
            requester_email=requester_email,
            confirmation_token=None if skip_confirmation else secrets.token_urlsafe(32),
            status="queued" if skip_confirmation else "pending_confirmation",
            media_url=media_url,
            media_kind=media_kind,
            probed_duration_seconds=probed_duration_seconds,
            chunk_size_seconds=chunk_size_seconds,
            total_chunks=total_chunks,
            priority=priority,
            chunk_plan=chunk_plan or None,
        )
        session.add(job)
        await session.commit()
        return _job_dict(job, page)


def _aware(dt: datetime) -> datetime:
    """SQLite (local dev) doesn't enforce tz-awareness on a DateTime(timezone=True)
    column, so a naive datetime can come back even though Postgres (prod)
    always returns an aware one -- treat a naive value as UTC rather than
    letting an aware-vs-naive subtraction raise. Same convention as
    app/main.py's _parse_updated_at()."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# Job states that mean work on the page is queued or underway (WO-1169).
_LIVE_JOB_STATUSES = frozenset(
    {"pending_confirmation", "queued", "in_progress", "retry_scheduled"}
)


def _cooldown_active(jobs_newest_first: list[tuple], now: datetime) -> bool:
    """The escalating-backoff decision on a page's TranscriptionJob history
    -- `jobs_newest_first` is [(status, updated_at, error_message), ...]
    ordered by created_at DESC (the error is optional: without it the
    failure counts as "Unknown"). Counts *consecutive* failures walking
    back from the most recent job, stopping at the first non-"failed" one (an older
    failure before a completed one is stale history, not part of the
    current streak). Pure so find_auto_transcription_candidate() can
    evaluate it over a batch it fetched in one query, and
    _in_auto_transcription_cooldown() over a single page.

    **A newest job of "completed" is also a cooldown, not a free pass
    (WO-45, 2026-08-23).** This used to return False there, on the
    reasoning that "a completed job means this page already has what it
    needs" -- but both callers only ever reach this function for a page
    that does NOT have a good transcript, so a page whose transcription
    genuinely succeeded and simply found no speech was re-picked
    immediately, forever. Real occurrence: five separate completed jobs,
    5/5 chunks each, on the identical page in 17 minutes (jobs 732-736,
    st-louis-park-high-school-wind-ensemble-concert -- a music concert,
    so an empty transcript is the correct and final answer), producing
    TranscriptVersions 2058-2062 and leaving the public page still
    reading "No transcript". /internal/transcript-quality-audit put 448
    pages in the `blank_transcript` bucket, i.e. that is the size of the
    population this could loop on.

    Deliberately narrow: this changes only how often such a page is
    RETRIED, not whether its transcript counts as good. A blank page
    still reads as needing a transcript everywhere else, and still comes
    back around on the max cooldown -- a government source's own captions
    really can catch up later, which is the whole reason these pages stay
    candidates at all. It just does so monthly instead of every idle
    poll.
    """
    if jobs_newest_first and jobs_newest_first[0][0] == "completed":
        return now < _aware(jobs_newest_first[0][1]) + AUTO_TRANSCRIPTION_MAX_COOLDOWN

    # WO-1169 (2026-09-29): a page whose newest job is still live is not a
    # candidate either. Without this, the idle worker's single-candidate
    # search kept returning the page the OTHER worker was already
    # transcribing (create_transcription_job() just handed back the same
    # job each time -- "created job 4782" three times in Render's log for
    # yorktown-town-ny-2026-09-15), so it never reached a second page and
    # the second worker sat idle. Not a backoff: it clears the moment the
    # job finishes or fails, and the rules above take over from there.
    if jobs_newest_first and jobs_newest_first[0][0] in _LIVE_JOB_STATUSES:
        return True

    consecutive_failures = 0
    most_recent_failed_at = None
    newest_error = None
    for status, updated_at, *rest in jobs_newest_first:
        if status != "failed":
            break
        consecutive_failures += 1
        if most_recent_failed_at is None:
            most_recent_failed_at = updated_at
            newest_error = rest[0] if rest else None

    if consecutive_failures == 0:
        return False

    # WO-2091: the newest failure's label decides the wait
    # (app/platforms/failure_labels.py). It used to double from 1 day to 30
    # and then retry monthly forever, whatever had gone wrong.
    label = label_of(newest_error)
    cooldown = retry_wait(label, consecutive_failures)
    return now < _aware(most_recent_failed_at) + cooldown


def _jobless_own_transcripts_newest_query(page_ids=None):
    """Newest `created_at` of an own ("transcribed") TranscriptVersion that
    no TranscriptionJob produced, per page -- i.e. one pushed by
    scripts/transcribe_backlog_locally.py or scripts/retranscribe_first_
    chunk.py through /internal/ingest. Selects ids and timestamps only,
    never `segments`."""
    produced_by_a_job = select(TranscriptionJob.transcript_version_id).where(
        TranscriptionJob.transcript_version_id.is_not(None)
    )
    query = select(
        TranscriptVersion.meeting_page_id, func.max(TranscriptVersion.created_at)
    ).where(
        TranscriptVersion.source == "transcribed",
        TranscriptVersion.id.not_in(produced_by_a_job),
    )
    if page_ids is not None:
        query = query.where(TranscriptVersion.meeting_page_id.in_(page_ids))
    return query.group_by(TranscriptVersion.meeting_page_id)


def _jobless_own_transcript_waiting(made_at, now: datetime) -> bool:
    """A page whose newest own transcript was made outside a job (a local
    run) waits AUTO_TRANSCRIPTION_MAX_COOLDOWN from that moment before the
    finders pick it again -- the same 30 days a page whose newest job
    COMPLETED waits (_cooldown_active(), WO-45).

    Why (Ryan's own-transcript early-end work, 2026-10-16): a page whose
    own transcript carries a "not good" marker -- now including the
    early-end warning -- stays a candidate. A cloud-made one waits 30 days
    on its job row. A locally made one has no job row, so before this the
    cloud finder picked it again at once, re-transcribed it with a smaller
    model, and promoted that over the one shown. Only the wait changes:
    whether the transcript counts as good does not."""
    return (
        made_at is not None and now < _aware(made_at) + AUTO_TRANSCRIPTION_MAX_COOLDOWN
    )


def _media_address_changed(old_url: Optional[str], new_url: Optional[str]) -> bool:
    """True when `new_url` names a different file than `old_url`: host and
    path differ. The query string is ignored, because signed hosts
    (TikiLive, CloudFront) hand out a new signature on every resolve."""
    if not old_url or not new_url:
        return False
    old, new = urlparse(old_url), urlparse(new_url)
    return (old.netloc.lower(), old.path) != (new.netloc.lower(), new.path)


async def _clear_source_gone_markers(session, meeting_page_id: int) -> None:
    version = (
        (
            await session.execute(
                select(TranscriptVersion).where(
                    TranscriptVersion.meeting_page_id == meeting_page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        )
        .scalars()
        .first()
    )
    if version is None or not version.transcript_warnings:
        return
    kept = [
        w
        for w in version.transcript_warnings
        if not any(m in w for m in _SOURCE_GONE_MARKERS)
    ]
    if kept != version.transcript_warnings:
        version.transcript_warnings = kept


async def _source_gone_resting(session, meeting_page_id: int, jobs, now) -> bool:
    """WO-2042: True while a source-gone page waits out its 180 days.
    `jobs` is the page's [(status, updated_at, ...), ...] already fetched."""
    warnings, marked_at = await _default_version_warnings_and_time(
        session, meeting_page_id
    )
    newest_job_at = max((_aware(j[1]) for j in jobs if j[1] is not None), default=None)
    return _source_gone_waiting(warnings, marked_at, newest_job_at, now)


async def _in_auto_transcription_cooldown(session, meeting_page_id: int) -> bool:
    """True if this page has failed auto/manual transcription recently
    enough that it shouldn't be tried again yet -- see
    AUTO_TRANSCRIPTION_BASE_COOLDOWN's docstring for the escalating-backoff
    reasoning and _cooldown_active() for the rule. Selects only
    status/updated_at: TranscriptionJob carries `partial_segments` (a whole
    in-progress transcript as JSON), which the previous full-entity select
    dragged along for every job of every page checked."""
    jobs = (
        await session.execute(
            select(
                TranscriptionJob.status,
                TranscriptionJob.updated_at,
                TranscriptionJob.error_message,
            )
            .where(TranscriptionJob.meeting_page_id == meeting_page_id)
            .order_by(TranscriptionJob.created_at.desc())
        )
    ).all()
    now = datetime.now(timezone.utc)
    if _cooldown_active([tuple(j) for j in jobs], now):
        return True
    if await _source_gone_resting(session, meeting_page_id, jobs, now):
        return True
    local_made = (
        await session.execute(_jobless_own_transcripts_newest_query([meeting_page_id]))
    ).first()
    return _jobless_own_transcript_waiting(local_made[1] if local_made else None, now)


async def _resting_detail(session, meeting_page_id: int) -> Optional[dict]:
    """Why this page is in cooldown, or None if it is not (WO-2002).

    Makes the same decision as _in_auto_transcription_cooldown() -- the
    same two rules over the same rows -- and also returns what decided
    it: the newest job's status, time and error, how many failures in a
    row, and the newest own transcript made outside a job. Reads no
    `partial_segments` and no `segments`."""
    jobs = (
        await session.execute(
            select(
                TranscriptionJob.status,
                TranscriptionJob.updated_at,
                TranscriptionJob.error_message,
            )
            .where(TranscriptionJob.meeting_page_id == meeting_page_id)
            .order_by(TranscriptionJob.created_at.desc())
        )
    ).all()
    now = datetime.now(timezone.utc)
    pairs = [tuple(j) for j in jobs]
    local_made = (
        await session.execute(_jobless_own_transcripts_newest_query([meeting_page_id]))
    ).first()
    local_at = local_made[1] if local_made else None
    by_jobs = _cooldown_active(pairs, now)
    by_local = _jobless_own_transcript_waiting(local_at, now)
    by_source = await _source_gone_resting(session, meeting_page_id, pairs, now)
    if not (by_jobs or by_local or by_source):
        return None
    failures = 0
    for status, *_rest in pairs:
        if status != "failed":
            break
        failures += 1
    newest = jobs[0] if jobs else None
    return {
        "rule": "job_history"
        if by_jobs
        else ("local_transcript" if by_local else "source_gone"),
        "newest_job_status": newest[0] if newest else None,
        "newest_job_at": _aware(newest[1]).isoformat() if newest else None,
        "newest_job_error": (newest[2] or "")[:300] if newest else None,
        # WO-2091: why it failed, in one label.
        "label": label_of(newest[2]) if newest and newest[0] == "failed" else None,
        "consecutive_failures": failures,
        "job_count": len(jobs),
        "local_transcript_at": _aware(local_at).isoformat() if local_at else None,
    }


async def find_auto_transcription_candidate() -> Optional[dict]:
    """Oldest-archived-first MeetingPage missing a good transcript and not
    in escalating-failure cooldown, for worker/main.py's idle-time
    auto-generation. Caller is responsible for confirming the job queue is
    completely empty before calling this -- this function only picks a
    candidate, it doesn't check that itself.

    Two light queries, no transcript data moved -- rewritten 2026-08-17
    after `pg_stat_statements` showed the previous shape (load every
    MeetingPage, then per page call _has_good_transcript() -- which
    selected the full TranscriptVersion incl. its `segments` JSON -- and
    _in_auto_transcription_cooldown()) as the #1 consumer of production
    DB time: 218,480 calls / 47 minutes, i.e. all 102MB of transcript JSON
    pulled through a 64MB-shared_buffers Postgres every 5 idle minutes to
    make one decision. Now: (1) the pages *lacking* a good default
    transcript, in SQL via _good_default_transcript_exists() -- the same
    filter shape /meetings' has_transcript=False uses -- ordered
    created_at ASC (a few hundred light rows, not 1,219 + their
    transcripts); (2) those pages' TranscriptionJob status/updated_at
    history in one query; then the cooldown rule in Python per candidate
    until one passes. Same "oldest page without a good transcript and not
    in cooldown" result as before.

    Also excludes a page carrying a confirmed YouTube permanent-failure
    transcript marker (WO-135, 2026-09-09) via
    `_youtube_permanent_transcript_failure_exists()` -- see that
    function's own docstring. Without this, every one of those pages
    would otherwise surface here forever (a `captions_disabled` page has
    zero segments, same as any other blank_transcript candidate) and the
    worker would burn a re-resolve (a real yt-dlp call from Render, the
    exact server IP YouTube blocks) and a full cooldown cycle on a page a
    real metadata check already confirmed can't be fixed that way.

    WO-1065: a page whose default TranscriptVersion already carries
    EMBEDDED_CAPTIONS_MARKER (a cheap resolve-time probe already found
    real government captions baked into the video, just not extracted
    yet) sorts ahead of the plain oldest-first order via
    `_embedded_captions_marker_exists()` -- still subject to the same
    cooldown/other filters as any other candidate, just tried first when
    eligible. `gov_id` is returned alongside the rest so
    maybe_generate_auto_job() can pin it on its ingest_resolution() call
    per CLAUDE.md's "send gov_id in every ingest payload" rule -- this is
    always the SAME page ingest_resolution() will match anyway (the
    candidate row's own id), so it can never trigger a GovernmentMismatch;
    it just avoids a passive re-resolve silently re-deriving identity.

    WO-1073: `video_url` is returned alongside the rest too, so
    `maybe_generate_auto_job()` can fall back to it (via
    `app/platforms/reresolve.py`'s `reresolve_for_transcription()`) when
    a fresh re-resolve of this page's own `source_url` fails -- see that
    module's docstring for the real Mary Esther, FL case this closes.
    `list_transcription_backlog_candidates()` already returns this field;
    this was the one candidate-search function that didn't.
    """
    async with async_session() as session:
        has_embedded_marker = _embedded_captions_marker_exists()
        candidates = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.source_url_normalized,
                    MeetingPage.platform,
                    MeetingPage.gov_id,
                    MeetingPage.video_url,
                    has_embedded_marker.label("has_embedded_marker"),
                    MeetingPage.video_format,
                )
                .where(
                    ~_good_default_transcript_exists(),
                    ~_youtube_permanent_transcript_failure_exists(),
                    ~_source_gone_waiting_exists(datetime.now(timezone.utc)),
                )
                .order_by(
                    has_embedded_marker.desc(),
                    MeetingPage.created_at.asc(),
                )
            )
        ).all()
        if not candidates:
            return None

        job_rows = (
            await session.execute(
                select(
                    TranscriptionJob.meeting_page_id,
                    TranscriptionJob.status,
                    TranscriptionJob.updated_at,
                    TranscriptionJob.error_message,
                )
                .where(TranscriptionJob.meeting_page_id.in_([c[0] for c in candidates]))
                .order_by(TranscriptionJob.created_at.desc())
            )
        ).all()
        local_made_at = dict(
            (
                await session.execute(
                    _jobless_own_transcripts_newest_query([c[0] for c in candidates])
                )
            ).all()
        )
    jobs_by_page: dict[int, list[tuple]] = {}
    for page_id, status, updated_at, error in job_rows:
        jobs_by_page.setdefault(page_id, []).append((status, updated_at, error))

    now = datetime.now(timezone.utc)
    for (
        page_id,
        slug,
        source_url,
        platform,
        gov_id,
        video_url,
        _has_embedded_marker,
        video_format,
    ) in candidates:
        if not render_may_fetch(platform, video_format, video_url):
            continue
        if _cooldown_active(jobs_by_page.get(page_id, []), now):
            continue
        if _jobless_own_transcript_waiting(local_made_at.get(page_id), now):
            continue
        return {
            "meeting_page_id": page_id,
            "slug": slug,
            "source_url": source_url,
            "platform": platform,
            "gov_id": gov_id,
            "video_url": video_url,
        }
    return None


# WO-2028 (2026-12-16): one extra try for pages resting after failed tries.
# Ryan approved sending the resting pages that have video to the idle
# Render workers. A page qualifies only if EVERY job on it was made before
# this moment, so the first job the extra try makes (or the failure it
# records) closes the door: a page that fails again goes back to the
# ordinary cooldown above and never gets a second extra try. Pages that
# start resting after this moment are not covered -- this is a one-time
# catch-up, not a new rule.
#
# WO-2050 (2026-12-23): Ryan chose "one more round, then stop" for the
# 111 pages still resting after the Dec 17 round. Moving the cutoff to
# 2026-12-24 00:00 UTC gives every resting page with a fetchable video one
# more try, whatever it got on Dec 17; the job that try makes is after the
# new cutoff, so it again closes the door. The cutoff must stay at or
# before the deploy time: a cutoff in the future would let a page made
# eligible by a failed try be offered again on every pass until then.
SECOND_CHANCE_CUTOFF = datetime(2026, 12, 24, tzinfo=timezone.utc)


# Media the Render workers must never pick or fetch (WO-2028, widened to
# every worker pick path by WO-2041; the list moved to app/platforms/lanes.py
# in WO-2091, so every entry point reads the same one): only the drip Mac
# fetches YouTube (CLAUDE.md), Vimeo challenges Render's IP (the Mac's Vimeo lane owns
# it), and Viebit's robots.txt forbids us. Checked against video_format,
# platform and the stored video_url's host, because a page can carry the
# embed under any one of the three. These pages stay listed for the drip
# lanes; only the cloud worker skips them.
def render_may_fetch(platform, video_format, video_url) -> bool:
    """False when the page's stored media is one the Render workers can
    never read (see app/platforms/lanes.py). A page with no stored video_url
    passes: its re-resolve may still find a readable file."""
    return lane_for(platform, video_format, video_url) == RENDER


def _second_chance_media_ok(platform, video_format, video_url) -> bool:
    """True when the stored video is one the extra try may fetch: it needs a
    stored video, render_may_fetch(), and no PDF (a PDF is not a recording)."""
    if not video_url or (video_format or "").lower() == "pdf":
        return False
    return render_may_fetch(platform, video_format, video_url)


def _second_chance_due(jobs_newest_first: list[tuple], now: datetime) -> bool:
    """`jobs_newest_first` is [(status, updated_at, created_at), ...]. Due
    when the page rests under the job-history rule, its newest job FAILED
    (not completed: a finished try that found no speech is an answer), and
    no job was made on or after SECOND_CHANCE_CUTOFF (that job would be the
    extra try itself)."""
    if not jobs_newest_first or jobs_newest_first[0][0] != "failed":
        return False
    if any(_aware(j[2]) >= SECOND_CHANCE_CUTOFF for j in jobs_newest_first):
        return False
    return _cooldown_active([(j[0], j[1]) for j in jobs_newest_first], now)


async def list_second_chance_candidates(limit: int = 8) -> list[dict]:
    """Resting pages owed their one extra try (WO-2028), oldest page first.

    Same candidate shape as find_auto_transcription_candidate(), so
    worker/main.py runs them through the same _generate_one_candidate()
    gate. Same light queries too (no `segments`, no `partial_segments`).
    Skips a page waiting on a locally made transcript, and every page
    _second_chance_media_ok() or _second_chance_due() turns down."""
    async with async_session() as session:
        pages = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.source_url_normalized,
                    MeetingPage.platform,
                    MeetingPage.gov_id,
                    MeetingPage.video_url,
                    MeetingPage.video_format,
                )
                .where(
                    MeetingPage.video_url.is_not(None),
                    ~_good_default_transcript_exists(),
                    ~_youtube_permanent_transcript_failure_exists(),
                    ~_source_gone_waiting_exists(datetime.now(timezone.utc)),
                )
                .order_by(MeetingPage.created_at.asc())
            )
        ).all()
        pages = [p for p in pages if _second_chance_media_ok(p[3], p[6], p[5])]
        if not pages:
            return []
        ids = [p[0] for p in pages]
        job_rows = (
            await session.execute(
                select(
                    TranscriptionJob.meeting_page_id,
                    TranscriptionJob.status,
                    TranscriptionJob.updated_at,
                    TranscriptionJob.created_at,
                )
                .where(TranscriptionJob.meeting_page_id.in_(ids))
                .order_by(TranscriptionJob.created_at.desc())
            )
        ).all()
        local_made_at = dict(
            (await session.execute(_jobless_own_transcripts_newest_query(ids))).all()
        )
    jobs_by_page: dict[int, list[tuple]] = {}
    for page_id, status, updated_at, created_at in job_rows:
        jobs_by_page.setdefault(page_id, []).append((status, updated_at, created_at))

    now = datetime.now(timezone.utc)
    out = []
    for page_id, slug, source_url, platform, gov_id, video_url, _vf in pages:
        if not _second_chance_due(jobs_by_page.get(page_id, []), now):
            continue
        if _jobless_own_transcript_waiting(local_made_at.get(page_id), now):
            continue
        out.append(
            {
                "meeting_page_id": page_id,
                "slug": slug,
                "source_url": source_url,
                "platform": platform,
                "gov_id": gov_id,
                "video_url": video_url,
            }
        )
        if len(out) >= limit:
            break
    return out


async def create_failed_auto_transcription_job(
    *, meeting_page_id: int, requester_email: str, error_message: str
) -> dict:
    """Records a failed auto-generation attempt (re-resolve failed, no
    media found, or the feasibility check itself failed) as a real, already-
    failed TranscriptionJob row -- deliberately reuses the exact same table
    and escalating-cooldown mechanism a real chunk-processing failure uses,
    rather than a separate "skip list", so a candidate that can't actually
    be transcribed doesn't get re-probed on every single auto-generation
    check until its cooldown catches up too."""
    async with async_session() as session:
        job = TranscriptionJob(
            meeting_page_id=meeting_page_id,
            requester_email=requester_email,
            status="failed",
            media_url="",
            media_kind="video",
            probed_duration_seconds=0,
            chunk_size_seconds=1,
            total_chunks=1,
            error_message=error_message,
            priority=PRIORITY_LOW,
        )
        session.add(job)
        await session.commit()
        return {"job_id": job.id, "status": job.status}


async def confirm_transcription_job(token: str) -> Optional[dict]:
    """Flips a first-time requester's job from pending_confirmation to
    queued once they click the link in their confirmation email. Returns
    None if the token doesn't match any job still awaiting confirmation
    (already confirmed, expired, or never existed) -- the caller shows a
    generic "link invalid or already used" message either way, not
    distinguishing which, same reasoning as the admin/internal routes'
    404-not-401 pattern elsewhere in this codebase."""
    async with async_session() as session:
        job = (
            (
                await session.execute(
                    select(TranscriptionJob).where(
                        TranscriptionJob.confirmation_token == token,
                        TranscriptionJob.status == "pending_confirmation",
                        TranscriptionJob.created_at
                        >= datetime.now(timezone.utc) - PENDING_CONFIRMATION_EXPIRY,
                    )
                )
            )
            .scalars()
            .first()
        )
        if job is None:
            return None
        job.status = "queued"
        job.confirmation_token = None
        page = await session.get(MeetingPage, job.meeting_page_id)
        await session.commit()
        return _job_dict(job, page)


# How many jobs one claim_next_chunk() call may retire for abandoned
# claims before giving up for this poll. Only bounds the loop; in practice
# it is 0 or 1.
_MAX_ABANDONED_JOBS_PER_CLAIM = 5
ABANDONED_CLAIM_ERROR = (
    "The worker stopped partway through this chunk without reporting "
    "(likely out of memory or a crash)."
)


async def _count_abandoned_claim(session, job, now) -> bool:
    """Record a stale claim on `job` as one failed chunk attempt (WO-1980).
    Returns True when that used up the job's failure budget, so the job is
    no longer claimable now ("failed", or "retry_scheduled" for a reader's
    own request with retries left), the same outcomes report_chunk_result()
    gives a chunk that reports an error."""
    job.consecutive_chunk_failures += 1
    job.error_message = ABANDONED_CLAIM_ERROR
    job.failure_history = [
        *job.failure_history,
        {
            "chunk_index": job.chunks_completed,
            "error": ABANDONED_CLAIM_ERROR,
            "at": now.isoformat(),
        },
    ]
    if job.consecutive_chunk_failures < MAX_CONSECUTIVE_CHUNK_FAILURES:
        return False
    job.claimed_at = None
    job.last_progress_at = now
    if job.priority >= PRIORITY_MEDIUM and job.retry_count < MAX_JOB_RETRIES:
        job.retry_count += 1
        job.status = "retry_scheduled"
        job.next_retry_at = now + min(
            JOB_RETRY_BASE_DELAY * (2 ** (job.retry_count - 1)),
            JOB_RETRY_MAX_DELAY,
        )
        job.consecutive_chunk_failures = 0
    else:
        job.status = "failed"
        await _publish_partial_transcript(session, job)
    return True


async def claim_next_chunk() -> Optional[dict]:
    """Atomically claims the oldest queued/in_progress job with no live
    claim, marking it in_progress and stamping claimed_at so a second
    concurrent caller won't also pick it up. The staleness window
    (STALE_CLAIM_AFTER) exists for a crashed/restarted worker process.

    Genuine multi-worker concurrency (several worker processes/replicas
    calling this at once, to use more than one CPU -- see BACKLOG.md's
    "Render worker plan sizing" follow-up) is now real, not hypothetical,
    so the SELECT below takes `FOR UPDATE SKIP LOCKED` on Postgres: two
    concurrent transactions each lock the row they're about to claim, so
    neither can select a row the other is mid-claim on, and SKIP LOCKED
    means a caller that would've collided just falls through to the next
    candidate instead of blocking on the lock. Without this, the previous
    plain SELECT-then-UPDATE had a real TOCTOU window where two processes
    could both read the same row before either committed. Same dialect
    gate as _fts_available() -- SQLite (dev/CI) doesn't support SKIP
    LOCKED, and doesn't need to: nothing there runs more than one process
    against the same DB file.
    """
    now = datetime.now(timezone.utc)
    stale_before = now - STALE_CLAIM_AFTER

    async with async_session() as session:
        stmt = (
            select(TranscriptionJob)
            .where(
                or_(
                    TranscriptionJob.status.in_(("queued", "in_progress")),
                    and_(
                        TranscriptionJob.status == "retry_scheduled",
                        TranscriptionJob.next_retry_at <= now,
                    ),
                ),
                (TranscriptionJob.claimed_at.is_(None))
                | (TranscriptionJob.claimed_at < stale_before),
            )
            .order_by(
                TranscriptionJob.priority.desc(),
                TranscriptionJob.created_at.asc(),
            )
            .limit(1)
        )
        if session.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        # A stale claim means the worker that held this job stopped
        # mid-chunk without reporting: a crash, an out-of-memory kill or a
        # redeploy. Count that as a chunk failure. Without this, a chunk
        # that kills its worker every time is reclaimed forever, and the
        # pool crash-loops on it. On 2026-11-07/08 job 12410's last chunk
        # did exactly that every ~7 minutes until Render suspended both
        # workers (WO-1980). A job that reaches the failure limit this way
        # gets the same retry/fail outcome as one whose chunks report
        # errors, and the claim moves on to the next job.
        for _ in range(_MAX_ABANDONED_JOBS_PER_CLAIM + 1):
            job = (await session.execute(stmt)).scalars().first()
            if job is None:
                await session.commit()
                return None
            if job.claimed_at is None or not await _count_abandoned_claim(
                session, job, now
            ):
                break
            await session.commit()
        else:
            return None

        job.status = "in_progress"
        job.claimed_at = now
        job.next_retry_at = None
        page = await session.get(MeetingPage, job.meeting_page_id)
        await session.commit()

        return {
            "job_id": job.id,
            "meeting_page_id": job.meeting_page_id,
            "source_url": page.source_url_normalized if page else None,
            "platform": page.platform if page else None,
            "media_url": job.media_url,
            "chunk_index": job.chunks_completed,  # next chunk to process
            "total_chunks": job.total_chunks,
            "chunk_size_seconds": job.chunk_size_seconds,
            "probed_duration_seconds": job.probed_duration_seconds,
            # WO-79: None for every ordinary single-video job -- see
            # TranscriptionJob.chunk_plan's own docstring and
            # worker/main.py's process_next_chunk() for the caller that
            # uses this instead of chunk_size_seconds-windowed math when
            # it's set.
            "chunk_plan": job.chunk_plan,
            # Every segment persisted by a prior chunk of this same job --
            # the worker needs this to detect a seam-duplicate at this
            # chunk's own boundary (worker/segment_utils.py's
            # count_seam_overlap_segments(), see its own docstring for
            # why -- confirmed live 2026-08-16, see BACKLOG_DONE.md)
            # before it ever calls report_chunk_result().
            "partial_segments": job.partial_segments,
            # WO-2042: how many times in a row this same chunk has failed.
            # worker/main.py's source-end check acts only on a repeat.
            "consecutive_chunk_failures": job.consecutive_chunk_failures,
        }


async def heartbeat_claim(job_id: int) -> bool:
    """Refresh a claim's `claimed_at` so a chunk that is genuinely still
    being worked on is never mistaken for a crashed worker's abandoned
    row. Returns whether anything was updated.

    This is what makes STALE_CLAIM_AFTER mean "the worker stopped"
    instead of "this is taking a while" -- see that constant's own
    comment for the double-claim bug it closes, and worker/main.py's
    `_keeping_claim_alive()` for the caller that drives it.

    Only touches a row still marked `in_progress`: a job that finished,
    failed, or was rescheduled while a heartbeat was in flight must not
    be dragged back into looking claimed. The return value lets the
    caller notice that and stop, though it deliberately does not treat it
    as an error -- losing a race with your own completion is normal.

    Cheap by construction: one indexed UPDATE by primary key, no blob
    columns touched, once a minute per in-flight job.
    """
    async with async_session() as session:
        result = await session.execute(
            update(TranscriptionJob)
            .where(
                TranscriptionJob.id == job_id,
                TranscriptionJob.status == "in_progress",
            )
            .values(claimed_at=datetime.now(timezone.utc))
        )
        await session.commit()
        return bool(result.rowcount)


async def report_chunk_result(
    job_id: int,
    *,
    success: bool,
    shifted_segments: Optional[list] = None,
    drop_previous_tail: int = 0,
    error: Optional[str] = None,
    chunk_index: Optional[int] = None,
    finished_transcript_warnings: Optional[list] = None,
    source_ended: bool = False,
    recording_silent: bool = False,
) -> dict:
    """Called by the worker after attempting one chunk. On success, appends
    already-offset segments and advances progress; if that was the last
    chunk, finalizes the job (writes the TranscriptVersion, promotes it,
    caller -- archive/main.py -- sends the completion email afterward using
    this function's returned `completed`/`transcript_version_id`). On
    failure, counts toward MAX_CONSECUTIVE_CHUNK_FAILURES before doing
    anything further -- a single flaky chunk (transient network blip)
    shouldn't fail an otherwise-fine multi-hour job.

    Once that budget's exhausted, a real user-priority job (priority >=
    PRIORITY_MEDIUM) with retries left gets rescheduled (status
    "retry_scheduled", see MAX_JOB_RETRIES/JOB_RETRY_BASE_DELAY's own
    comment) rather than failed outright -- added 2026-08-19 after a real
    case where the exact same source succeeded on a later manual re-run,
    meaning the original failure wasn't the source being genuinely broken.
    A PRIORITY_LOW auto-generated job, or a user job that's used up its
    retries, still goes straight to "failed" -- the terminal outcome
    worker/main.py's failure email (now actually reachable, see that
    module's own note) fires on. **A terminal failure now publishes
    whatever chunks did finish** (2026-08-24) rather than discarding
    them -- see _publish_partial_transcript(), and note the job status
    stays "failed", which that function depends on.

    `chunk_index` (optional, for the failure_history entry only -- callers
    written before 2026-08-19 that omit it still work, just with a null
    chunk_index in that one history entry).

    `drop_previous_tail` (default 0, a pure no-op -- existing callers/tests
    are unaffected): the caller (worker/main.py) has already compared this
    chunk's own segments against the job's previously-persisted
    `partial_segments` (via worker/segment_utils.py's
    count_seam_overlap_segments(), using the `partial_segments` claim_next_
    chunk() now returns) and found this many trailing entries there are a
    real seam-duplicate of what `shifted_segments` is about to restate --
    see that function's own docstring for the confirmed root cause. They're
    dropped here, right before the new segments are appended, so a fixed
    HLS chunk-boundary duplicate never reaches a real TranscriptVersion.

    `finished_transcript_warnings` (default None, a no-op): warnings the
    worker worked out for the FINISHED transcript before reporting its last
    chunk, added to the new version's `transcript_warnings` only when this
    call completes the job. Today that is the own-transcript early-end
    warning (`app/platforms/coverage_check.own_transcript_early_end_
    warning()`). It is computed in the worker, not here, because it samples
    the tail of the audio with ffmpeg, which must not run inside this DB
    session.

    `source_ended` (WO-2042, default False): the worker found that the
    media file ends inside this chunk (worker/main.py's
    _source_ends_in_chunk()), so this successful chunk is the last one
    there will ever be. The job's total_chunks is cut to match and the job
    finishes now, instead of failing the chunks after it on every try.

    `recording_silent` (WO-2051, default False): the worker sampled the
    whole recording and every sample is silent (coverage_check.
    recording_is_silent()). The job finishes now, whatever chunks are left,
    and the new version carries NO_SOUND_WARNING. The note is only added
    when there is no transcript text.
    """
    async with async_session() as session:
        job = await session.get(TranscriptionJob, job_id)
        if job is None:
            return {"error": "job_not_found"}

        job.claimed_at = None  # release the claim regardless of outcome
        # WO-936: real activity happened (a chunk was attempted and this
        # call is reporting its outcome), whether it succeeded or failed
        # -- see TranscriptionJob.last_progress_at's own docstring for why
        # this, and only this, is what list_stuck_transcription_jobs()
        # trusts as "not stuck".
        job.last_progress_at = datetime.now(timezone.utc)

        if not success:
            partial_version_id = None
            job.consecutive_chunk_failures += 1
            job.error_message = error
            job.failure_history = [
                *job.failure_history,
                {
                    "chunk_index": chunk_index,
                    "error": error,
                    "at": datetime.now(timezone.utc).isoformat(),
                },
            ]
            if job.consecutive_chunk_failures >= MAX_CONSECUTIVE_CHUNK_FAILURES:
                if (
                    job.priority >= PRIORITY_MEDIUM
                    and job.retry_count < MAX_JOB_RETRIES
                ):
                    job.retry_count += 1
                    delay = min(
                        JOB_RETRY_BASE_DELAY * (2 ** (job.retry_count - 1)),
                        JOB_RETRY_MAX_DELAY,
                    )
                    job.status = "retry_scheduled"
                    job.next_retry_at = datetime.now(timezone.utc) + delay
                    job.consecutive_chunk_failures = 0  # fresh budget for the retry
                else:
                    job.status = "failed"
                    # Terminal, so the chunks this job did finish are all
                    # anyone will ever get from it -- publish them rather
                    # than leaving them stranded in partial_segments (see
                    # _publish_partial_transcript()). Deliberately NOT on
                    # the retry_scheduled branch above: that job resumes
                    # from chunks_completed and is expected to finish.
                    partial_version_id = await _publish_partial_transcript(session, job)
            await session.commit()
            return {
                "status": job.status,
                "consecutive_chunk_failures": job.consecutive_chunk_failures,
                "retry_count": job.retry_count,
                "next_retry_at": job.next_retry_at.isoformat()
                if job.next_retry_at
                else None,
                # Non-None only on a terminal failure that salvaged
                # something -- worker/main.py's failure email uses it to
                # tell the requester there is real transcript waiting for
                # them instead of only that we failed.
                "partial_transcript_version_id": partial_version_id,
            }

        job.consecutive_chunk_failures = 0
        kept_previous = (
            job.partial_segments[: len(job.partial_segments) - drop_previous_tail]
            if drop_previous_tail
            else job.partial_segments
        )
        job.partial_segments = [*kept_previous, *(shifted_segments or [])]
        job.chunks_completed += 1
        if recording_silent or (source_ended and not job.chunk_plan):
            job.total_chunks = job.chunks_completed

        if job.chunks_completed >= job.total_chunks:
            language = detect_language_from_texts(
                s["text"] for s in job.partial_segments
            )
            # Real, confirmed gap closed 2026-08-16 (Port Coquitlam, BC --
            # see BACKLOG_DONE.md and archive/utils/transcription_quality.py's
            # own docstring): a Whisper-produced transcript had no equivalent
            # of the scraped-caption path's is_likely_garbled() check before
            # this version went live. Applied here, once, on the full
            # finished transcript -- covers both a real user-submitted job
            # and the worker's own idle-time auto-generated ones, the one
            # place both actually finish.
            #
            # WO-2042: a short loop is collapsed to its first cue and the
            # rest re-scored (see trim_short_repetition_loops()), so the
            # stored segments can be a few cues shorter than partial_segments.
            stored_segments, hallucination_warnings = trim_short_repetition_loops(
                job.partial_segments
            )
            # WO-2042: a 180-day re-check of a silent recording that again
            # finds no speech keeps its "no sound" note, so the page does
            # not drop back to the 30-day cycle.
            kept_notes = []
            if _content_hash(stored_segments) == _EMPTY_CONTENT_HASH:
                previous_warnings, _ = await _default_version_warnings_and_time(
                    session, job.meeting_page_id
                )
                kept_notes = [
                    w for w in (previous_warnings or []) if _NO_SOUND_MARKER in w
                ]
                if recording_silent and not kept_notes:
                    kept_notes = [NO_SOUND_WARNING]
            version = TranscriptVersion(
                meeting_page_id=job.meeting_page_id,
                language=language,
                source="transcribed",
                is_default=False,  # promote_transcript_version sets the real default below
                segments=sorted(stored_segments, key=lambda s: s["start"]),
                transcript_warnings=[
                    *hallucination_warnings,
                    *(finished_transcript_warnings or []),
                    *kept_notes,
                ],
                content_hash=_content_hash(stored_segments),
            )
            session.add(version)
            await session.flush()  # assigns version.id
            await promote_transcript_version(session, job.meeting_page_id, version.id)
            job.transcript_version_id = version.id
            job.status = "completed"
            page = await session.get(MeetingPage, job.meeting_page_id)
            if page is not None:
                if not page.date:
                    # WO-2068: our own transcript can be the first thing
                    # that states the date ("Today is May 6th, 2025").
                    page.date = best_meeting_date(
                        platform=page.platform,
                        found=None,
                        title=page.title,
                        source_url=page.source_url_normalized,
                        video_url=page.video_url,
                        segments=stored_segments,
                        latest=page.created_at.date().isoformat()
                        if page.created_at
                        else None,
                    )
                # The finished transcript must become searchable -- see
                # _refresh_search_corpus()'s docstring for the real gap
                # this closes.
                await _refresh_search_corpus(session, page)
            await session.commit()
            return {
                "status": "completed",
                "transcript_version_id": version.id,
                "meeting_page_slug": page.slug if page else None,
                "meeting_page_title": page.title if page else None,
            }

        await session.commit()
        return {
            "status": "in_progress",
            "chunks_completed": job.chunks_completed,
            "total_chunks": job.total_chunks,
        }


async def backfill_meeting_dates(
    *,
    dry_run: bool = True,
    after_id: int = 0,
    limit: int = 200,
    platform: Optional[str] = None,
    only_ids: Optional[Set[int]] = None,
) -> dict:
    """Recompute MeetingPage.date on stored pages with best_meeting_date()
    (WO-2068), one bounded batch at a time: `id > after_id`, at most `limit`
    pages. Recompute-only like clear_future_meeting_dates(): it never takes
    a date from the caller, never blanks one, and never touches the slug.

    A transcript is read only for a page with no date that its title and
    file name cannot fill, so most rows cost no `segments` read.
    """
    conditions = [MeetingPage.id > after_id]
    if platform:
        conditions.append(MeetingPage.platform == platform)
    if only_ids is not None:
        conditions.append(MeetingPage.id.in_(sorted(only_ids)))
    changes: list[dict] = []
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.platform,
                    MeetingPage.date,
                    MeetingPage.title,
                    MeetingPage.source_url_normalized,
                    MeetingPage.video_url,
                    MeetingPage.created_at,
                )
                .where(*conditions)
                .order_by(MeetingPage.id)
                .limit(limit)
            )
        ).all()
        for row in rows:
            known = dict(
                platform=row.platform,
                found=row.date,
                title=row.title,
                source_url=row.source_url_normalized,
                video_url=row.video_url,
                latest=row.created_at.date().isoformat() if row.created_at else None,
            )
            new_date = best_meeting_date(**known)
            source = "title or file name"
            if not new_date:
                segments = await session.scalar(
                    select(TranscriptVersion.segments).where(
                        TranscriptVersion.meeting_page_id == row.id,
                        TranscriptVersion.is_default.is_(True),
                    )
                )
                new_date = best_meeting_date(**known, segments=segments or [])
                source = "transcript"
            if not new_date or new_date == row.date:
                continue
            changes.append(
                {
                    "meeting_page_id": row.id,
                    "slug": row.slug,
                    "platform": row.platform,
                    "title": row.title,
                    "old_date": row.date,
                    "new_date": new_date,
                    "source": source,
                }
            )
        if not dry_run and changes:
            for change in changes:
                page = await session.get(MeetingPage, change["meeting_page_id"])
                if page is not None:
                    page.date = change["new_date"]
            await session.commit()
    return {
        "dry_run": dry_run,
        "checked": len(rows),
        "changed_count": len(changes),
        "changes": changes,
        "next_after_id": rows[-1].id if len(rows) == limit else None,
    }


async def set_meeting_dates(items: list[dict], *, dry_run: bool = True) -> dict:
    """Store a date a person has checked, for the pages whose own title or
    file name states a wrong one (WO-2074), so backfill_meeting_dates()
    cannot fix them.

    Each item is `{"meeting_page_id", "old_date", "new_date"}`. An item is
    refused, and the others still go through, when the page is missing, its
    stored date is no longer `old_date`, `new_date` is not a real YYYY-MM-DD
    date, or it falls after the day the page was made (with one day of room,
    since the clock is UTC). Never blanks a date and never touches the slug.
    """
    changes: list[dict] = []
    refused: list[dict] = []
    async with async_session() as session:
        for item in items:
            page_id = item["meeting_page_id"]
            old_date = item.get("old_date") or None
            page = await session.get(MeetingPage, page_id)
            try:
                new_day = datetime.strptime(item["new_date"], "%Y-%m-%d").date()
            except ValueError:
                new_day = None
            reason = None
            if page is None:
                reason = "no such page"
            elif new_day is None or new_day.isoformat() != item["new_date"]:
                reason = "new_date is not a YYYY-MM-DD date"
            elif (page.date or None) != old_date:
                reason = f"stored date is {page.date}, not {old_date}"
            elif new_day > (
                page.created_at or datetime.now(timezone.utc)
            ).date() + timedelta(days=1):
                reason = "new_date is after the page was made"
            if reason:
                refused.append({"meeting_page_id": page_id, "reason": reason})
                continue
            if item["new_date"] == old_date:
                continue
            changes.append(
                {
                    "meeting_page_id": page_id,
                    "slug": page.slug,
                    "title": page.title,
                    "old_date": page.date,
                    "new_date": item["new_date"],
                }
            )
            if not dry_run:
                page.date = item["new_date"]
        if not dry_run and changes:
            await session.commit()
    return {
        "dry_run": dry_run,
        "changed_count": len(changes),
        "changes": changes,
        "refused": refused,
    }


async def list_stuck_transcription_jobs(
    *, threshold: timedelta = STUCK_JOB_THRESHOLD
) -> list[dict]:
    """A claimed job (status "in_progress") that has reported neither a
    finished nor a failed chunk in `threshold` -- the shared detector for
    two real, previously-invisible failure shapes (BACKLOG.md /
    BACKLOG_DONE.md, WO-936):

    1. **An OOM-killed chunk.** Render kills the worker process before
       report_chunk_result() ever runs, so nothing is written anywhere --
       claimed_at simply goes stale after STALE_CLAIM_AFTER and the same
       chunk is silently re-claimed, as if nothing happened. If the OOM
       is deterministic for that source, this loops: job 1419
       (2026-09-02) OOMed roughly 40 times over 3.5 hours, invisible to
       every check that existed at the time.
    2. **A wedged transcription call.** worker/main.py's heartbeat
       refreshes claimed_at every 60s regardless of real progress
       (WO-57), so a hung faster-whisper call (unbounded -- see
       CLAIM_HEARTBEAT_SECONDS' own comment on why there's no timeout on
       that half) keeps claim_next_chunk() from ever reclaiming the job,
       pinning it in_progress with no error and no failure email.

    Both look identical from here: the job stays "in_progress" and its
    own last real activity (last_progress_at, set only inside
    report_chunk_result() -- never by the heartbeat, which is the whole
    point) stops moving. Coalesced with created_at because the column is
    nullable (added by migration after real jobs already existed) -- a
    job whose column is still unset from before that migration is read
    as "no progress since it was created", not as having no age at all.

    Deliberately narrow to status == "in_progress" (a claim actually held
    right now). A "queued"/"retry_scheduled" job sitting a long time
    while the whole pool is idle is a different, already-covered signal
    -- archive/utils/email.py's send_worker_daily_report() already warns
    when cumulative_chunks_completed_all_time is flat while active_jobs
    > 0 (2026-08-28), which catches the whole pool going dead. This
    catches the complementary case: one job wedged while the rest of the
    pool keeps moving fine, which that pool-wide check cannot see (named
    explicitly as the same blind spot in BACKLOG.md's WO-57 heartbeat
    entry).
    """
    cutoff = datetime.now(timezone.utc) - threshold
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    TranscriptionJob.id,
                    TranscriptionJob.chunks_completed,
                    TranscriptionJob.total_chunks,
                    TranscriptionJob.claimed_at,
                    TranscriptionJob.last_progress_at,
                    TranscriptionJob.created_at,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.platform,
                    MeetingPage.source_url_normalized,
                )
                .join(MeetingPage, MeetingPage.id == TranscriptionJob.meeting_page_id)
                .where(
                    TranscriptionJob.status == "in_progress",
                    func.coalesce(
                        TranscriptionJob.last_progress_at,
                        TranscriptionJob.created_at,
                    )
                    < cutoff,
                )
                .order_by(TranscriptionJob.id.asc())
            )
        ).all()

    now = datetime.now(timezone.utc)
    stuck = []
    for r in rows:
        last_progress = _aware(r.last_progress_at or r.created_at)
        stuck.append(
            {
                "job_id": r.id,
                "slug": r.slug,
                "title": r.title,
                "platform": r.platform,
                "source_url": r.source_url_normalized,
                "chunks_completed": r.chunks_completed,
                "total_chunks": r.total_chunks,
                "claimed_at": r.claimed_at.isoformat() if r.claimed_at else None,
                "last_progress_at": r.last_progress_at.isoformat()
                if r.last_progress_at
                else None,
                "stalled_for": _duration_words((now - last_progress).total_seconds()),
            }
        )
    return stuck


def _job_dict(job: TranscriptionJob, page: Optional[MeetingPage]) -> dict:
    return {
        "job_id": job.id,
        "status": job.status,
        "chunks_completed": job.chunks_completed,
        "total_chunks": job.total_chunks,
        "meeting_page_slug": page.slug if page else None,
        "meeting_page_title": page.title if page else None,
        "error_message": job.error_message,
        # Only meaningful to internal (token-gated) callers -- app/main.py's
        # public status-poll proxy strips this before it ever reaches a
        # browser, no reason to echo a viewer's own email back to them.
        "requester_email": job.requester_email,
        # WO-1979: worker/main.py reads this to skip the per-job requester
        # emails for self-generated (PRIORITY_LOW) jobs.
        "priority": job.priority,
        # Real bug fixed 2026-08-11: this was missing entirely, so
        # worker/main.py's _send_completion_email() always looked up
        # None and every completion email's transcript excerpt rendered
        # empty -- the data already exists on the model (set in
        # report_chunk_result() above), it just never got surfaced here.
        "transcript_version_id": job.transcript_version_id,
        # Added 2026-08-19 for worker/main.py's admin failure alert (see
        # email.send_admin_job_failure_alert()) -- source_url is the
        # original government meeting URL, distinct from meeting_page_slug
        # (this app's own /m/ page).
        "source_url": page.source_url_normalized if page else None,
        "retry_count": job.retry_count,
        "failure_history": job.failure_history,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        # How much of the meeting this job actually transcribed, and how
        # long the meeting is -- added 2026-08-24 so worker/main.py's
        # failure email can tell a requester what they *did* get when a
        # partial transcript was published (see
        # _publish_partial_transcript()). Facts about the meeting's own
        # video, nothing requester-specific, so no stripping needed on
        # app/main.py's public status-poll proxy.
        "probed_duration_seconds": job.probed_duration_seconds,
        "transcribed_seconds": min(
            float(job.chunks_completed * job.chunk_size_seconds),
            float(job.probed_duration_seconds or 0) or float("inf"),
        ),
    }


async def get_transcription_job_status(job_id: int) -> Optional[dict]:
    async with async_session() as session:
        job = await session.get(TranscriptionJob, job_id)
        if job is None:
            return None
        page = await session.get(MeetingPage, job.meeting_page_id)
        return _job_dict(job, page)


async def get_confirmation_token(job_id: int) -> Optional[str]:
    """Deliberately separate from _job_dict() (which never includes the
    token) -- the only caller is archive/main.py's create-job endpoint,
    immediately after creating a pending_confirmation job, solely to build
    the emailed confirm link. Never returned to any other caller."""
    async with async_session() as session:
        job = await session.get(TranscriptionJob, job_id)
        return job.confirmation_token if job else None


# --- Saved meetings/searches (accounts phase 1, Clerk-backed) ----------
#
# clerk_user_id is Clerk's own stable user id -- this module never sees or
# stores an email address for accounts; Clerk holds that. See
# app/utils/clerk_auth.py / archive/utils/clerk_auth.py for verification,
# and app/main.py's /api/clerk/webhook for the account-deletion cascade
# that makes delete_account_data() below the entire right-to-deletion
# story on our side.


async def is_meeting_saved(clerk_user_id: str, meeting_page_id: int) -> bool:
    """For the correct initial "Save this meeting" vs. "Saved" button
    state on page load -- called only when a request already has a
    verified Clerk session (see archive/main.py's meeting_page() route),
    so an anonymous visitor never pays this query at all."""
    async with async_session() as session:
        existing = (
            (
                await session.execute(
                    select(SavedItem.id).where(
                        SavedItem.clerk_user_id == clerk_user_id,
                        SavedItem.item_type == "saved_meeting",
                        SavedItem.meeting_page_id == meeting_page_id,
                    )
                )
            )
            .scalars()
            .first()
        )
        return existing is not None


async def save_meeting(clerk_user_id: str, slug: str) -> Optional[dict]:
    """Saves a meeting to this account, keyed by its slug. Returns the
    saved item as a dict, or None if no meeting with that slug exists (the
    route turns that into a 404). Idempotent -- saving an already-saved
    meeting just returns the existing row, never creates a second one."""
    async with async_session() as session:
        meeting_page_id = (
            (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            )
            .scalars()
            .first()
        )
        if meeting_page_id is None:
            return None

        existing = (
            (
                await session.execute(
                    select(SavedItem).where(
                        SavedItem.clerk_user_id == clerk_user_id,
                        SavedItem.item_type == "saved_meeting",
                        SavedItem.meeting_page_id == meeting_page_id,
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing:
            item = existing
        else:
            item = SavedItem(
                clerk_user_id=clerk_user_id,
                item_type="saved_meeting",
                meeting_page_id=meeting_page_id,
            )
            session.add(item)
            await session.commit()
            await session.refresh(item)

        return {
            "id": item.id,
            "item_type": item.item_type,
            "meeting_page_id": item.meeting_page_id,
        }


async def unsave_meeting(clerk_user_id: str, slug: str) -> bool:
    """True if a saved-meeting row existed and was removed; False if there
    was nothing to remove (not an error -- unsaving something already
    unsaved is a no-op, same as save_meeting's own idempotence)."""
    async with async_session() as session:
        meeting_page_id = (
            (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            )
            .scalars()
            .first()
        )
        if meeting_page_id is None:
            return False

        existing = (
            (
                await session.execute(
                    select(SavedItem).where(
                        SavedItem.clerk_user_id == clerk_user_id,
                        SavedItem.item_type == "saved_meeting",
                        SavedItem.meeting_page_id == meeting_page_id,
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing is None:
            return False
        await session.delete(existing)
        await session.commit()
        return True


async def save_search(clerk_user_id: str, search_params: dict) -> dict:
    """Saves a search to this account. Dedup is a Python-side exact-dict
    comparison against this user's existing saved searches (not a SQL
    JSON-equality query, which is dialect-fragile) -- fine at the scale
    one account's saved-search list will ever reach, same "keep it simple
    at this scale" reasoning archive/utils/search.py's own docstring
    already applies elsewhere in this file."""
    async with async_session() as session:
        existing_rows = (
            (
                await session.execute(
                    select(SavedItem).where(
                        SavedItem.clerk_user_id == clerk_user_id,
                        SavedItem.item_type == "saved_search",
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in existing_rows:
            if row.search_params == search_params:
                return {
                    "id": row.id,
                    "item_type": row.item_type,
                    "search_params": row.search_params,
                }

        # last_alerted_at starts at "now," not None -- the alert sweep
        # (archive/search_alerts.py) treats a None cursor as "alert on
        # everything ever archived," which would dump every pre-existing
        # match on this brand-new search's very first check. Only a
        # dedup-hit (the loop above) skips this -- an existing row's
        # cursor must never be reset backward by re-saving the same query.
        item = SavedItem(
            clerk_user_id=clerk_user_id,
            item_type="saved_search",
            search_params=search_params,
            last_alerted_at=datetime.now(timezone.utc),
        )
        session.add(item)
        await session.commit()
        await session.refresh(item)
        return {
            "id": item.id,
            "item_type": item.item_type,
            "search_params": item.search_params,
        }


async def unsave_item(clerk_user_id: str, saved_item_id: int) -> bool:
    """Removes any saved item (meeting or search) by id -- scoped to
    clerk_user_id so one account can never delete another's row even if
    it somehow guessed a valid id."""
    async with async_session() as session:
        item = await session.get(SavedItem, saved_item_id)
        if item is None or item.clerk_user_id != clerk_user_id:
            return False
        await session.delete(item)
        await session.commit()
        return True


async def unsave_item_by_id(saved_item_id: int) -> bool:
    """Like unsave_item(), but for the one caller that has no
    clerk_user_id to scope against: a click on a saved-search alert
    email's per-alert unsubscribe link (archive/main.py's
    /alerts/unsubscribe route). That click is authorized by a signed
    token (archive/utils/link_tokens.py) instead -- verified by the
    caller before this function is ever reached, so no ownership check
    is needed here."""
    async with async_session() as session:
        item = await session.get(SavedItem, saved_item_id)
        if item is None:
            return False
        await session.delete(item)
        await session.commit()
        return True


async def list_all_saved_searches() -> list[dict]:
    """Every saved_search SavedItem across every account -- the alert
    sweep's (archive/search_alerts.py) starting point. Intentionally
    unscoped by clerk_user_id (unlike every other SavedItem query in this
    file): the sweep itself iterates every user's saved searches in one
    pass, not one account's."""
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(SavedItem).where(SavedItem.item_type == "saved_search")
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": r.id,
                "clerk_user_id": r.clerk_user_id,
                "search_params": r.search_params or {},
                "last_alerted_at": r.last_alerted_at,
            }
            for r in rows
        ]


async def mark_saved_searches_alerted(
    saved_item_ids: list[int], checked_at: datetime
) -> None:
    """Advances last_alerted_at for every saved search included in a
    digest that actually sent -- called only after a real, successful
    send (archive/search_alerts.py), never speculatively, so a failed
    Resend send doesn't silently lose that match by moving the cursor
    forward anyway."""
    if not saved_item_ids:
        return
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(SavedItem).where(SavedItem.id.in_(saved_item_ids))
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.last_alerted_at = checked_at
        await session.commit()


async def list_saved_items(clerk_user_id: str) -> dict:
    """Everything saved to this account, newest first -- for GET
    /account/saved. Saved meetings are joined against MeetingPage for
    display fields (title/date/jurisdiction/slug) in the same pass, since
    the page needs those regardless."""
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(SavedItem)
                    .where(SavedItem.clerk_user_id == clerk_user_id)
                    .order_by(SavedItem.created_at.desc())
                )
            )
            .scalars()
            .all()
        )

        meeting_ids = [
            r.meeting_page_id
            for r in rows
            if r.item_type == "saved_meeting" and r.meeting_page_id
        ]
        pages_by_id = {}
        if meeting_ids:
            page_rows = (
                await session.execute(
                    select(
                        MeetingPage.id,
                        MeetingPage.slug,
                        MeetingPage.title,
                        MeetingPage.date,
                        MeetingPage.jurisdiction,
                        MeetingPage.meeting_body,
                        MeetingPage.gov_id,
                        MeetingPage.gov_type,
                        MeetingPage.meeting_kind,
                    ).where(MeetingPage.id.in_(meeting_ids))
                )
            ).all()
            pages_by_id = {
                pid: {
                    "slug": slug,
                    "title": title,
                    "date": date,
                    "jurisdiction": jurisdiction,
                    # effective_jurisdiction() -- a saved meeting must not
                    # show a stale jurisdiction any more than the meeting's
                    # own /m/{slug} page does.
                    "jurisdiction_display": effective_jurisdiction(
                        gov_id, jurisdiction
                    ),
                    "meeting_body": meeting_body,
                    "gov_id": gov_id,
                    "gov_type": gov_type,
                    "meeting_kind": meeting_kind,
                }
                for (
                    pid,
                    slug,
                    title,
                    date,
                    jurisdiction,
                    meeting_body,
                    gov_id,
                    gov_type,
                    meeting_kind,
                ) in page_rows
            }

    meetings, searches = [], []
    for row in rows:
        if row.item_type == "saved_meeting":
            page = pages_by_id.get(row.meeting_page_id)
            if page is None:
                continue  # meeting page was deleted out from under a saved item -- skip, don't crash
            meetings.append({"id": row.id, "created_at": row.created_at, **page})
        elif row.item_type == "saved_search":
            searches.append(
                {
                    "id": row.id,
                    "created_at": row.created_at,
                    "search_params": row.search_params or {},
                }
            )

    return {"meetings": meetings, "searches": searches}


async def delete_account_data(clerk_user_id: str) -> int:
    """Hard-deletes every SavedItem for this Clerk account, and detaches
    (never deletes) any ContextEntry they authored -- the entire
    right-to-deletion story on our side of the app.main.py user.deleted
    webhook handler.

    SavedItem stores no other PII, so a hard delete is the whole story
    there. A ContextEntry is different: it's public editorial content an
    allowlisted editor (archive/utils/context_editors.py) wrote for the
    `/context` feed, and `created_by_clerk_user_id` is the only thing on
    that row even associated with the account (see ContextEntry's own
    docstring) -- so a deletion request nulls that one column and leaves
    the entry itself exactly as published, rather than pulling real public
    content off the site because its author's account was later deleted.
    Guarded by _context_available() so this still works before the
    context_entries migration has run.

    Returns the number of SavedItem rows removed (for the webhook
    handler's own logging, not load-bearing) -- unchanged in meaning by
    the ContextEntry addition above, since that's a null-out, not a
    delete, and no caller has ever counted on it either way.
    """
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(SavedItem).where(SavedItem.clerk_user_id == clerk_user_id)
                )
            )
            .scalars()
            .all()
        )
        count = len(rows)
        for row in rows:
            await session.delete(row)

        if await _context_available(session):
            await session.execute(
                update(ContextEntry)
                .where(ContextEntry.created_by_clerk_user_id == clerk_user_id)
                .values(created_by_clerk_user_id=None)
            )

        await session.commit()
        return count


async def delete_meeting_pages_by_slug(slugs: list[str], *, dry_run: bool) -> dict:
    """Permanently removes one or more MeetingPage rows by slug, plus every
    row that references them (TranscriptionJob, TranscriptVersion,
    MeetingPageUrlAlias, SavedItem, MeetingPageThumbnail, SocialPost) --
    there's no DB-level ON DELETE CASCADE on any of those foreign keys
    (MeetingHighlight and AgendaVersion, WO-1966, are the exceptions, and
    need no handling here), so
    a plain `session.delete(page)` would fail with a real FK violation, not
    silently cascade. TranscriptionJob is deleted before TranscriptVersion
    since a job can reference a version via `transcript_version_id`.
    MeetingPageThumbnail and SocialPost were missing from this list until
    2026-08-30 -- found while merging 3 real http/https duplicate-page
    pairs (see BACKLOG_DONE.md), when every one of them turned out to have
    thumbnail rows and would have failed this call with an FK violation on
    `meeting_page_thumbnails` (a single-transaction failure, so it would
    have rolled back cleanly rather than partially deleting -- just never
    actually removed anything).

    ContextEntry (WO-943) is handled differently from every row above: it
    is DETACHED, never deleted -- `meeting_page_id` is set NULL and a
    `published` entry is demoted to `draft` (see the loop below), the same
    "unmatched entries stay a private draft" rule save_context_entry()
    already enforces on the way in. It's public editorial content that
    happens to cite this meeting, not a row that exists *because of* this
    meeting, so losing the page it deep-links into should knock the entry
    back into the editor's queue to re-match, not destroy it. This is a
    real FK requirement, not just good manners: the column really is
    `ON DELETE SET NULL` at the DB level (see the ContextEntry model), but
    Postgres still enforces that constraint at DELETE time, and SQLite
    (dev/CI, no `PRAGMA foreign_keys` set anywhere in this app) enforces
    nothing at all by default -- so without doing this by hand first, a
    Postgres delete of a page with any ContextEntry attached would fail
    with the exact same class of FK violation the thumbnail/social-post
    gap above did, while the same call would silently leave an orphaned
    `meeting_page_id` behind in SQLite. Guarded by _context_available() so
    this still works before the context_entries migration has run.

    Built for one specific real cleanup (3 PrimeGov UAT/staging tenant
    pages accidentally real-ingested during a bulk gate-blindness recheck,
    see BACKLOG_DONE.md), not a general content-moderation tool -- slug is
    required (not a fuzzy match) so a typo can't take out an unrelated real
    page. `dry_run=True` (the default, matching this file's existing
    read-only-first convention -- see backfill_apply's docstring) reports
    exactly what would be deleted without touching anything.

    Returns {"dry_run": bool, "found": [...], "not_found": [...], "deleted": int}.
    """
    async with async_session() as session:
        found: list[dict] = []
        not_found: list[str] = []
        for slug in slugs:
            page = (
                await session.execute(
                    select(MeetingPage).where(MeetingPage.slug == slug)
                )
            ).scalar_one_or_none()
            if page is None:
                not_found.append(slug)
                continue
            found.append(
                {
                    "slug": page.slug,
                    "title": page.title,
                    "platform": page.platform,
                    "source_url_normalized": page.source_url_normalized,
                }
            )
            if dry_run:
                continue

            jobs = (
                (
                    await session.execute(
                        select(TranscriptionJob).where(
                            TranscriptionJob.meeting_page_id == page.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            for job in jobs:
                await session.delete(job)

            versions = (
                (
                    await session.execute(
                        select(TranscriptVersion).where(
                            TranscriptVersion.meeting_page_id == page.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            for version in versions:
                await session.delete(version)

            aliases = (
                (
                    await session.execute(
                        select(MeetingPageUrlAlias).where(
                            MeetingPageUrlAlias.meeting_page_id == page.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            for alias in aliases:
                await session.delete(alias)

            saved = (
                (
                    await session.execute(
                        select(SavedItem).where(SavedItem.meeting_page_id == page.id)
                    )
                )
                .scalars()
                .all()
            )
            for item in saved:
                await session.delete(item)

            thumbnails = (
                (
                    await session.execute(
                        select(MeetingPageThumbnail).where(
                            MeetingPageThumbnail.meeting_page_id == page.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            for thumbnail in thumbnails:
                await session.delete(thumbnail)

            social_posts = (
                (
                    await session.execute(
                        select(SocialPost).where(SocialPost.meeting_page_id == page.id)
                    )
                )
                .scalars()
                .all()
            )
            for social_post in social_posts:
                await session.delete(social_post)

            if await _context_available(session):
                context_entries = (
                    (
                        await session.execute(
                            select(ContextEntry).where(
                                ContextEntry.meeting_page_id == page.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for context_entry in context_entries:
                    context_entry.meeting_page_id = None
                    # A published entry can't stay published with nothing
                    # to deep-link into -- save_context_entry() enforces
                    # the same "publishing needs a meeting" rule on the
                    # way in. Demoted to draft, not deleted, so it
                    # reappears in the editor's own queue to re-match
                    # rather than silently vanishing from both feeds.
                    if context_entry.status == "published":
                        context_entry.status = "draft"

            # Explicit flush before deleting the page itself -- these
            # child models have no ORM relationship() back to MeetingPage
            # (that's why they're deleted by hand above at all), so
            # SQLAlchemy's unit-of-work has no dependency graph telling it
            # the parent delete must come after the children's. Without
            # this, autoflush can (and did, confirmed live 2026-09-06 via
            # a real Render traceback) emit `DELETE FROM meeting_pages`
            # before the pending child deletes, hitting a real Postgres
            # FK violation (`social_posts_meeting_page_id_fkey`) -- this
            # was the "unexplained, reproducible 500" noted in
            # archive/main.py's `_SLUG_REDIRECTS` Kitchener comment and in
            # BACKLOG_DONE.md; it wasn't a data anomaly, it was missing
            # ordering, and it hit every call that removed a page with any
            # child row, not just that one.
            await session.flush()
            await session.delete(page)

        if not dry_run:
            await session.commit()
            # WO-1083: a deleted page must not linger on its old hub for
            # up to the cache's TTL. See hub_groups_cache.py.
            hub_groups_cache.invalidate()

        return {
            "dry_run": dry_run,
            "found": found,
            "not_found": not_found,
            "deleted": 0 if dry_run else len(found),
        }


# --- Full Context feed (WO-943) -----------------------------------------
#
# The public `/context` feed: short, editor-written entries that cite a
# social-media post showing a clip from a public meeting, each linking
# into this Archive's own `/m/{slug}?t=` at the moment referenced. See
# archive/db/models.py's ContextEntry docstring for the table's design,
# and archive/utils/context_links.py for the (pure, no-I/O) URL parsing
# that produces the `SocialRef` this section's write path takes.
#
# _context_entry_dict() is the one place that shape gets built -- every
# reader below (list_context_entries() in both modes, get_context_entry(),
# and the "ok" branch of the two writers) returns exactly its keys, since
# the templates rendering this feed are built directly against that key
# set, not against whatever a given query happened to select.

CONTEXT_MIN_INDEXABLE = 5
# Below this many published entries, the feed isn't worth a dedicated
# sitemap/RSS listing yet -- a threshold, not a behavior, so whichever
# route wants it (the sitemap builder, an RSS feed) reads one shared
# number rather than each guessing its own.
CONTEXT_PAGE_SIZE = 20
# WO-945: how many of page 1's entries get their embed loaded automatically
# rather than click-to-load. A real trade-off, not a free win -- it looks
# better with the players already showing, but each one is a third-party
# request and real page weight, which is exactly why click-to-load was the
# WO-943 default in the first place. Capped small and page-1-only keeps
# that cost bounded regardless of how many entries the feed grows to;
# archive/main.py's context_feed() reads this module attribute at call
# time (not page > 1) so a test can monkeypatch it per case, same pattern
# as CONTEXT_MIN_INDEXABLE above.
CONTEXT_AUTOLOAD_EMBEDS = 3

_CONTEXT_CHECK_TTL = timedelta(minutes=1)
_context_state: dict[str, Any] = {"available": False, "checked_at": None}


async def _context_available(session) -> bool:
    """True when the context_entries table really exists on the connected
    database -- the same deploy-order-tolerance pattern
    _thumbnails_available() applies to meeting_page_thumbnails (see that
    function's docstring): always True on SQLite (dev/CI, where
    create_all() builds every table from today's model), migration-gated
    on Postgres, where the schema can genuinely lag the code until
    render.yaml's preDeployCommand catches up. Cached for
    _CONTEXT_CHECK_TTL so running the migration against a live service
    flips this on within a minute with no restart.
    """
    if session.bind.dialect.name != "postgresql":
        return True
    now = datetime.now(timezone.utc)
    checked_at = _context_state["checked_at"]
    if checked_at is not None and now - checked_at < _CONTEXT_CHECK_TTL:
        return bool(_context_state["available"])
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_name = 'context_entries'"
            )
        )
    ).first()
    _context_state["available"] = row is not None
    _context_state["checked_at"] = now
    return bool(_context_state["available"])


def _entry_row_to_dict(entry: ContextEntry) -> dict:
    """ORM row -> plain dict, the same "never hand an ORM object back to a
    caller" rule this file follows everywhere else.

    `entry.title` (the DB column, WO-945) is read into the dict key
    `"headline"`, not `"title"` -- `_context_entry_dict()` below already
    uses `"title"` for the MEETING's own title (MeetingPage.title, joined
    in separately), and reusing the name here would collide the two.
    """
    return {
        "id": entry.id,
        "social_url": entry.social_url,
        "social_url_key": entry.social_url_key,
        "network": entry.network,
        "source_label": entry.source_label,
        "summary": entry.summary,
        "headline": entry.title,
        "meeting_page_id": entry.meeting_page_id,
        "t_seconds": entry.t_seconds,
        "match_kind": entry.match_kind,
        "status": entry.status,
        "created_by_clerk_user_id": entry.created_by_clerk_user_id,
        "published_at": entry.published_at,
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
    }


def _context_page_row_to_dict(page: MeetingPage) -> dict:
    """The narrow slice of MeetingPage _context_entry_dict() actually
    needs -- deliberately not get_page_by_slug()'s full dict (which also
    loads every TranscriptVersion's segments blob, entirely beside the
    point for a feed card)."""
    return {
        "id": page.id,
        "slug": page.slug,
        "title": page.title,
        "jurisdiction": page.jurisdiction,
        "gov_id": page.gov_id,
        "date": page.date,
        "video_url": page.video_url,
    }


class _ContextFrames:
    """Which card frames /m/{slug}/card.jpg would actually SERVE for a set
    of pages -- the feed's own, stricter form of pages_with_thumbnails().

    pages_with_thumbnails() answers "does this page have any stored
    frame", which is the right question for the hub cards: their `?t=` is
    the meeting's own highlight, i.e. the page's default frame. It is the
    wrong question here. A feed entry's `?t=` is whatever moment the
    editor picked, and the card route's chain is exact frame -> the
    page's DEFAULT frame -> 404 (see meeting_card_image()). So a page can
    hold stored frames and still 404 for this entry: confirmed in the
    browser (WO-945) with five entries on one meeting --
    video_thumbnail.MAX_FRAMES_PER_PAGE (3) was used up by the first three
    timestamps before any default frame existed, and entries four and
    five rendered broken images. Mirroring the route's rule exactly is
    what keeps this file's "never advertise a card URL that would 404"
    promise true for an arbitrary timestamp.

    A brand-new entry's exact frame is still being extracted when its
    first reader arrives (see internal_context_save()'s warm); until it
    lands the entry shows the default frame, or no image at all -- never
    a broken one.
    """

    def __init__(self, default_page_ids: set, frame_keys: set):
        self._default_page_ids = default_page_ids
        self._frame_keys = frame_keys

    def would_serve(self, page_id: int, t_seconds: Optional[int]) -> bool:
        if page_id in self._default_page_ids:
            return True
        if t_seconds is None:
            return False
        offset = target_offset_seconds(timestamp=int(t_seconds))
        return (page_id, offset) in self._frame_keys


async def _context_servable_frames(session, page_ids: Sequence[int]) -> _ContextFrames:
    """One query for every page on the feed page, same bulk reasoning as
    pages_with_thumbnails(). Empty (nothing servable) when the thumbnails
    table doesn't exist yet."""
    if not page_ids or not await _thumbnails_available(session):
        return _ContextFrames(set(), set())
    rows = (
        await session.execute(
            select(
                MeetingPageThumbnail.meeting_page_id,
                MeetingPageThumbnail.offset_seconds,
                MeetingPageThumbnail.is_default,
            ).where(MeetingPageThumbnail.meeting_page_id.in_(list(page_ids)))
        )
    ).all()
    return _ContextFrames(
        {row[0] for row in rows if row[2]},
        {(row[0], row[1]) for row in rows},
    )


def _context_entry_dict(
    entry: dict, page: Optional[dict], *, servable_frames: "_ContextFrames"
) -> dict:
    """The one shape every context-feed reader returns. See this section's
    own intro comment for why the exact key set is load-bearing.

    `embed` is computed here, at read time, by re-parsing the stored
    (network, social_url) -- see context_links.embed_for()'s own
    docstring for why that's deliberate rather than a stored column.

    `headline` (WO-945) is the editor's own optional short title for this
    entry (`entry["headline"]`, itself read from ContextEntry.title --
    see _entry_row_to_dict()'s own comment on the rename). `title` below
    is a completely different thing: the MEETING's own title, only ever
    set once `page` is known (None until then, same as every other
    meeting-dependent field). Do not conflate the two.

    `permalink` (WO-945 follow-up; slugged as of WO-946) is this entry's
    own stable URL, `/context/{id}-{slug}` (context_links.context_
    permalink()) -- present on EVERY entry regardless of status/meeting
    (unlike most of this dict, which is meeting-dependent). It exists so
    a headline (or, absent one, the quiet permalink affordance -- see
    _context_entry.html) always has somewhere stable to link, even for an
    entry that later moves off page 1 of the feed. It is not itself a
    check that the permalink page will 200 for this entry --
    get_public_context_entry() (the route behind it) applies the real
    published+has-meeting rule at read time. Computed once below with
    whatever's known at that point (headline only, if there's no meeting
    yet) and recomputed at the very end once jurisdiction_display/title
    are known, so a draft with no meeting still gets a real permalink
    value (never reachable while it's a draft, but correct once it's
    matched and published) instead of staying stuck on the id-only form.
    """
    t_seconds = entry["t_seconds"]
    result = {
        "id": entry["id"],
        "status": entry["status"],
        "summary": entry["summary"],
        "headline": entry["headline"],
        "permalink": _context_permalink(entry["id"], entry["headline"], None, None),
        "social_url": entry["social_url"],
        "network": entry["network"],
        "network_label": NETWORK_LABELS.get(entry["network"], NETWORK_LABELS["other"]),
        "source_label": entry["source_label"],
        "embed": _context_embed_for(entry["network"], entry["social_url"]),
        "match_kind": entry["match_kind"],
        "match_label": MATCH_KINDS.get(entry["match_kind"])
        if entry["match_kind"]
        else None,
        "t_seconds": t_seconds,
        "timestamp_label": (
            format_timestamp_label(t_seconds) if t_seconds is not None else None
        ),
        "published_at": entry["published_at"],
        "created_at": entry["created_at"],
        "updated_at": entry["updated_at"],
        "has_meeting": page is not None,
        # WO-946: the raw MeetingPage.id, for a caller that needs to query
        # the meeting directly (get_context_transcript_excerpt()) --
        # distinct from `id` above (the ContextEntry's own id) and from
        # `slug` below (the meeting's public identity, not its PK).
        "meeting_page_id": None,
        "slug": None,
        "title": None,
        # WO-947: the meeting's own gov_id, so a caller (context_entry_
        # page()'s own "Part of {State}" link) can derive the state via
        # effective_state_abbr() -- a pure, in-memory registry lookup,
        # no extra query -- without needing a second field alongside
        # `jurisdiction` just for that one purpose.
        "gov_id": None,
        "jurisdiction": None,
        "jurisdiction_display": None,
        "hub_slug": None,
        "date": None,
        "date_html": None,
        "deep_link": None,
        "card_url": None,
    }
    if page is None:
        return result

    slug = page["slug"]
    suffix = f"?t={int(t_seconds)}" if t_seconds is not None else ""
    card_url = youtube_thumbnail_url(page.get("video_url"))
    if not card_url and servable_frames.would_serve(page["id"], t_seconds):
        card_url = f"/m/{slug}/card.jpg{suffix}"
    jurisdiction_display = effective_jurisdiction(
        page.get("gov_id"), page["jurisdiction"]
    )

    result.update(
        {
            "meeting_page_id": page["id"],
            "slug": slug,
            "title": page["title"],
            "gov_id": page.get("gov_id"),
            "jurisdiction": page["jurisdiction"],
            "jurisdiction_display": jurisdiction_display,
            "hub_slug": _hub_identity(page.get("gov_id"), page["jurisdiction"])[1],
            "date": page["date"],
            "date_html": str(meeting_date_html(page.get("date"))),
            "deep_link": f"/m/{slug}{suffix}",
            "card_url": card_url,
            # Recomputed now that jurisdiction_display/title are known --
            # see this function's own docstring on why the earlier value
            # (headline-only, computed above) isn't the final answer for
            # an entry with a meeting but no headline.
            "permalink": _context_permalink(
                entry["id"], entry["headline"], jurisdiction_display, page["title"]
            ),
        }
    )
    return result


async def _context_entry_response(session, entry: ContextEntry) -> dict:
    """Builds one entry's full response dict from a freshly written/
    updated ORM row -- the common tail of save_context_entry() and
    set_context_entry_status(), which both already hold `entry` and just
    need its meeting (if any) and thumbnail availability looked up."""
    page = None
    if entry.meeting_page_id is not None:
        page_row = (
            await session.execute(
                select(MeetingPage).where(MeetingPage.id == entry.meeting_page_id)
            )
        ).scalar_one_or_none()
        page = _context_page_row_to_dict(page_row) if page_row is not None else None
    frames = await _context_servable_frames(session, [page["id"]] if page else [])
    return _context_entry_dict(_entry_row_to_dict(entry), page, servable_frames=frames)


async def list_context_entries(
    *, public: bool, page: int = 1, page_size: int = CONTEXT_PAGE_SIZE
) -> dict:
    """The `/context` feed's one read path, in two modes.

    `public=True` -- the public feed: only `published` rows, INNER JOINed
    against MeetingPage so an orphaned entry (its meeting later deleted --
    see delete_meeting_pages_by_slug()'s demotion above) can never render,
    even transiently. Ordered `published_at desc, id desc` -- published_at
    is sticky (see ContextEntry.published_at's own docstring), so a hide
    -> republish cycle never reshuffles the feed.

    `public=False` -- the editor's own list: every status, OUTER JOINed so
    a draft with no meeting yet still shows up (that's the whole point of
    an editor's queue). Ordered `updated_at desc, id desc` -- "what did I
    touch most recently" is the useful order for editing, not "what went
    live most recently."

    Returns {"entries": [...], "page", "page_size", "total", "has_prev",
    "has_next"}. Table missing -> an empty, well-formed result, never an
    exception (see _context_available()).
    """
    page = max(1, page)
    async with async_session() as session:
        if not await _context_available(session):
            return {
                "entries": [],
                "page": page,
                "page_size": page_size,
                "total": 0,
                "has_prev": False,
                "has_next": False,
            }

        if public:
            join_condition = ContextEntry.meeting_page_id == MeetingPage.id
            base_query = select(ContextEntry, MeetingPage).join(
                MeetingPage, join_condition
            )
            base_query = base_query.where(ContextEntry.status == "published")
            count_query = (
                select(func.count())
                .select_from(ContextEntry)
                .join(MeetingPage, join_condition)
                .where(ContextEntry.status == "published")
            )
            order = (ContextEntry.published_at.desc(), ContextEntry.id.desc())
        else:
            base_query = select(ContextEntry, MeetingPage).outerjoin(
                MeetingPage, ContextEntry.meeting_page_id == MeetingPage.id
            )
            count_query = select(func.count()).select_from(ContextEntry)
            order = (ContextEntry.updated_at.desc(), ContextEntry.id.desc())

        total = int((await session.execute(count_query)).scalar_one())

        rows = (
            await session.execute(
                base_query.order_by(*order)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()

        page_ids = [meeting.id for _entry, meeting in rows if meeting is not None]
        frames = await _context_servable_frames(session, page_ids)

        entries = [
            _context_entry_dict(
                _entry_row_to_dict(entry),
                _context_page_row_to_dict(meeting) if meeting is not None else None,
                servable_frames=frames,
            )
            for entry, meeting in rows
        ]

    return {
        "entries": entries,
        "page": page,
        "page_size": page_size,
        "total": total,
        "has_prev": page > 1,
        "has_next": (page * page_size) < total,
    }


async def count_published_context_entries() -> int:
    """The public feed's real size -- e.g. for CONTEXT_MIN_INDEXABLE
    gating -- without paging through the whole thing. 0 when the table
    doesn't exist yet, same as every other context_entries reader."""
    async with async_session() as session:
        if not await _context_available(session):
            return 0
        total = (
            await session.execute(
                select(func.count())
                .select_from(ContextEntry)
                .join(MeetingPage, ContextEntry.meeting_page_id == MeetingPage.id)
                .where(ContextEntry.status == "published")
            )
        ).scalar_one()
        return int(total)


# WO-946: how many entries the sitemap ever lists, newest-updated first
# -- a real cap, not a theoretical one: this table has no known upper
# bound the way meeting pages roughly do, and a sitemap is meant to help
# a crawler prioritize, not enumerate every URL that has ever existed.
CONTEXT_SITEMAP_MAX_ENTRIES = 500


async def list_context_entries_for_sitemap() -> list[dict]:
    """The narrow slice sitemap() (archive/main.py) needs to list every
    published entry's permalink -- id, headline, the two facts context_
    links.context_permalink() falls back to when there's no headline
    (jurisdiction_display, the meeting's title), and updated_at for
    <lastmod>. Deliberately NOT _context_entry_dict()'s full shape: no
    embed parsing, no servable-frames/thumbnail lookup, no summary/social
    fields -- a sitemap listing has no use for any of them, and pulling
    them in would mean this function paying for expensive lookups it
    doesn't need CONTEXT_SITEMAP_MAX_ENTRIES times over.

    Same INNER JOIN posture as list_context_entries(public=True): only a
    `published` entry with a real, still-existing meeting can appear
    (matches get_public_context_entry()'s own rule, so nothing here could
    list a URL that would itself 404). [] when the table doesn't exist
    yet, same as every other context_entries reader.
    """
    async with async_session() as session:
        if not await _context_available(session):
            return []
        rows = (
            await session.execute(
                select(
                    ContextEntry.id,
                    ContextEntry.title,
                    MeetingPage.gov_id,
                    MeetingPage.jurisdiction,
                    MeetingPage.title,
                    ContextEntry.updated_at,
                )
                .join(MeetingPage, ContextEntry.meeting_page_id == MeetingPage.id)
                .where(ContextEntry.status == "published")
                .order_by(ContextEntry.updated_at.desc(), ContextEntry.id.desc())
                .limit(CONTEXT_SITEMAP_MAX_ENTRIES)
            )
        ).all()
        return [
            {
                "id": row[0],
                "headline": row[1],
                "jurisdiction_display": effective_jurisdiction(row[2], row[3]),
                "meeting_title": row[4],
                "updated_at": row[5],
            }
            for row in rows
        ]


async def _context_entries_isolated(page_condition, *, limit: int, label: str) -> list:
    """list_context_entries_for_pages() in its OWN session, never raising.

    A hub or state page must never fail because of this optional block,
    and a try/except around a query in the PAGE'S session does not deliver
    that on Postgres: a failed statement aborts the whole transaction, so
    every later query on that session fails too ("current transaction is
    aborted") and the page 500s anyway. SQLite does not behave that way,
    which is why no test could have caught it. A separate session confines
    the damage to this block."""
    try:
        async with async_session() as ctx_session:
            return await list_context_entries_for_pages(
                ctx_session, page_condition, limit=limit
            )
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to load Full Context entries for %s.", label
        )
        return []


async def _context_entry_exists_isolated(page_condition, *, label: str) -> bool:
    """Existence-only twin of _context_entries_isolated() -- WO-1003.

    Used where a caller needs to know whether ANY published entry exists
    for `page_condition` without paying for the columns/joins the display
    list (`list_context_entries_for_pages()`) loads -- concretely, a
    `?topic=` hub/state render that must agree with the bare view's
    `indexable` verdict but does not fetch the entries list itself (see
    get_jurisdiction_hub_data()). Same own-session isolation reasoning as
    _context_entries_isolated(): a failed statement on Postgres aborts the
    whole transaction, so this must not share the caller's session."""
    try:
        async with async_session() as ctx_session:
            if not await _context_available(ctx_session):
                return False
            row = (
                await ctx_session.execute(
                    select(ContextEntry.id)
                    .join(MeetingPage, ContextEntry.meeting_page_id == MeetingPage.id)
                    .where(ContextEntry.status == "published", page_condition)
                    .limit(1)
                )
            ).first()
            return row is not None
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to check Full Context entries for %s.", label
        )
        return False


async def _context_entries_for_page_ids(
    page_ids: set, *, limit: int, label: str
) -> list:
    """The state page's form: entries whose meeting is in `page_ids`.

    Starts from the ENTRIES side on purpose. A state's page set runs to
    thousands of ids and grows with the archive; passing it as one
    `IN (...)` list is a query whose size tracks the corpus (and asyncpg
    caps a statement at 32,767 parameters). The entries table is tiny by
    comparison -- it is hand-written, one row per post -- so this reads
    the published entries' meeting ids first, intersects in Python, and
    only then asks for the few that matched. Membership is still exactly
    get_state_page_data()'s own final page list, never a text match."""
    if not page_ids:
        return []
    try:
        async with async_session() as ctx_session:
            if not await _context_available(ctx_session):
                return []
            rows = (
                await ctx_session.execute(
                    select(ContextEntry.meeting_page_id)
                    .where(
                        ContextEntry.status == "published",
                        ContextEntry.meeting_page_id.is_not(None),
                    )
                    .distinct()
                )
            ).all()
            matched = sorted({row[0] for row in rows} & set(page_ids))
            if not matched:
                return []
            return await list_context_entries_for_pages(
                ctx_session, MeetingPage.id.in_(matched), limit=limit
            )
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to load Full Context entries for %s.", label
        )
        return []


async def list_context_entries_for_pages(
    session, page_condition, *, limit: int
) -> list[dict]:
    """Published Full Context entries whose MEETING PAGE satisfies
    `page_condition` -- backs the "Seen on social media" section on
    `/j/{slug}` and `/state/{slug}` (WO-947).

    `page_condition` is the CALLER's own page-membership rule, reused
    as-is rather than re-derived from the entry's own stored jurisdiction
    text: `_hub_page_condition(group)` for a hub (the same two-arm gov_id/
    un-keyed-by-host rule `get_jurisdiction_hub_data()` already applies to
    its own meeting list), or `MeetingPage.id.in_(page_ids)` built from
    `get_state_page_data()`'s own already-verified page-id list for a
    state (its SQL suffix match is refined by a Python re-check for
    SQLite's case-insensitive LIKE -- reusing the post-refinement id set
    is what actually reuses "the same condition" rather than only its SQL
    half). STATE_HUB_PAGES.md's "Which pages a hub shows" section is why
    a text match is refused here at all: it already put unrelated video on
    four real governments' hubs once (Orem UT, Tooele UT, Box Elder County
    UT, Caledonia Township MI), purely because stored jurisdiction TEXT
    coincided -- an entry citing a social clip is exactly as vulnerable to
    that coincidence as a meeting page itself.

    Takes an already-open `session` -- both callers already hold one for
    their own main query, so this is one small extra indexed query per
    render (`status` + a join against an already-selected page-id/gov_id
    set, LIMIT'd to `limit`), not a second connection. Deliberately never
    loads `segments`, never calls get_context_transcript_excerpt(), and
    does no thumbnail lookup -- this is a secondary section listing a
    handful of entries, not the excerpt-bearing permalink page. Table
    missing -> `[]`, the same tolerance every other context_entries reader
    in this file already has; BOTH callers wrap this call in try/except
    too (logging the failure), since an optional secondary section must
    never 500 a hub/state page.

    Only `status == "published"` entries whose meeting still exists
    (INNER JOIN -- an orphaned entry is demoted back to `draft` by
    `delete_meeting_pages_by_slug()`, so this mirrors that rule rather
    than re-deciding it). Newest-published first (`published_at desc, id
    desc`, the same stable order the feed itself uses), capped at
    `limit` (`HUB_CONTEXT_ENTRIES` / `STATE_CONTEXT_ENTRIES`).
    """
    if not await _context_available(session):
        return []
    rows = (
        await session.execute(
            select(ContextEntry, MeetingPage)
            .join(MeetingPage, ContextEntry.meeting_page_id == MeetingPage.id)
            .where(ContextEntry.status == "published", page_condition)
            .order_by(ContextEntry.published_at.desc(), ContextEntry.id.desc())
            .limit(limit)
        )
    ).all()
    entries = []
    for entry, page in rows:
        t_seconds = entry.t_seconds
        jurisdiction_display = effective_jurisdiction(page.gov_id, page.jurisdiction)
        entries.append(
            {
                "id": entry.id,
                "headline": entry.title,
                "summary": entry.summary,
                "permalink": _context_permalink(
                    entry.id, entry.title, jurisdiction_display, page.title
                ),
                "match_kind": entry.match_kind,
                "match_label": MATCH_KINDS.get(entry.match_kind)
                if entry.match_kind
                else None,
                "network_label": NETWORK_LABELS.get(
                    entry.network, NETWORK_LABELS["other"]
                ),
                "source_label": entry.source_label,
                "published_at": entry.published_at,
                "slug": page.slug,
                "title": page.title,
                "date_html": str(meeting_date_html(page.date)),
                "jurisdiction_display": jurisdiction_display,
                "hub_slug": _hub_identity(page.gov_id, page.jurisdiction)[1],
                "deep_link": f"/m/{page.slug}"
                + (f"?t={int(t_seconds)}" if t_seconds is not None else ""),
                "timestamp_label": (
                    format_timestamp_label(t_seconds) if t_seconds is not None else None
                ),
            }
        )
    return entries


async def list_context_entries_for_meeting(
    meeting_page_id: int, *, limit: int = MEETING_CONTEXT_ENTRIES
) -> list[dict]:
    """Published Full Context entries that cite THIS ONE meeting -- backs
    the "this moment was clipped on social media" block on `/m/{slug}`
    itself (WO-1002, BACKLOG.md). A thin wrapper over
    list_context_entries_for_pages() with the narrowest possible
    page_condition (a single MeetingPage.id, not a hub's or state's whole
    page set), run through _context_entries_isolated() -- its own
    session, never raising -- for the same reason the hub/state callers
    do: a try/except in the CALLING session does not protect the page on
    Postgres, since a failed statement aborts that whole transaction and
    every later query on it fails too (see _context_entries_isolated()'s
    own docstring). Newest-published first, published only -- both already
    enforced by the shared function."""
    return await _context_entries_isolated(
        MeetingPage.id == meeting_page_id,
        limit=limit,
        label=f"meeting page {meeting_page_id}",
    )


async def get_context_entry(entry_id: int) -> Optional[dict]:
    """One entry by id, editor-view shape (any status, meeting optional) --
    for the edit form, and for re-reading an entry right after a save."""
    async with async_session() as session:
        if not await _context_available(session):
            return None
        entry = await session.get(ContextEntry, entry_id)
        if entry is None:
            return None
        return await _context_entry_response(session, entry)


async def get_public_context_entry(entry_id: int) -> Optional[dict]:
    """One entry by id, PUBLIC-view shape -- backs the permalink page
    (`GET /context/{id}`, archive/main.py). Same rule list_context_
    entries(public=True) applies to the feed: only a `published` entry
    with a real, still-existing meeting (INNER JOIN, not a plain lookup +
    status check) is servable here -- a draft, a hidden entry, or an
    orphan whose meeting was deleted (see delete_meeting_pages_by_slug()'s
    demotion above -- the demotion already flips status back to draft, so
    an orphan can't actually reach this function as `published`, but the
    JOIN keeps the two checks in one place rather than trusting that
    invariant silently holds forever). None for any of those, or an
    unknown id, or the table not existing yet -- the route turns None
    into a plain 404, same as everywhere else that already means "nothing
    to show," never a distinct "it exists but you can't see it" signal.
    """
    async with async_session() as session:
        if not await _context_available(session):
            return None
        row = (
            await session.execute(
                select(ContextEntry, MeetingPage)
                .join(MeetingPage, ContextEntry.meeting_page_id == MeetingPage.id)
                .where(ContextEntry.id == entry_id, ContextEntry.status == "published")
            )
        ).first()
        if row is None:
            return None
        entry, page = row
        frames = await _context_servable_frames(session, [page.id])
        return _context_entry_dict(
            _entry_row_to_dict(entry),
            _context_page_row_to_dict(page),
            servable_frames=frames,
        )


# WO-946: how far a transcript excerpt (get_context_transcript_excerpt()
# below) reaches past its starting segment -- a time budget and a
# character budget, whichever is hit first, with a floor of 2 segments
# (when that many exist) so a single short segment never stands alone.
# Deliberately generous-but-bounded: long enough to actually be "what was
# said," short enough that the entry page stays a snippet, not a full
# transcript reader -- "Keep reading in the full transcript" is the link
# for that.
_TRANSCRIPT_EXCERPT_MAX_SECONDS = 90
_TRANSCRIPT_EXCERPT_MAX_CHARS = 900
_TRANSCRIPT_EXCERPT_MIN_SEGMENTS = 2
# How far before `t_seconds` this will still look for a starting segment,
# when no segment's own `start` is <= t_seconds (the clip references a
# moment slightly earlier than the transcript's first real line) -- see
# this function's own docstring.
_TRANSCRIPT_EXCERPT_LOOKBACK_SECONDS = 5
# The excerpt has to be what was said AT the linked moment, or nothing.
# Without this bound both lookups above degrade silently: a `t_seconds`
# past the transcript's last line (a transcript that stops early -- common
# enough to have its own truncation marker) picked that last line, and a
# `t_seconds` before the first line picked the first line however many
# minutes later it started. Either way the page would present unrelated
# speech as the clip's context. A minute covers real pauses (a recess, a
# silent vote) without reaching into a different part of the meeting.
_TRANSCRIPT_EXCERPT_MAX_GAP_SECONDS = 60


async def get_context_transcript_excerpt(
    meeting_page_id: int, t_seconds: int
) -> Optional[dict]:
    """A short excerpt of the meeting's own transcript around `t_seconds`
    -- what makes a Full Context permalink page more than a thin wrapper
    around a link (see STATE_HUB_PAGES.md's diagnosis of why Google
    declines pages shaped like that). Backs `GET /context/{id}`
    (archive/main.py's context_entry_page()) only -- never the feed,
    which would mean loading a `segments` JSON blob (six-figure bytes per
    meeting) for every one of 20 entries on a page.

    Returns None when there's nothing honest to show: no default
    TranscriptVersion; a default version with no segments at all;
    `_has_real_warning_free_transcript()` says this version is garbled,
    likely-hallucinated, or a truncated Granicus scrape (the exact same
    "is this actually a good transcript" check every other quality-gated
    reader in this file already uses -- see that function's own
    docstring; a new quality marker only ever needs adding there, not
    reinvented here); or no segment falls anywhere near the window.

    Window: starts at the segment "containing" `t_seconds` -- the last
    segment whose own `start` is <= `t_seconds`, same rule shared_static/
    deep_link.js's findActiveSegment() uses client-side for the same
    concept. If no segment qualifies (the clip's moment is earlier than
    the transcript's own first line -- a real, if rare, editor-matching
    case), falls back to the first segment starting within
    _TRANSCRIPT_EXCERPT_LOOKBACK_SECONDS after `t_seconds`. From there,
    consecutive segments are added until _TRANSCRIPT_EXCERPT_MAX_SECONDS
    of meeting time or _TRANSCRIPT_EXCERPT_MAX_CHARS of text is reached,
    whichever comes first -- except the first _TRANSCRIPT_EXCERPT_MIN_
    SEGMENTS segments are always included even if that alone already
    exceeds either budget, so a single long segment can't produce a
    one-line excerpt when a second one is available.

    Each returned line's `deep_link` uses the segment's REAL index in the
    full segments array (not its position within this excerpt) as
    `line=seg-{N}` -- the exact convention meeting_page.html's own
    transcript rendering (`id="seg-{{ loop.index0 }}"`) and shared_static/
    deep_link.js's `getDeepLinkLine()`/`findActiveSegment()` already agree
    on, so a reader who clicks through lands with the same line
    highlighted.
    `continues` is true when the excerpt stopped before the transcript's
    real end -- there's more to read past what's shown.
    """
    async with async_session() as session:
        row = (
            await session.execute(
                select(
                    MeetingPage.slug,
                    TranscriptVersion.id,
                    TranscriptVersion.language,
                    TranscriptVersion.source,
                    TranscriptVersion.segments,
                    TranscriptVersion.transcript_warnings,
                )
                .join(
                    TranscriptVersion,
                    TranscriptVersion.meeting_page_id == MeetingPage.id,
                )
                .where(
                    MeetingPage.id == meeting_page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        ).first()
        if row is None:
            return None
        slug, version_id, language, source, segments, warnings = row
        if not segments:
            return None
        if not _has_real_warning_free_transcript(warnings):
            return None

        start_idx: Optional[int] = None
        for i, seg in enumerate(segments):
            if seg.get("start", 0) <= t_seconds:
                start_idx = i
            else:
                break
        if start_idx is None:
            for i, seg in enumerate(segments):
                if (
                    seg.get("start", 0)
                    >= t_seconds - _TRANSCRIPT_EXCERPT_LOOKBACK_SECONDS
                ):
                    start_idx = i
                    break
        if start_idx is None:
            return None

        # See _TRANSCRIPT_EXCERPT_MAX_GAP_SECONDS: the chosen line must
        # actually be near the linked moment, in either direction.
        chosen = segments[start_idx]
        chosen_start = chosen.get("start", 0)
        chosen_end = chosen.get("end", chosen_start)
        if chosen_start > t_seconds:
            gap = chosen_start - t_seconds
        else:
            gap = max(0, t_seconds - chosen_end)
        if gap > _TRANSCRIPT_EXCERPT_MAX_GAP_SECONDS:
            return None

        included = [start_idx]
        window_start = segments[start_idx].get("start", 0)
        total_chars = len(segments[start_idx].get("text", ""))
        i = start_idx + 1
        while i < len(segments):
            seg = segments[i]
            elapsed = seg.get("end", seg.get("start", 0)) - window_start
            prospective_chars = total_chars + len(seg.get("text", ""))
            if len(included) >= _TRANSCRIPT_EXCERPT_MIN_SEGMENTS and (
                elapsed > _TRANSCRIPT_EXCERPT_MAX_SECONDS
                or prospective_chars > _TRANSCRIPT_EXCERPT_MAX_CHARS
            ):
                break
            included.append(i)
            total_chars = prospective_chars
            i += 1

        lines = []
        for idx in included:
            seg = segments[idx]
            seg_start = seg.get("start", 0)
            lines.append(
                {
                    "index": idx,
                    "start": seg_start,
                    "timestamp_label": format_timestamp_label(seg_start),
                    "text": seg.get("text", ""),
                    "deep_link": f"/m/{slug}?t={int(seg_start)}&line=seg-{idx}&version={version_id}",
                }
            )

        return {
            "version_id": version_id,
            "language": language,
            "source": source,
            "lines": lines,
            "paragraphs": _excerpt_paragraphs(lines),
            "continues": included[-1] < len(segments) - 1,
        }


# Rough size at which a run of caption lines is broken into a new
# paragraph, once the text so far ends a sentence.
_EXCERPT_PARAGRAPH_SOFT_CHARS = 320
_SPEAKER_CHANGE_MARKER = ">>"


def _excerpt_paragraphs(lines: list[dict]) -> list[dict]:
    """Groups an excerpt's raw caption lines into readable paragraphs.

    Broadcast-style captions arrive as fragments of a few words each --
    the real Jacksonville FL excerpt this was checked against (Granicus
    clip 7447, t=754) was 34 lines such as "[12:34] yourself." and
    "[12:48] move on?". One timestamp per fragment is unreadable, and it
    is poor page text for the same reason. `lines` stays in the payload
    untouched (it is the faithful record, and what the per-line tests
    pin); this is only how the page presents it.

    A new paragraph starts at a speaker change -- the ">>" convention
    captioners use, which is stripped from the text since the paragraph
    break now carries that meaning -- or once a paragraph has passed
    _EXCERPT_PARAGRAPH_SOFT_CHARS and the text so far ends a sentence.
    Each paragraph keeps its FIRST line's index/start/timestamp/deep link,
    so its timestamp still lands on the exact transcript row it opens
    with. Our own audio transcriptions have no ">>" and longer lines; the
    size rule alone handles those.
    """
    paragraphs: list[dict] = []
    current: Optional[dict] = None
    for line in lines:
        # A marker can sit mid-line ("thank you. >> Understood"), so split
        # on it: the first piece continues the current speaker, every
        # later piece is a new one.
        pieces = (line.get("text") or "").split(_SPEAKER_CHANGE_MARKER)
        for position, piece in enumerate(pieces):
            text = piece.strip()
            if not text:
                continue
            speaker_change = position > 0
            ends_sentence = current is not None and current["text"].endswith(
                (".", "?", "!")
            )
            long_enough = (
                current is not None
                and len(current["text"]) >= _EXCERPT_PARAGRAPH_SOFT_CHARS
            )
            if current is None or speaker_change or (long_enough and ends_sentence):
                current = {
                    "index": line["index"],
                    "start": line["start"],
                    "timestamp_label": line["timestamp_label"],
                    "deep_link": line["deep_link"],
                    "text": text,
                }
                paragraphs.append(current)
            else:
                current["text"] = f"{current['text']} {text}"
    return paragraphs


async def save_context_entry(
    clerk_user_id: str,
    *,
    entry_id: Optional[int] = None,
    social: SocialRef,
    summary: str,
    title: Optional[str] = None,
    source_label: Optional[str] = None,
    meeting_page_id: Optional[int] = None,
    t_seconds: Optional[int] = None,
    match_kind: Optional[str] = None,
    status: str = "draft",
) -> dict:
    """Creates (entry_id=None) or updates (entry_id set) one context entry
    -- the one write path both "save as draft" and "publish" go through
    (status is just which value the caller passes). Returns
    `{"ok": <entry dict, see _context_entry_dict()>}` on success, or
    `{"error": <code>, "message": <plain English>, ...}` on any validation
    failure.

    `title` (WO-945) is the editor's optional short headline -- stripped,
    an empty string becomes None (never stored as ""), and it's stored on
    ContextEntry.title but read back as the entry dict's `headline` key
    (see _entry_row_to_dict()'s own comment on why the name changes on the
    way out).

    Error codes: `not_found` (unknown entry_id), `duplicate` (+
    `existing_id`/`existing_status` -- updating an entry to its OWN
    existing key is never a duplicate, see below), `summary_required`,
    `summary_too_long`, `title_too_long`, `invalid_match_kind`,
    `invalid_status` (this function only ever accepts `draft`/`published`
    -- `hidden` is set_context_entry_status()'s alone), `meeting_required`/
    `match_kind_required` (publishing needs a meeting, a match kind, and a
    summary -- summary is already required for every status),
    `timestamp_required` (an `exact` match needs `t_seconds`),
    `unknown_meeting` (meeting_page_id doesn't reference a real page).

    Duplicate detection is belt-and-braces: a pre-check SELECT (so the
    common case returns a clean, specific error with the existing row's
    id/status) plus catching the UniqueConstraint's IntegrityError (so a
    genuine race between two editors saving the same post at once still
    can't produce two rows) -- the same two-layer pattern save_search()
    and claim_social_post() already use elsewhere in this file for their
    own unique constraints. Both checks exclude the row being updated by
    id, so re-saving an entry against its own existing social_url_key
    never trips as a duplicate of itself.

    `created_by_clerk_user_id` is set only on create -- an update never
    reassigns authorship (see ContextEntry's own docstring on why).
    `published_at` is set only the first time status becomes
    "published" -- already-published entries keep their original value
    even if re-saved with a changed summary.
    """
    if status not in ("draft", "published"):
        return {
            "error": "invalid_status",
            "message": "Status has to be either a draft or published.",
        }

    clean_summary = (summary or "").strip()
    if not clean_summary:
        return {
            "error": "summary_required",
            "message": "Write a short summary of the clip first.",
        }
    if len(clean_summary) > CONTEXT_SUMMARY_MAX:
        return {
            "error": "summary_too_long",
            "message": f"Keep the summary under {CONTEXT_SUMMARY_MAX} characters.",
        }

    clean_title = (title or "").strip() or None
    if clean_title is not None and len(clean_title) > CONTEXT_TITLE_MAX:
        return {
            "error": "title_too_long",
            "message": f"Keep the title under {CONTEXT_TITLE_MAX} characters.",
        }

    clean_source_label = (source_label or "").strip() or None
    if clean_source_label is not None:
        clean_source_label = clean_source_label[:120]

    if match_kind is not None and match_kind not in MATCH_KINDS:
        return {
            "error": "invalid_match_kind",
            "message": "That's not a match kind this app knows about.",
        }

    if status == "published":
        if meeting_page_id is None:
            return {
                "error": "meeting_required",
                "message": "Publishing needs a matched meeting first.",
            }
        if match_kind is None:
            return {
                "error": "match_kind_required",
                "message": "Publishing needs a match kind (exact, approximate or related).",
            }
    if match_kind == "exact" and t_seconds is None:
        return {
            "error": "timestamp_required",
            "message": "An exact match needs a timestamp.",
        }

    async with async_session() as session:
        if meeting_page_id is not None:
            exists = (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.id == meeting_page_id)
                )
            ).first()
            if exists is None:
                return {
                    "error": "unknown_meeting",
                    "message": "That meeting doesn't exist.",
                }

        entry: Optional[ContextEntry] = None
        if entry_id is not None:
            entry = await session.get(ContextEntry, entry_id)
            if entry is None:
                return {"error": "not_found", "message": "That entry doesn't exist."}

        dup_query = select(ContextEntry).where(
            ContextEntry.social_url_key == social.key
        )
        if entry is not None:
            dup_query = dup_query.where(ContextEntry.id != entry.id)
        duplicate = (await session.execute(dup_query)).scalars().first()
        if duplicate is not None:
            return {
                "error": "duplicate",
                "message": "This post is already in the feed.",
                "existing_id": duplicate.id,
                "existing_status": duplicate.status,
            }

        becomes_published = status == "published"
        try:
            if entry is None:
                entry = ContextEntry(
                    social_url=social.canonical_url,
                    social_url_key=social.key,
                    network=social.network,
                    source_label=clean_source_label,
                    summary=clean_summary,
                    title=clean_title,
                    meeting_page_id=meeting_page_id,
                    t_seconds=t_seconds,
                    match_kind=match_kind,
                    status=status,
                    created_by_clerk_user_id=clerk_user_id,
                )
                if becomes_published:
                    entry.published_at = datetime.now(timezone.utc)
                session.add(entry)
            else:
                entry.social_url = social.canonical_url
                entry.social_url_key = social.key
                entry.network = social.network
                entry.source_label = clean_source_label
                entry.summary = clean_summary
                entry.title = clean_title
                entry.meeting_page_id = meeting_page_id
                entry.t_seconds = t_seconds
                entry.match_kind = match_kind
                entry.status = status
                if becomes_published and entry.published_at is None:
                    entry.published_at = datetime.now(timezone.utc)
            await session.commit()
        except IntegrityError:
            await session.rollback()
            existing = (
                (
                    await session.execute(
                        select(ContextEntry).where(
                            ContextEntry.social_url_key == social.key
                        )
                    )
                )
                .scalars()
                .first()
            )
            return {
                "error": "duplicate",
                "message": "This post is already in the feed.",
                "existing_id": existing.id if existing else None,
                "existing_status": existing.status if existing else None,
            }

        await session.refresh(entry)
        return {"ok": await _context_entry_response(session, entry)}


async def set_context_entry_status(entry_id: int, status: str) -> dict:
    """Flips an entry's status alone -- the editor list's quick publish/
    hide/unhide actions, without re-submitting the whole form.

    Same publish rule save_context_entry() enforces (a meeting, a match
    kind, and a timestamp if the match kind is "exact") applies here too:
    an entry saved as a draft with no meeting yet can't become publishable
    just by flipping this one field. Same published_at stickiness as well
    -- set only the first time an entry goes live, never again.

    Returns `{"ok": <entry dict>}` or `{"error": <code>, "message": ...}`,
    same shape and error codes as save_context_entry() where they overlap
    (`not_found`, `meeting_required`, `match_kind_required`,
    `timestamp_required`), plus `invalid_status` for anything other than
    draft/published/hidden.
    """
    if status not in ("draft", "published", "hidden"):
        return {"error": "invalid_status", "message": "That's not a real status."}

    async with async_session() as session:
        entry = await session.get(ContextEntry, entry_id)
        if entry is None:
            return {"error": "not_found", "message": "That entry doesn't exist."}

        if status == "published":
            if entry.meeting_page_id is None:
                return {
                    "error": "meeting_required",
                    "message": "Publishing needs a matched meeting first.",
                }
            if entry.match_kind is None:
                return {
                    "error": "match_kind_required",
                    "message": "Publishing needs a match kind (exact, approximate or related).",
                }
            if entry.match_kind == "exact" and entry.t_seconds is None:
                return {
                    "error": "timestamp_required",
                    "message": "An exact match needs a timestamp.",
                }
            if entry.published_at is None:
                entry.published_at = datetime.now(timezone.utc)

        entry.status = status
        await session.commit()
        await session.refresh(entry)
        return {"ok": await _context_entry_response(session, entry)}


async def reslug_page(slug: str, *, dry_run: bool) -> dict:
    """One-off, by-hand slug correction for a page whose permanent slug was
    frozen from vendor boilerplate rather than the meeting's own title/
    date/jurisdiction (real case: /m/welcome-to-clerkbase, a real Yellow
    Springs, OH meeting whose slug came from ClerkBase's default page
    title at first resolve -- see BACKLOG_DONE.md).

    Not a slug-regeneration sweep -- BACKLOG.md judged that not worth
    building for two known cases. A human names exactly one existing
    `slug` to fix; this recomputes the replacement from the page's
    *current* jurisdiction/date/title via the same build_base_slug()/
    _unique_slug() pair every fresh ingest already uses (_find_or_create_page
    above), so the new slug matches the real format instead of being
    hand-typed. `dry_run=True` (the default, matching this file's existing
    read-only-first convention) reports the computed slug without writing
    it.

    Deliberately does not touch redirects -- the caller is expected to add
    the old_slug -> new_slug mapping to archive/main.py's `_SLUG_REDIRECTS`
    in the same change, since nothing here can safely rewrite source code.
    """
    async with async_session() as session:
        page = (
            await session.execute(select(MeetingPage).where(MeetingPage.slug == slug))
        ).scalar_one_or_none()
        if page is None:
            return {"error": f"no page with slug {slug!r}", "dry_run": dry_run}

        new_base = build_base_slug(
            page.jurisdiction or "", page.date or "", page.title or ""
        )
        if dry_run:
            return {
                "old_slug": slug,
                "new_slug_preview": new_base,
                "title": page.title,
                "dry_run": True,
            }

        new_slug = await _unique_slug(session, new_base)
        page.slug = new_slug
        await session.commit()
        return {"old_slug": slug, "new_slug": new_slug, "dry_run": False}


# --- Meeting card frames (WO-28) ----------------------------------------

_THUMBNAILS_CHECK_TTL = timedelta(minutes=1)
_thumbnails_state: dict[str, Any] = {"available": False, "checked_at": None}


async def _thumbnails_available(session) -> bool:
    """True when the meeting_page_thumbnails table really exists on the
    connected database.

    Exactly the discipline _best_effort_available() applies to a column,
    applied to a table: on SQLite (dev/CI) create_all() builds it from
    today's model so it is always present, while on Postgres the schema is
    migration-driven and can genuinely lag the code. render.yaml's
    preDeployCommand normally closes that window before the new build
    serves, but "normally" is not a guarantee worth a 500 on a public
    page -- and this is the pattern CLAUDE.md's migration bullet asks for
    (code and migration deployable in either order). Cached for
    _THUMBNAILS_CHECK_TTL so running the migration against a live service
    flips this on within a minute with no restart.
    """
    if session.bind.dialect.name != "postgresql":
        return True
    now = datetime.now(timezone.utc)
    checked_at = _thumbnails_state["checked_at"]
    if checked_at is not None and now - checked_at < _THUMBNAILS_CHECK_TTL:
        return bool(_thumbnails_state["available"])
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_name = 'meeting_page_thumbnails'"
            )
        )
    ).first()
    _thumbnails_state["available"] = row is not None
    _thumbnails_state["checked_at"] = now
    return bool(_thumbnails_state["available"])


async def get_page_card_target(slug: str) -> Optional[dict]:
    """The bare minimum GET /m/{slug}/card.jpg needs about a page: its id
    and the three fields an extraction takes. Deliberately NOT
    get_page_by_slug(), which also loads every TranscriptVersion's full
    segments blob -- an image route hit by crawlers has no business
    pulling a meeting's entire transcript into memory to decide which
    frame to serve."""
    async with async_session() as session:
        row = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.video_url,
                    MeetingPage.video_format,
                    MeetingPage.source_url_normalized,
                    # WO-229: needed so this route's own _schedule_card_warm
                    # calls can go through fresh_video_url() the same way
                    # /m/{slug} does -- ffmpeg would otherwise be pointed
                    # at a BoxCast page's expired stored video_url.
                    MeetingPage.platform,
                ).where(MeetingPage.slug == slug)
            )
        ).first()
        if row is None:
            return None
        return {
            "id": row[0],
            "video_url": row[1],
            "video_format": row[2],
            "source_url": row[3],
            "platform": row[4],
        }


async def get_thumbnail_meta(
    page_id: int, *, offset_seconds: Optional[int] = None
) -> Optional[dict]:
    """Everything about a stored card frame EXCEPT its bytes -- id,
    offset, etag, content type, size. `offset_seconds=None` asks for the
    page's default frame. Separate from get_thumbnail_bytes() so a
    conditional GET (If-None-Match) can be answered with a 304 without
    ever loading the image.
    """
    async with async_session() as session:
        if not await _thumbnails_available(session):
            return None
        stmt = select(
            MeetingPageThumbnail.id,
            MeetingPageThumbnail.offset_seconds,
            MeetingPageThumbnail.etag,
            MeetingPageThumbnail.content_type,
            MeetingPageThumbnail.byte_size,
        ).where(MeetingPageThumbnail.meeting_page_id == page_id)
        if offset_seconds is None:
            stmt = stmt.where(MeetingPageThumbnail.is_default.is_(True))
        else:
            stmt = stmt.where(MeetingPageThumbnail.offset_seconds == offset_seconds)
        row = (await session.execute(stmt.limit(1))).first()
        if row is None:
            return None
        return {
            "id": row[0],
            "offset_seconds": row[1],
            "etag": row[2],
            "content_type": row[3],
            "byte_size": row[4],
        }


async def get_thumbnail_bytes(thumbnail_id: int) -> Optional[bytes]:
    async with async_session() as session:
        if not await _thumbnails_available(session):
            return None
        row = (
            await session.execute(
                select(MeetingPageThumbnail.image_bytes).where(
                    MeetingPageThumbnail.id == thumbnail_id
                )
            )
        ).first()
        return row[0] if row else None


async def record_search_query(
    keyword: str, jurisdiction: Optional[str], result_count: int
) -> None:
    """Append one row to `search_queries`. Identity-free by design (see
    models.SearchQuery) and non-fatal by design: it runs as a FastAPI
    background task after the response is already on its way, so an
    exception here can only cost a log line, never a search.
    """
    try:
        async with async_session() as session:
            session.add(
                SearchQuery(
                    keyword=keyword,
                    jurisdiction=jurisdiction,
                    result_count=result_count,
                )
            )
            await session.commit()
    except Exception:  # pragma: no cover - defensive, see docstring
        logging.getLogger(__name__).exception("failed to record search query")


async def top_search_keywords(days: int = 30, limit: int = 20) -> list[tuple[str, int]]:
    """Most-typed keywords over the window, most-frequent first.

    Nothing renders this yet -- it is the read side of SearchQuery, here
    so the next round of topic-chip work has real demand data to rank
    against rather than needing to add both the write and the read at
    once. Deliberately lower-cased and grouped, since "Flock" and "flock"
    are the same question.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    func.lower(SearchQuery.keyword).label("kw"),
                    func.count().label("n"),
                )
                .where(SearchQuery.created_at >= since)
                .group_by(func.lower(SearchQuery.keyword))
                .order_by(func.count().desc())
                .limit(limit)
            )
        ).all()
    return [(row[0], row[1]) for row in rows]


async def get_highlight_text(page_id: int) -> Optional[str]:
    """This meeting's stored highlight quote, or None.

    One indexed primary-key read (`meeting_highlights.meeting_page_id` is
    the PK), kept as its own query rather than joined into
    `get_page_by_slug()` -- that function has many callers and none of
    the others want this. Returns None both when nothing was ever
    computed and when the meeting had nothing quotable at all (808 of
    2,362 pages at the 2026-08-23 backfill), so every caller needs a
    fallback rather than treating a quote as guaranteed.
    """
    async with async_session() as session:
        return (
            await session.execute(
                select(MeetingHighlight.text).where(
                    MeetingHighlight.meeting_page_id == page_id
                )
            )
        ).scalar_one_or_none()


async def topic_candidates(days: int = 90, limit: int = 40) -> list[dict]:
    """Phrases people searched for that the curated topic list does not
    cover, ranked by how much demand they represent.

    **This is the human decision workflow, which is the half that was
    actually missing** -- not a reader-facing "suggest a topic" form. A
    form is a worse instrument for the same signal: far lower volume, and
    it records what people *say* they want rather than what they actually
    looked for. Zero-result searches, the single best source of candidate
    topics, are already captured here via `result_count` and are the
    reason `zero_result_rate` is reported per phrase -- a phrase people
    keep searching and never find is either a topic worth curating or a
    corpus gap worth filling, and both are worth a human's attention.

    Excludes anything `archive/topics.py` already matches, so the list is
    only ever things the curated set is missing. Read-only, and adds no
    table: `search_queries` (identity-free by construction -- see its
    model docstring) already holds everything.

    Expect this to be thin at first; the table only started filling
    2026-08-23. An empty list means "no data yet", not "nothing to add".
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    covered = any_topic_pattern()
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    func.lower(SearchQuery.keyword).label("kw"),
                    func.count().label("searches"),
                    func.sum(case((SearchQuery.result_count == 0, 1), else_=0)).label(
                        "zero_results"
                    ),
                )
                .where(SearchQuery.created_at >= since)
                .group_by(func.lower(SearchQuery.keyword))
                .order_by(func.count().desc())
                # Deliberately generous before filtering: the curated-set
                # exclusion below removes most of the head, and the
                # interesting candidates are exactly the ones that were
                # never in it.
                .limit(limit * 10)
            )
        ).all()

    candidates = []
    for keyword, searches, zero_results in rows:
        phrase = (keyword or "").strip()
        # A bare operator-only or single-character query is noise, not a
        # topic.
        if len(phrase) < 3 or covered.search(phrase):
            continue
        zero = int(zero_results or 0)
        candidates.append(
            {
                "phrase": phrase,
                "searches": int(searches),
                "zero_result_searches": zero,
                "zero_result_rate": round(zero / int(searches), 3),
            }
        )
    return candidates[:limit]


async def topic_candidate_preview(phrase: str, sample: int = 5) -> dict:
    """What adding `phrase` to the curated list would actually surface:
    how many archived meetings contain it, and a few titles.

    Answers the question a human needs before curating, without new
    machinery -- `search_corpus` is already the precomputed, indexed text
    every keyword search runs against (see MeetingPage.search_corpus).
    Matched as a plain lowercase substring, the same way Step 1 of
    `list_pages()` does, so the count here is the count a reader would
    get.
    """
    needle = (phrase or "").strip().lower()
    if not needle:
        return {"phrase": "", "meeting_count": 0, "sample": []}

    async with async_session() as session:
        condition = _corpus_contains(needle)
        count = (
            await session.execute(
                select(func.count())
                .select_from(MeetingPage)
                .where(condition, MeetingPage.platform != "unknown")
            )
        ).scalar_one()
        rows = (
            await session.execute(
                select(MeetingPage.slug, MeetingPage.title, MeetingPage.jurisdiction)
                .where(condition, MeetingPage.platform != "unknown")
                .order_by(MeetingPage.date.desc(), MeetingPage.id.desc())
                .limit(sample)
            )
        ).all()

    return {
        "phrase": needle,
        "meeting_count": int(count),
        "already_curated": bool(any_topic_pattern().search(needle)),
        "sample": [
            {"slug": slug, "title": title, "jurisdiction": jurisdiction}
            for slug, title, jurisdiction in rows
        ],
    }


async def pages_with_thumbnails(session, page_ids: Sequence[int]) -> set[int]:
    """The subset of `page_ids` that already have a stored frame -- the
    bulk form of has_thumbnail(), for the state/hub pages that feature a
    dozen meetings at once and would otherwise issue a dozen queries.

    Same "never advertise a card URL that would 404" rule as
    has_thumbnail(): callers use this to decide whether to emit an
    <img> and a VideoObject.thumbnailUrl at all. Unlike /m/{slug}, a
    missing frame here does *not* queue a warm -- a hub listing twelve
    meetings would fire twelve ffmpeg jobs per crawl, and each of those
    pages warms itself when it is actually visited."""
    if not page_ids or not await _thumbnails_available(session):
        return set()
    rows = (
        await session.execute(
            select(MeetingPageThumbnail.meeting_page_id).where(
                MeetingPageThumbnail.meeting_page_id.in_(list(page_ids))
            )
        )
    ).all()
    return {row[0] for row in rows}


async def has_thumbnail(page_id: int) -> bool:
    """Whether this page has ANY stored frame yet -- what /m/{slug} checks
    before advertising an og:image at all. Emitting a card URL that would
    404 is worse than emitting none: Google's validator and every social
    scraper would fetch it, and a broken og:image is its own flag."""
    async with async_session() as session:
        if not await _thumbnails_available(session):
            return False
        row = (
            await session.execute(
                select(MeetingPageThumbnail.id)
                .where(MeetingPageThumbnail.meeting_page_id == page_id)
                .limit(1)
            )
        ).first()
        return row is not None


async def count_thumbnails(page_id: int) -> int:
    async with async_session() as session:
        if not await _thumbnails_available(session):
            return 0
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(MeetingPageThumbnail)
                    .where(MeetingPageThumbnail.meeting_page_id == page_id)
                )
            ).scalar_one()
        )


async def store_thumbnail(
    page_id: int,
    *,
    offset_seconds: int,
    image_bytes: bytes,
    etag: str,
    is_default: bool,
) -> bool:
    """Insert one extracted frame. Returns False (never raises) when the
    table isn't there yet, when the page already has MAX_FRAMES_PER_PAGE
    frames, or when a concurrent writer got there first -- all normal
    outcomes for a best-effort background warm.

    A page has at most one is_default row, same invariant
    TranscriptVersion.is_default keeps: storing a new default clears the
    old one rather than adding a second.
    """
    from ..utils.video_thumbnail import MAX_FRAMES_PER_PAGE

    async with async_session() as session:
        if not await _thumbnails_available(session):
            return False
        existing = (
            await session.execute(
                select(MeetingPageThumbnail).where(
                    MeetingPageThumbnail.meeting_page_id == page_id,
                    MeetingPageThumbnail.offset_seconds == offset_seconds,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return False
        count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(MeetingPageThumbnail)
                    .where(MeetingPageThumbnail.meeting_page_id == page_id)
                )
            ).scalar_one()
        )
        if count >= MAX_FRAMES_PER_PAGE:
            return False
        if is_default:
            for row in (
                (
                    await session.execute(
                        select(MeetingPageThumbnail).where(
                            MeetingPageThumbnail.meeting_page_id == page_id,
                            MeetingPageThumbnail.is_default.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            ):
                row.is_default = False
        session.add(
            MeetingPageThumbnail(
                meeting_page_id=page_id,
                offset_seconds=offset_seconds,
                is_default=is_default,
                image_bytes=image_bytes,
                content_type="image/jpeg",
                etag=etag,
                byte_size=len(image_bytes),
            )
        )
        try:
            await session.commit()
        except IntegrityError:
            # Two background warms raced on the same (page, offset). The
            # unique constraint is the arbiter; the loser just stops.
            await session.rollback()
            return False
        return True


async def list_pages_missing_default_thumbnail(
    limit: int = 25, offset: int = 0, slugs: Optional[Sequence[str]] = None
) -> list[dict]:
    """Pages with a real, extractable video and no default frame stored
    yet -- the work queue for POST /internal/thumbnails/backfill.

    Newest first, because a page that was archived recently is the one
    most likely to be shared or crawled next. Every iframe-embed platform
    (IFRAME_EMBED_VIDEO_FORMATS: youtube, vimeo, viebit) is excluded in
    SQL rather than fetched and filtered in Python -- their `video_url`
    is a player *page*, not media, so ffmpeg can only ever fail on them.
    Was YouTube-only until 2026-08-22, which meant vimeo and viebit rows
    were handed to the sweep and produced failures that could never
    succeed; mirrors video_thumbnail.is_extractable(), and both now read
    the same constant.

    Two more exclusions added 2026-08-30 (WO-85), same "mirrors
    is_extractable()" discipline: `AUDIO_ONLY_VIDEO_FORMATS` (mp3/wav --
    URL-detectable audio-only, no probe needed) and
    `no_video_stream_confirmed_at IS NOT NULL` (audio hiding inside an
    mp4/m3u8 container, confirmed by a real ffprobe call the first time
    extract_and_store() tried and failed against it -- see that column's
    comment on the model). Without the second one, a page like this
    stayed a "candidate" forever: it has no default frame (extraction
    always fails) and no code path ever stopped offering it up again.

    Two ways to select rows, and the *filter* above always applies to
    both -- a page that already has a default frame is never returned,
    however it was asked for:

    * `limit`/`offset` page through the queue newest-first. `offset`
      exists because a page whose extraction *fails* never gets a
      default frame, so it stays in this result set forever, and since a
      sweep works newest-to-oldest those failures pile up as a
      contiguous prefix; without a way to page past them a caller with a
      fixed `limit` stalls the moment they fill a whole window.
    * `slugs` names exact pages instead, ignoring `limit`/`offset`. That
      is what lets a caller choose the *order* work happens in rather
      than accepting newest-first -- specifically, to interleave across
      media hosts and rate-limit one CDN independently of the others
      (see scripts/backfill_meeting_cards.py, and BACKLOG.md's Granicus
      timeout entries for why that host in particular needs it).
    """
    if slugs is not None and not slugs:
        return []
    async with async_session() as session:
        if not await _thumbnails_available(session):
            return []
        has_default = (
            select(MeetingPageThumbnail.id)
            .where(
                MeetingPageThumbnail.meeting_page_id == MeetingPage.id,
                MeetingPageThumbnail.is_default.is_(True),
            )
            .exists()
        )
        where_clauses = [
            MeetingPage.video_url.isnot(None),
            MeetingPage.video_url != "",
            or_(
                MeetingPage.video_format.is_(None),
                # Not just "youtube": vimeo and viebit also store an
                # iframe embed *page* as video_url, so selecting them
                # here pointed ffmpeg at HTML and produced failures that
                # could never succeed -- polluting the sweep's failure
                # set. Mirrors video_thumbnail.is_extractable(); both now
                # read the same constant.
                MeetingPage.video_format.notin_(sorted(IFRAME_EMBED_VIDEO_FORMATS)),
            ),
            # mp3/wav: audio-only, URL-detectable, no probe needed --
            # ffmpeg's `-frames:v 1` can only ever fail against these.
            # Mirrors video_thumbnail.is_extractable()'s
            # is_audio_only_format() check.
            MeetingPage.video_format.notin_(sorted(AUDIO_ONLY_VIDEO_FORMATS)),
            ~has_default,
        ]
        # Audio hiding inside an mp4/m3u8 container -- not URL-detectable,
        # only known once extract_and_store() has actually probed it (see
        # MeetingPage.no_video_stream_confirmed_at's comment). Gated
        # behind the feature-detect so this query still works against a
        # database whose migration hasn't run yet.
        if await _no_video_stream_confirmed_available(session):
            where_clauses.append(MeetingPage.no_video_stream_confirmed_at.is_(None))
        stmt = select(
            MeetingPage.id,
            MeetingPage.slug,
            MeetingPage.video_url,
            MeetingPage.video_format,
            MeetingPage.source_url_normalized,
        ).where(*where_clauses)
        if slugs is not None:
            stmt = stmt.where(MeetingPage.slug.in_(list(slugs)))
        else:
            # id.desc() is a tiebreaker, not decoration: a bulk ingest
            # gives many rows the same created_at, and without it the
            # offset window above is not stable between calls.
            stmt = (
                stmt.order_by(MeetingPage.created_at.desc(), MeetingPage.id.desc())
                .limit(limit)
                .offset(max(0, offset))
            )
        rows = (await session.execute(stmt)).all()
        return [
            {
                "id": r[0],
                "slug": r[1],
                "video_url": r[2],
                "video_format": r[3],
                "source_url": r[4],
            }
            for r in rows
        ]


async def get_meeting_inventory_summary() -> dict:
    """Missing-field counts across EVERY archived page, for GET
    /internal/meeting-inventory/summary (WO-124). One bounded aggregate
    query, never a Python loop over the table -- the point is answering
    "how many pages have no stored meeting body / date / gov id / video /
    transcript?" in one call without paging the whole inventory through
    HTTP first. `no_transcript` uses the same "default version with real
    content" predicate list_pages_for_export()'s has_transcript filter
    does, so the two agree row for row.
    """
    default_with_content = (
        select(TranscriptVersion.id)
        .where(
            TranscriptVersion.meeting_page_id == MeetingPage.id,
            TranscriptVersion.is_default.is_(True),
            TranscriptVersion.content_hash != _EMPTY_CONTENT_HASH,
        )
        .correlate(MeetingPage)
        .exists()
    )

    def _blank(column):
        return or_(column.is_(None), column == "")

    def _count_where(condition):
        return func.count(case((condition, 1)))

    stmt = select(
        func.count().label("total_pages"),
        _count_where(_blank(MeetingPage.meeting_body)).label("missing_meeting_body"),
        _count_where(_blank(MeetingPage.date)).label("missing_date"),
        _count_where(_blank(MeetingPage.title)).label("missing_title"),
        _count_where(_blank(MeetingPage.jurisdiction)).label("missing_jurisdiction"),
        _count_where(_blank(MeetingPage.gov_id)).label("missing_gov_id"),
        _count_where(_blank(MeetingPage.gov_type)).label("missing_gov_type"),
        _count_where(_blank(MeetingPage.video_url)).label("no_video"),
        _count_where(~default_with_content).label("no_transcript"),
    ).select_from(MeetingPage)
    async with async_session() as session:
        row = (await session.execute(stmt)).one()
    return dict(row._mapping)


# How many example pages one host's row carries. Enough to recognise the
# government by eye (a title and a URL are usually all it takes) without
# turning a 126-host answer into a 418-row dump.
UNIDENTIFIED_EXAMPLES_PER_HOST = 5


async def list_unidentified_pages(host: Optional[str] = None, limit: int = 200) -> dict:
    """Every archived page with no government yet, grouped by the host
    it came from -- WO-256, the audit's §6, recommendation A restricted to
    internal use.

    **Why by host.** This is the exact shape of the job it exists for.
    Every identity work order so far (WO-209, 210, 214, 215, 221, and the
    audit itself) started by pulling `GET /internal/export/pages` and
    grepping it, then worked host by host, because a host is what a pin is
    written against. 418 of 8,222 pages had no government on 2026-09-11,
    across 126 hosts; 27% of them were on the four confirmed
    multi-government hosts and need a per-video or per-channel pin, and
    the rest were mostly single-government Cablecast/Swagit/Castus hosts
    with 1-3 pages each -- a same-day pin away from being fully keyed.
    Sorting by page count puts the biggest wins first.

    **Deliberately internal and not a `/j/` page.** A public per-host page
    would be 126 thin, near-duplicate pages all saying "we don't know
    whose meeting this is" -- exactly the thin-content pattern
    `STATE_HUB_PAGES.md` §1 diagnosed Google penalising these hubs for.
    The reader-facing answer stays what it is today: no public page for a
    video until a real `gov_id` exists.

    Every field is stored, never inferred. `already_keyed_governments` is
    the set of real `gov_id`s that already have pages on this host, and
    `adopted_by` is the one the §5 inclusion rule actually applies --
    populated only for a host with exactly one such government that is not
    a `MULTI_GOV_HOSTS` host, which is the same answer `/j/` renders from.
    """
    limit = max(1, min(limit, 500))
    wanted_host = (host or "").strip().lower() or None
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.title,
                    MeetingPage.date,
                    MeetingPage.jurisdiction,
                    MeetingPage.gov_id,
                    MeetingPage.platform,
                    MeetingPage.source_url_normalized,
                    MeetingPage.video_url,
                )
                .where(
                    or_(
                        MeetingPage.gov_id.is_(None),
                        MeetingPage.gov_id == "",
                        MeetingPage.gov_id.like("rtr:unknown:%"),
                    )
                )
                .order_by(MeetingPage.id.asc())
            )
        ).all()

        buckets: dict[str, dict] = {}
        for (
            page_id,
            slug,
            title,
            date,
            jurisdiction,
            gov_id,
            platform,
            url,
            video_url,
        ) in rows:
            page_host = (urlparse(url or "").netloc or "").lower().split(":")[0]
            if wanted_host and page_host != wanted_host:
                continue
            b = buckets.setdefault(
                page_host,
                {
                    "host": page_host,
                    "pages": 0,
                    "blank_gov_id": 0,
                    "placeholder_gov_id": 0,
                    "multi_government_host": is_multi_gov_host(page_host),
                    "already_keyed_governments": [],
                    "adopted_by": None,
                    "examples": [],
                },
            )
            b["pages"] += 1
            if gov_id:
                b["placeholder_gov_id"] += 1
            else:
                b["blank_gov_id"] += 1
            if len(b["examples"]) < UNIDENTIFIED_EXAMPLES_PER_HOST:
                b["examples"].append(
                    {
                        "id": page_id,
                        "slug": slug,
                        "title": title,
                        "date": date,
                        "jurisdiction": jurisdiction,
                        "gov_id": gov_id,
                        "platform": platform,
                        "source_url": url,
                        "video_url": video_url,
                    }
                )

        hosts = {h for h in buckets if h}
        if hosts:
            keyed = (
                await session.execute(
                    select(MeetingPage.gov_id, MeetingPage.source_url_normalized).where(
                        MeetingPage.gov_id.is_not(None),
                        MeetingPage.gov_id != "",
                        ~MeetingPage.gov_id.like("rtr:unknown:%"),
                        _host_url_condition(hosts),
                    )
                )
            ).all()
            for gov_id, url in keyed:
                page_host = (urlparse(url or "").netloc or "").lower().split(":")[0]
                b = buckets.get(page_host)
                if b is not None and gov_id not in b["already_keyed_governments"]:
                    b["already_keyed_governments"].append(gov_id)

    for b in buckets.values():
        b["already_keyed_governments"].sort()
        if len(b["already_keyed_governments"]) == 1 and not b["multi_government_host"]:
            b["adopted_by"] = b["already_keyed_governments"][0]

    ordered = sorted(
        buckets.values(), key=lambda b: (-b["pages"], b["host"] or "\uffff")
    )
    return {
        "total_pages": sum(b["pages"] for b in ordered),
        "total_hosts": len(ordered),
        "on_multi_government_hosts": sum(
            b["pages"] for b in ordered if b["multi_government_host"]
        ),
        "already_adopted_by_a_hub": sum(b["pages"] for b in ordered if b["adopted_by"]),
        "limit": limit,
        "hosts": ordered[:limit],
    }

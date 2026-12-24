"""Work through the on-demand-transcription backlog locally, on this Mac,
using a bigger faster-whisper model than the cloud worker can afford.

Why this needs its own script rather than just widening worker/main.py's
own model_size: worker/transcription_engine.py's FasterWhisperEngine
docstring measures this directly -- "small" OOM-killed Render's 2GB
worker plan on a real 900s chunk, so "tiny" is the real deployed default,
not a quality choice. `"tiny"`'s real accuracy against actual meeting
audio has two confirmed, non-hypothetical failure modes (see BACKLOG.md's
"On-demand transcription" section): a meaning-changing mistranscription
("this meeting is adjourned" heard as "this meeting is a joke", a real
named official's real meeting) and a near-total transcription failure on
a genuinely-spoken stretch of a real Napa meeting (~17 repeats of
"Testing one, two, three" plus fabricated Spanish-looking text where real
English speech was happening). A local Mac isn't under Render's 2GB
ceiling, so the entire point of running this here is to use a real,
bigger model against the same real backlog.

As of this script's own first run there were ~209 archived meetings with
no transcript (https://redtaperecordings.com/meetings?has_transcript=false)
-- some genuinely untranscribable (no video, an unreadable stream, a real
recording under 5 minutes), but a real chunk of it is just transcribable
video waiting its turn in a slow, one-at-a-time cloud queue. This script
works that backlog down, off to the side, without touching the worker's
own queue at all.

Deliberately does NOT touch the `transcription_jobs` table or
claim_next_chunk()/report_chunk_result() -- those are explicitly
single-worker-process-safe only (see claim_next_chunk()'s own docstring
in archive/db/crud.py), and this script is a second, independent process
that could run at the same time as the real worker. Instead, this follows
scripts/fetch_youtube_transcripts.py's established pattern: discover
candidates via a small token-gated /internal/* endpoint
(GET /internal/transcription-backlog, the batch, any-platform counterpart
to /internal/transcript-wanted's YouTube-only queue), re-resolve each
meeting fresh via the same app/platforms/base.py adapter registry the
worker and resolver both use, transcribe locally, then push the finished
transcript back through the same idempotent, content-hash-deduped
POST /internal/ingest every other transcript source already goes
through -- so a rare race with the cloud worker picking up the same page
just gets deduped, not double-versioned. Pushes with `"source":
"transcribed"` explicitly (see IngestRequest.source and
crud.ingest_resolution()'s own docstring in archive/main.py /
archive/db/crud.py) -- omitting it would silently mislabel this as a
"sourced" (i.e. authoritative-government-caption) version, losing the
real AI-transcript disclaimer meeting_page.html already renders for
source=="transcribed" content. That disclaimer matters more here than
for the worker's own output, not less: this script deliberately favors
bigger/slower models over the worker's "tiny", but it's still Whisper,
still capable of the same hallucination failure modes documented above,
just less often.

**Model size default, chosen from real local RAM, not a guess** (see
_pick_default_model_size()'s own docstring for the reasoning and the
exact thresholds) -- override with --model-size small|medium|large-v3|...
any faster-whisper model_size string.

**No chunk-size-driven memory concern locally** (unlike the worker, whose
450s default chunk size exists specifically to keep faster-whisper's
peak RSS under Render's 2GB ceiling -- see app/platforms/media_probe.py's
chunk_size_seconds_for_platform(), which this script therefore calls with
`memory_constrained=False`) -- this Mac has real RAM to spare.
Chunking is kept anyway (CHUNK_SIZE_SECONDS below, same 900s value, for
every platform except Granicus -- see this script's own residual gap
noted at that constant's definition) for a *different* reason: app/
platforms/media_probe.py's shared `_run()` helper (used by both
probe_duration() and extract_chunk_audio(), and by the production
worker) enforces a 120-second subprocess timeout per ffmpeg/ffprobe call
-- proven safe at 900s-per-call for most platforms in production, but
NOT for Granicus specifically (24/24 real chunk-timeout failures on a
cold CDN fill, measured 2026-08-25 -- see BACKLOG_DONE.md), and untested
at multi-hour single-pass extraction against a slow/rate-limited
government source generally. Raising or removing that shared timeout
would affect the worker's own reliability boundary too, not just this
script, so it wasn't touched here on a guess. --chunk-seconds is exposed
if a larger value is ever verified safe against a real slow source, or a
smaller one is needed for a specific Granicus meeting today.

**One transient failure no longer costs a whole meeting (2026-08-22).**
Every call that reaches a live government source -- finder.resolve(),
probe_duration(), extract_chunk_audio() -- retries with backoff (see
MEDIA_ATTEMPTS below and app/utils/retry.py), and a chunk that still fails
checkpoints the chunks already transcribed so the next run resumes instead
of starting over (--no-resume opts out). Ten-plus real cases across three
sessions drove this, including four meetings recorded as permanently
unresolvable that all succeeded on an unchanged re-run minutes later, and
one 55-chunk meeting that discarded 50 finished chunks after failing on
chunk 51. See transcribe_meeting()'s own docstring and BACKLOG.md.

Usage (from the repo root, with the venv active):
    python scripts/transcribe_backlog_locally.py --dry-run
    python scripts/transcribe_backlog_locally.py --limit 3
    python scripts/transcribe_backlog_locally.py --model-size medium --limit 1
    # Manual re-transcription of one already-live page (e.g. cleaning up a
    # transcript affected by a since-fixed bug) -- --promote makes the fresh
    # version the page's default immediately instead of leaving it as a
    # non-default version nothing points to. See --promote's own --help text.
    python scripts/transcribe_backlog_locally.py --url "https://example.com/meeting" --promote
    # A specific, pre-filtered candidate list (WO-136, 2026-09-09) -- one
    # line per meeting, bypassing the oldest-first backlog queue the same
    # way --url does, but for many meetings in one run instead of one.
    # WO-1176: pass FULL tier-3 queue lines (url<TAB>source_url<TAB>gov_id
    # <TAB>title<TAB>date<TAB>meeting_body), not bare URLs, so the
    # government is kept -- a bare URL on a shared host (drive.google.com,
    # dropbox.com, ...) is filed as rtr:unknown:<host>.
    python scripts/transcribe_backlog_locally.py --urls-file /tmp/wo136_candidates.txt --cpu-threads 2 --chunk-cooldown-seconds 30

**Thermal pacing, for a real unattended run against a 1000+-meeting queue
on an older/fanless Mac (2026-08-21).** Nothing above throttles CPU usage
at all by default (fine for a --limit 1-3 spot check) -- a genuinely long
batch can run the CPU at a sustained high clock for hours at a stretch
otherwise, a real overheating risk on hardware without a lot of thermal
headroom. Two independent knobs, meant to be used together:
  --cpu-threads N        Caps CTranslate2 to N CPU threads (default: half
                          this machine's real physical core count -- see
                          _pick_default_cpu_threads()).
  --chunk-cooldown-seconds N
                          Sleeps N seconds after every ~900s chunk (see
                          _thermal_pace()) -- a real rest built into the
                          natural per-chunk boundary, not just between
                          meetings. Also checks macOS's own CPU_Speed_Limit
                          (`pmset -g therm`, no sudo needed) after each
                          cooldown and waits longer if the OS has already
                          started throttling -- see --thermal-poll-seconds.
Live-verified against a real ~5.25-hour meeting (Albemarle, NC) at
--cpu-threads 2: CPU_Speed_Limit stayed at 100% (no throttling) for the
whole run. Also worth running the whole invocation under `caffeinate -s`
(prevents sleep on AC power only -- matches this being plugged in for an
overnight run) so a display/idle sleep doesn't stall a chunk mid-extraction:
    python scripts/transcribe_backlog_locally.py --cpu-threads 2 --chunk-cooldown-seconds 30
    caffeinate -s python scripts/transcribe_backlog_locally.py --cpu-threads 2 --chunk-cooldown-seconds 30

Requires ARCHIVE_BASE_URL and ARCHIVE_INGEST_TOKEN in the repo's local
.env (same as scripts/bulk_ingest.py / fetch_youtube_transcripts.py),
ffmpeg/ffprobe on PATH (same as the resolver/worker services need --
see media_probe.py's own docstring), and `faster-whisper` installed --
deliberately NOT added to requirements-dev.txt (a heavy, CTranslate2-
backed, CPU-inference-only dependency genuinely irrelevant to every other
dev workflow in this repo, same "local tooling only" reasoning
requirements-dev.txt already documents for youtube-transcript-api):
    pip install faster-whisper "av<19"
(av 19 breaks faster-whisper's audio decoding, WO-1978; or
`pip install -r worker/requirements.txt`, which already has it plus
this script's other imports).
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from urllib.parse import quote

import certifi

# Must run before `import aiohttp` -- confirmed live 2026-08-21: a fresh
# Homebrew-Python venv has an empty default SSL trust store, and
# aiohttp/connector.py builds+caches its default SSLContext as a
# module-level statement, evaluated the instant `import aiohttp` runs, not
# lazily on first connection -- so this has to exist before that import
# line, not just before this script's own first network call. See
# CLAUDE.md's matching convention bullet for the full incident writeup
# (a real batch of 48 queue URLs got silently dropped the first time this
# fix was applied after the import instead of before it).
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

import aiohttp  # noqa: E402
import yt_dlp  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms import register_all_finders  # noqa: E402
from app.platforms.base import UnsupportedPlatformError, detect_platform, get_finder  # noqa: E402
from app.platforms.youtube import YouTubeAssetFinder  # noqa: E402
from app.platforms.coverage_check import (  # noqa: E402
    NO_SOUND_WARNING,
    is_source_end_failure,
    no_audio_after,
    own_transcript_early_end_warning,
    recording_is_silent,
)
from app.platforms.queue_probe import (  # noqa: E402
    BARE_VIDEO_LINK_PLATFORMS,
    apply_queue_metadata,
    parse_queue_entry,
    web_source_url,
)
from app.platforms.media_probe import (
    chunk_size_seconds_for_platform,
    extract_chunk_audio,
    extract_chunk_audio_splitting_on_timeout,
    extract_full_audio,
    is_plausible_meeting_duration,
    probe_duration,
    probe_multi_clip_chunk_plan,
    should_cache_whole_audio,
    slice_cached_audio,
    transcription_media_url,
)  # noqa: E402
from app.platforms.reresolve import reresolve_for_transcription  # noqa: E402
from app.utils.retry import retry_async  # noqa: E402
from app.utils.url_normalize import normalize_url  # noqa: E402
from app.utils.vtt_parser import detect_language_from_texts  # noqa: E402
from worker.segment_utils import (  # noqa: E402
    chunk_count,
    chunk_duration,
    chunk_start,
    is_last_window_of_source,
    merge_chunk_segments,
    shift_segments,
    trim_short_repetition_loops,
)

# Real bug, confirmed live 2026-08-16/17: this script's own progress output
# (`print(...)`) fully buffers when stdout is redirected to a file/pipe --
# which is how it's actually run for an unattended overnight batch -- so a
# multi-hour run showed *zero* output in its log file despite being
# demonstrably alive (high CPU). The only reason anything showed up at all
# was that media_probe.py's `logger.warning()`/`logger.info()` calls happen
# to flush immediately: `logging.StreamHandler.emit()` calls `self.flush()`
# after every record, regardless of the underlying stream's buffering mode
# -- unlike bare `print()`, which just writes into libc's block buffer and
# waits. Fix: route this script's own output through the same `logging`
# module, configured the same way worker/main.py's standalone process
# already does it (`logging.basicConfig(level=logging.INFO)` at import
# time, module-level `getLogger(...)`) rather than inventing a third
# output style. `stream=sys.stdout` (matching where this script's own
# `print()` calls already went) and `force=True` (so this wins even if
# some import above it already touched logging config) are the two
# additions beyond worker/main.py's bare call. Configuring the *root*
# logger here also means media_probe.py's existing logger.* calls --
# previously the only thing visibly live in a redirected run, for reasons
# no one following this script would guess -- now share the exact same
# timestamped format as everything else instead of standing out as an
# unexplained exception.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
    force=True,
)
logger = logging.getLogger("rtr_transcribe_backlog")

INGEST_TIMEOUT = aiohttp.ClientTimeout(
    total=65
)  # matches archive_client.PUSH_TIMEOUT -- tolerates a Render cold start
# Gentler than bulk_ingest.py's 1.5s isn't needed here -- this script hits
# each government source once per meeting (a fresh resolve), not a whole
# playlist worth of rapid requests, so REQUEST_DELAY_SECONDS only paces
# the loop between *meetings*, not within one. Kept modest anyway as a
# basic courtesy to the source sites.
REQUEST_DELAY_SECONDS = 2.0

# The whisper-engine fallback default when neither --chunk-seconds nor a
# platform-specific override applies -- matches app/platforms/media_probe.py's
# chunk_size_seconds_for_platform() own _UNCONSTRAINED_DEFAULT_CHUNK_SIZE_
# SECONDS, which is the branch this script takes (WO-94: the worker's own
# non-Granicus default is 450s now, for RAM reasons that don't apply here --
# see _chunk_seconds_for() below). As of
# WO-75 (2026-08-30) this script calls that shared function per-meeting, in
# process_one(), once each candidate's real platform is known -- the same
# per-page resolution the two real job-creation paths (app/main.py,
# worker/main.py) already do -- so a Granicus meeting run through this
# script now gets that function's smaller 300s Granicus chunk size
# automatically, closing the gap BACKLOG.md previously tracked here. This
# constant now only matters as the value shown in --chunk-seconds' own
# --help text and the "Run started" log line; the real per-meeting decision
# lives in process_one(). Kept at 900 for a different reason than the
# worker's own real one anyway (RAM headroom, irrelevant on this Mac) --
# see the module docstring above for why this exists at all.
CHUNK_SIZE_SECONDS = 900

# Default --chunk-seconds for --engine gemini, deliberately much smaller
# than CHUNK_SIZE_SECONDS above -- see --chunk-seconds' own --help text
# for the arithmetic (a 900s chunk alone is ~22500 estimated input tokens,
# more than double the free tier's entire 10000-tokens/minute budget in
# one call). 180s is ~4500 estimated tokens -- comfortably under budget
# with real margin for GeminiTranscriptionEngine's own rate-limiter pacing
# to work with across a multi-chunk meeting, rather than every single
# chunk needing its own wait.
GEMINI_DEFAULT_CHUNK_SECONDS = 180

# --- Retry/backoff for this script's own calls to the Archive API ----------
# Real incident, 2026-08-16/17: the very first HTTP call a real overnight
# run makes (GET /internal/transcription-backlog, fetching the whole 40-
# candidate list before the main loop even starts) hit a transient 502 from
# unrelated deploy activity elsewhere, and the entire script exited on the
# unhandled exception -- losing the run, not just one candidate. The
# per-meeting loop already has its own try/except (one meeting's failure is
# logged and the loop continues), but that resilience never covered this
# call, or the per-meeting ingest push either.
#
# Same exponential-backoff-with-jitter shape as
# app/platforms/granicus.py's `_fetch_page()`
# (`(2**attempt) * random.uniform(0.5, 1.5)`), scaled up with a bigger base
# delay since these calls can afford to be patient (a few minutes of
# backoff is nothing against an hours-long unattended run). The retry
# *predicate* is deliberately narrower than granicus.py's, though:
# granicus.py retries on any status >=400 because it's scraping arbitrary
# third-party government sites, where even a 403 can be a transient
# bot-block that clears up. These calls are all to *our own* Archive API
# with *our own* token -- a 4xx here (bad/missing ARCHIVE_INGEST_TOKEN, a
# malformed payload) is a real, static problem that retrying for minutes
# can't fix, so only 5xx responses and connection-level failures (timeout,
# DNS, connection reset) are treated as retryable.
MAX_RETRIES = 6
RETRY_BASE_DELAY_SECONDS = 5.0
RETRY_MAX_DELAY_SECONDS = 90.0

# --- Retry/backoff for the *live media* calls (a different target) ---------
# The constants above cover this script's calls to our own Archive API. These
# cover the two calls that go out to a real government source instead:
# finder.resolve() (and the probe_duration() that immediately follows it) and
# extract_chunk_audio(). Same policy shape, via the shared helper in
# app/utils/retry.py -- see its docstring for why the "which failures are
# retryable" discipline is the part being reused, not the arithmetic.
#
# Ten-plus confirmed real cases motivated this (BACKLOG.md's own entry has
# them all); the two that shape these numbers:
#   * 4/4 meetings recorded as permanently unresolvable -- Diamond Bar CA,
#     Genesee County MI, Sullivan County NY, Brookhaven NY -- all succeeded
#     on an unchanged re-run minutes later, and Diamond Bar's stored
#     video_url was still live and reachable the whole time. And 3 of 4
#     failed `new.swagit.com` extractions succeeded on an *immediate* retry,
#     with a manual ffmpeg against the exact same URL finishing in ~12s both
#     times -- i.e. the hang was in this script's own long sequential run,
#     not the source.
#   * The honest limit, also confirmed: Odessa needed a *third* attempt, and
#     Brookhaven NY later failed two immediate back-to-back retries
#     identically (same `ffmpeg timed out ... @ 0s`, same CDN host
#     cpmedia.azureedge.net). MEDIA_ATTEMPTS=2 is the settled default, not a
#     claim that one retry is enough for every case -- it's a named constant
#     specifically so it's tunable when a run says otherwise.
# Short backoff on purpose (~5-15s for the first retry, given the 0.5-1.5x
# jitter): the failures above cleared in seconds-to-minutes, and unlike the
# Archive-API retries this one sits inside a per-meeting budget an operator
# is watching.
MEDIA_ATTEMPTS = 2
MEDIA_RETRY_BASE_DELAY_SECONDS = 10.0
MEDIA_RETRY_MAX_DELAY_SECONDS = 60.0

# How big a gap between wall-clock time and processing time counts as "the
# machine probably slept or lost network," not just "this chunk took a
# while" -- see _note_if_suspended()'s own docstring below for why the
# *skew* between the two clocks (not the absolute elapsed time) is the
# right signal, and why 120s is safely above normal scheduling jitter while
# still well below how long a real Whisper chunk can legitimately run.
SUSPEND_GAP_THRESHOLD_SECONDS = 120.0

# Where a finished-but-not-yet-ingested transcription gets saved if
# /internal/ingest fails even after _request_json()'s own retries are
# exhausted -- see _save_local_backup()'s docstring. Gitignored (local-only
# scratch output, never meant to be committed).
FAILED_INGEST_DIR = (
    Path(__file__).resolve().parent.parent / "local_transcription_backups"
)

# Where a *partially* transcribed meeting is checkpointed when a chunk fails
# after earlier chunks already succeeded -- see _save_partial_progress().
# Under FAILED_INGEST_DIR (same gitignored local-scratch tree) but its own
# subdirectory, because the two hold genuinely different things: a file in
# FAILED_INGEST_DIR is a *finished* transcript that only failed to push and
# can be re-pushed with a plain curl, while one of these is an *unfinished*
# meeting that this script picks back up on the next run.
PARTIAL_PROGRESS_DIR = FAILED_INGEST_DIR / "partial"

# How old a file directly in FAILED_INGEST_DIR has to be before
# _warn_about_stale_backups() calls it out at startup -- see that
# function's own docstring (Gap 2, WO-82, 2026-08-30, see BACKLOG.md). No
# tighter existing "how stale is stale" convention was found elsewhere in
# this repo's scripts to match (scripts/inbox_triage_ledger.py's
# LOOKBACK_DAYS/RETENTION_GRACE_DAYS govern a Gmail-dedupe window, a
# different kind of staleness), so this uses the backlog entry's own
# suggested threshold directly.
STALE_BACKUP_THRESHOLD_SECONDS = 24 * 60 * 60


class _RetryableHTTPError(Exception):
    """Raised internally by _request_json() for a 5xx response, so the same
    except clause that already catches aiohttp's own connection-level
    errors (timeout, DNS, reset) also catches this -- one retry loop, one
    backoff policy, for both failure shapes."""


async def _request_json(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    label: str,
    max_retries: int = MAX_RETRIES,
    **kwargs,
) -> dict:
    """Shared retrying request helper for every call this script makes to
    its own Archive API (candidate list fetch, ingest push, promote). See
    the module-level comment above for the retry policy and why 4xx
    responses fail immediately instead of retrying. `label` is a short
    plain-English description of the call, used only in the retry/failure
    log lines (e.g. "candidate list fetch", "ingest push for
    https://..."), so a retry shows up as a legible, specific log line
    instead of looking like the process silently hanging.
    """
    last_error: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            async with session.request(method, url, **kwargs) as response:
                if response.status >= 500:
                    text = await response.text()
                    raise _RetryableHTTPError(
                        f"HTTP {response.status} for {label}: {text[:200]}"
                    )
                if response.status >= 400:
                    text = await response.text()
                    raise RuntimeError(
                        f"{label} failed ({response.status}) -- not retrying, this looks "
                        f"like a real config/request problem rather than a transient one: "
                        f"{text[:300]}"
                    )
                return await response.json()
        except (_RetryableHTTPError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            last_error = e
            if attempt == max_retries - 1:
                break
            delay = min(
                RETRY_MAX_DELAY_SECONDS,
                RETRY_BASE_DELAY_SECONDS * (2**attempt) * random.uniform(0.5, 1.5),
            )
            logger.warning(
                "%s failed (attempt %d/%d): %s -- retrying in %.0fs "
                "(this is an automatic retry, not the process hanging)",
                label,
                attempt + 1,
                max_retries,
                str(e)[:200],
                delay,
            )
            await asyncio.sleep(delay)
    raise RuntimeError(f"{label} failed after {max_retries} attempts: {last_error}")


def _note_if_suspended(wall_before: float, mono_before: float, context: str) -> None:
    """Makes "the machine slept or lost network mid-run" a visible log line
    instead of a silent, unexplained gap -- the real, non-developer-facing
    ask this run's brief called out: someone watching an overnight run
    shouldn't have to infer a suspend from CPU-usage graphs or a stack
    trace.

    Can't prevent macOS from sleeping from inside a Python script, and
    doesn't try to; this only makes what already happened legible.

    The signal: `time.monotonic()` stops advancing while the machine is
    asleep, but `time.time()` (wall clock) jumps forward by the real
    elapsed time on wake, since it's kept in sync with the real-time clock.
    So the *skew* between the two -- not the absolute elapsed time, which a
    single real Whisper chunk can legitimately spend 10-20+ minutes of
    continuous CPU work on -- is what actually indicates a suspend.
    Ordinary scheduling jitter is nowhere near
    SUSPEND_GAP_THRESHOLD_SECONDS (120s); an actual sleep or a long dropped
    connection produces a skew equal to however long that lasted, easily
    minutes to hours.
    """
    wall_elapsed = time.time() - wall_before
    mono_elapsed = time.monotonic() - mono_before
    gap = wall_elapsed - mono_elapsed
    if gap > SUSPEND_GAP_THRESHOLD_SECONDS:
        logger.warning(
            "Detected a ~%.0f-minute gap during %s where real time passed far faster than "
            "processing time -- the machine most likely went to sleep, or lost network long "
            "enough to stall a request, partway through. The run is continuing on its own; "
            "no action needed unless this keeps happening.",
            gap / 60.0,
            context,
        )


def _save_local_backup(payload: dict, slug: str) -> Path:
    """Writes a finished-but-not-yet-ingested transcription payload to disk.

    Only called when /internal/ingest fails even after _request_json()'s
    own retries are exhausted. At that point the expensive part -- local
    Whisper compute, realistically minutes to well over an hour for a long
    meeting -- is already done; the only thing actually lost by just
    logging FAILED and moving on to the next candidate would be that
    finished work, which is a much bigger loss than the network call that
    failed. `payload` here must already be the exact, complete JSON body
    _ingest() POSTs -- including `input_url_normalized`/`source`, both
    added by process_one() *before* calling _ingest() (see its call site)
    specifically so this backup is recoverable as-is. Recovering it later
    is a plain
    `curl -X POST $ARCHIVE_BASE_URL/internal/ingest -H "Authorization: Bearer $ARCHIVE_INGEST_TOKEN" -d @<path>`,
    not a re-transcription.

    (Until WO-82, 2026-08-30: this was called with the payload *before*
    those two fields were added, which is why that curl command 422'd on
    a real recovery attempt -- confirmed live recovering
    chino-valley-az-2026-02-10-town-council-meeting, see BACKLOG.md's
    matching entry. Moving the field-adding earlier, into process_one(),
    was simpler than teaching this function -- or the recovery docs -- to
    know about fields that are really process_one()'s business.)
    """
    FAILED_INGEST_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(slug))[:100]
    path = FAILED_INGEST_DIR / f"{ts}_{safe_slug}.json"
    path.write_text(json.dumps(payload, indent=2))
    return path


def _warn_about_stale_backups(*, now: Optional[float] = None) -> None:
    """Logs a clear, named warning for any file sitting directly in
    FAILED_INGEST_DIR (local_transcription_backups/) older than
    STALE_BACKUP_THRESHOLD_SECONDS. Called once at the top of every run.

    Gap 2, WO-82 (2026-08-30, see BACKLOG.md): a file here is a *finished*
    transcription -- real, possibly hours of local Whisper compute -- that
    only failed to push to /internal/ingest (see _save_local_backup()).
    Before this, nothing surfaced that one was sitting there; the real
    chino-valley-az-2026-02-10-town-council-meeting backup went
    unrecovered for 2 full days, found only because someone happened to
    go looking in this gitignored directory. This makes that visible the
    next time anyone runs this script instead of relying on that.

    Deliberately just a log line -- no Sentry/inbox-triage integration.
    That's a real possible follow-up (flagged in BACKLOG.md) but out of
    scope here: this script runs interactively/unattended-but-watched on
    someone's own Mac, not as a background service with an existing
    alerting path the way the cloud worker does.

    Only looks directly in FAILED_INGEST_DIR (`*.json` there), not
    PARTIAL_PROGRESS_DIR underneath it -- a partial-progress checkpoint
    sitting between runs is the resume mechanism working as intended (see
    _save_partial_progress()), not an anomaly; a file directly in
    FAILED_INGEST_DIR always is one.

    `now` is injectable for tests; defaults to the real wall clock.
    """
    if not FAILED_INGEST_DIR.is_dir():
        return
    now = now if now is not None else time.time()
    stale = []
    for path in sorted(FAILED_INGEST_DIR.glob("*.json")):
        try:
            age_seconds = now - path.stat().st_mtime
        except OSError:
            continue
        if age_seconds > STALE_BACKUP_THRESHOLD_SECONDS:
            stale.append((path, age_seconds))
    if not stale:
        return
    logger.warning(
        "%d finished-but-unpushed transcription backup(s) in %s are more than a day old and "
        "may still need manual recovery (see _save_local_backup()'s docstring for the recovery "
        "command): %s",
        len(stale),
        FAILED_INGEST_DIR,
        ", ".join(f"{p.name} ({age / 3600:.0f}h old)" for p, age in stale),
    )


def _partial_progress_path(source_url: str) -> Path:
    """Deterministic per-meeting checkpoint filename. Keyed by a hash of the
    source URL rather than the slug: the --url path has no real slug (it
    passes the normalized URL through as one), and a URL can contain
    anything a filename can't."""
    digest = hashlib.sha1(source_url.encode("utf-8")).hexdigest()[:16]
    return PARTIAL_PROGRESS_DIR / f"partial_{digest}.json"


def _save_partial_progress(
    source_url: str,
    *,
    segments: list,
    chunks_done: int,
    total_chunks: int,
    chunk_size_seconds: int,
    duration: float,
    reason: str,
) -> Path:
    """Checkpoints the chunks transcribed so far when a meeting fails
    partway through, so the next run resumes instead of starting over.

    The real case this exists for (BACKLOG.md): a
    `pub-3ce.escribemeetings.com` meeting of 55 chunks (~13.75 hours)
    transcribed **50 chunks successfully**, then failed on chunk 51/55 --
    and the entire ~44-minute run was discarded, not just the bad chunk.
    Whisper compute is by far the most expensive thing this script does;
    one transient ffmpeg failure at 91% complete should cost the failed
    chunk, not the other fifty.

    Segments are stored already shifted to whole-meeting-relative times
    (see transcribe_meeting()), so a resume just continues appending. The
    `chunk_size_seconds`/`total_chunks`/`duration` fields are recorded
    specifically so _load_partial_progress() can refuse a checkpoint that
    no longer describes the same meeting -- a re-run with a different
    --chunk-seconds, or a source whose real duration changed, must start
    over rather than splice mismatched offsets together.
    """
    PARTIAL_PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
    path = _partial_progress_path(source_url)
    path.write_text(
        json.dumps(
            {
                "source_url": source_url,
                "chunk_size_seconds": chunk_size_seconds,
                "total_chunks": total_chunks,
                "duration": duration,
                "chunks_done": chunks_done,
                "failed_on_chunk": chunks_done + 1,
                "reason": reason,
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "segments": segments,
            },
            indent=2,
        )
    )
    return path


def _load_partial_progress(
    source_url: str,
    *,
    chunk_size_seconds: int,
    total_chunks: int,
    duration: float,
) -> Tuple[int, list]:
    """`(chunks_already_done, their_segments)` from a previous run's
    checkpoint, or `(0, [])` if there isn't a usable one.

    Refuses (and says so) any checkpoint whose recorded chunking doesn't
    match this run's: a different --chunk-seconds, a different total chunk
    count, or a source duration that has moved by more than a second all
    mean the stored segment offsets no longer line up with the chunks about
    to be transcribed. Starting over is cheap compared to publishing a
    transcript with spliced, wrong timestamps -- the deep links are the
    whole product.
    """
    path = _partial_progress_path(source_url)
    if not path.exists():
        return 0, []
    try:
        saved = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        logger.warning("Ignoring an unreadable partial-progress file at %s", path)
        return 0, []

    mismatch = None
    if saved.get("chunk_size_seconds") != chunk_size_seconds:
        mismatch = "a different --chunk-seconds"
    elif saved.get("total_chunks") != total_chunks:
        mismatch = "a different total chunk count"
    elif abs(float(saved.get("duration") or 0) - duration) > 1.0:
        mismatch = "a different source duration"
    if mismatch:
        logger.info(
            "Ignoring the partial-progress file at %s (%s) -- transcribing this "
            "meeting from the start instead",
            path,
            mismatch,
        )
        return 0, []

    chunks_done = int(saved.get("chunks_done") or 0)
    segments = saved.get("segments") or []
    if chunks_done <= 0 or not segments or chunks_done >= total_chunks:
        return 0, []
    return chunks_done, segments


def _clear_partial_progress(source_url: str) -> None:
    """Drops a meeting's checkpoint once it finishes -- otherwise a stale
    file would sit in the local scratch tree forever, and (worse) a later
    re-transcription of the same URL via --url would silently resume from
    it instead of transcribing fresh."""
    _partial_progress_path(source_url).unlink(missing_ok=True)


def _retryable_extraction_failure(outcome: tuple) -> Optional[str]:
    """What counts as a retryable `extract_chunk_audio()` failure -- the
    same "don't paper over a permanently-broken target" discipline
    _request_json() applies to a 4xx (see app/utils/retry.py's docstring).

    Retryable: a 120s timeout, a non-zero ffmpeg exit, an empty or
    undecodable output file -- every confirmed real case so far has been
    one of these, and 3 of 4 real `new.swagit.com` failures cleared on an
    immediate retry.

    Not retryable: ffmpeg missing from PATH. That's a broken machine, not a
    flaky CDN, and it would fail identically for every chunk of every
    meeting -- waiting 15 seconds to confirm that wastes an unattended
    run's time exactly the way retrying a bad token would.
    """
    extracted, error = outcome
    if extracted:
        return None
    if error and "not found on PATH" in error:
        return None
    return error or "ffmpeg extraction failed"


def _base_url() -> str:
    return os.environ.get("ARCHIVE_BASE_URL", "").rstrip("/")


def _headers() -> dict:
    token = os.environ.get("ARCHIVE_INGEST_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _pick_default_model_size() -> str:
    """Picks a --model-size default from this machine's real total RAM,
    rather than guessing -- the whole reason to run this locally instead
    of just widening worker/main.py's own model_size is that a normal Mac
    isn't under Render's 2GB ceiling, so the default here should actually
    use that headroom, not just replicate the cloud worker's constrained
    choice. Reads `sysctl -n hw.memsize` (macOS-specific -- this script is
    explicitly Mac-only per its own task brief, run from a residential
    connection the same way fetch_youtube_transcripts.py is).

    Thresholds against *total* system RAM (not "currently free" -- this
    script doesn't try to detect what else is running, same
    conservatism as leaving real headroom for macOS itself and a normal
    desktop session on top of the model):
      - >= 32GB total -> "medium" (faster-whisper's own published
        guidance: roughly ~5GB peak RSS, int8, CPU)
      - >= 16GB total -> "small" (roughly ~1-2GB peak RSS) -- this
        session's own dev Mac (16GB) lands here
      - otherwise     -> "base" -- matches worker/transcription_engine.py's
        own real-measured, vetted-safe number (~489MB peak RSS at a real
        900s chunk) rather than defaulting all the way down to "tiny";
        even a RAM-constrained Mac has far more headroom than Render's
        2GB worker plan, so there's no reason to match its most
        conservative tier specifically.
    Falls back to "base" if RAM can't be read at all (sysctl missing, not
    macOS) -- refuses to guess upward on a machine this couldn't actually
    check.
    """
    try:
        total_bytes = int(
            subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=5)
        )
    except Exception:
        return "base"
    total_gb = total_bytes / (1024**3)
    if total_gb >= 32:
        return "medium"
    if total_gb >= 16:
        return "small"
    return "base"


def _pick_default_cpu_threads() -> int:
    """Picks a --cpu-threads default from this machine's real physical core
    count, same "read the real machine, don't guess" approach as
    _pick_default_model_size(). Reads `sysctl -n hw.physicalcpu`.

    Defaults to half the physical cores (minimum 1) -- deliberately leaves
    real headroom rather than letting CTranslate2's own default (0 -- "use
    every visible core") peg the whole machine for however many hours a
    1000+-meeting backlog run takes. This is the actual, direct lever on
    how much heat this generates per unit time: fewer busy cores means a
    lower sustained power draw, at the direct cost of a proportionally
    slower transcription -- see --chunk-cooldown-seconds below for the
    other half of the thermal-pacing story. Not independently measured
    against a real multi-day run on every possible machine -- watch
    Activity Monitor / fan noise / `pmset -g therm` on a first real run
    and raise or lower via --cpu-threads if this default is wrong for the
    machine it's actually running on.

    Falls back to 2 (safe on anything from a dual-core machine up) if
    hw.physicalcpu can't be read at all.
    """
    try:
        physical = int(
            subprocess.check_output(["sysctl", "-n", "hw.physicalcpu"], timeout=5)
        )
    except Exception:
        return 2
    return max(1, physical // 2)


# Regex for CPU_Speed_Limit's line in `pmset -g therm` output, e.g.
# "\tCPU_Speed_Limit \t= 100". macOS sets this below 100 once its own
# thermal management has already decided to throttle the CPU -- a real,
# no-sudo-required signal that this machine is currently running hot,
# distinct from (and a backstop for) the fixed --chunk-cooldown-seconds
# pacing below. See _read_cpu_speed_limit()'s own docstring.
_CPU_SPEED_LIMIT_RE = re.compile(r"CPU_Speed_Limit\s*=\s*(\d+)")


def _read_cpu_speed_limit() -> Optional[int]:
    """Reads macOS's own current CPU_Speed_Limit (0-100) from `pmset -g
    therm` -- the same figure Activity Monitor's "CPU" thermal indicator
    and the Energy tab's "CPU may be throttled" state are driven by. 100
    means unrestricted; anything lower means macOS has already decided to
    slow the CPU down for thermal (or power) reasons.

    This is a real, kernel-reported figure, not a heuristic -- no sudo
    required (`powermetrics --samplers smc`, the only way to read an actual
    die temperature, does need it, and isn't scriptable non-interactively
    without a stored password this repo has no business holding).

    Returns None (not 100) if `pmset` isn't available at all (non-macOS) or
    its output doesn't parse -- callers treat None as "no thermal signal on
    this machine," not "everything's fine," so they fall back to the fixed
    cooldown alone rather than silently skipping pacing.
    """
    try:
        output = subprocess.check_output(["pmset", "-g", "therm"], timeout=5, text=True)
    except Exception:
        return None
    match = _CPU_SPEED_LIMIT_RE.search(output)
    return int(match.group(1)) if match else None


async def _thermal_pace(
    *, cooldown_seconds: float, poll_seconds: float, context: str
) -> None:
    """Rests the CPU between chunks of sustained Whisper work -- the actual
    mechanism behind --chunk-cooldown-seconds / --thermal-poll-seconds.

    Two layers, always both applied when cooldown_seconds > 0:
      1. A fixed sleep (cooldown_seconds) after every chunk, unconditional
         -- the primary defense, a real duty-cycle rest baked into the loop
         rather than only reacting once the machine is already hot.
      2. A CPU_Speed_Limit check (see _read_cpu_speed_limit()) after that
         fixed sleep: if macOS itself is already throttling (limit < 100),
         keeps sleeping in poll_seconds increments -- logging at most once
         per check so an unattended overnight run stays legible without
         spamming -- until it recovers to 100. This is a backstop, not the
         primary mechanism: by the time macOS is visibly throttling, the
         machine is already running hotter than intended.
    Skips layer 2 entirely (only the fixed sleep applies) on a machine
    where _read_cpu_speed_limit() returns None (non-macOS, or pmset
    unavailable).
    """
    if cooldown_seconds <= 0:
        return
    await asyncio.sleep(cooldown_seconds)
    speed_limit = _read_cpu_speed_limit()
    if speed_limit is None or speed_limit >= 100:
        return
    logger.warning(
        "macOS reports CPU_Speed_Limit=%d%% after %s -- this machine is already "
        "being thermally throttled by the OS. Pausing in %.0fs increments until it "
        "recovers to 100%% before starting more Whisper work (this is expected "
        "behavior on a long run, not an error; no action needed).",
        speed_limit,
        context,
        poll_seconds,
    )
    while speed_limit is not None and speed_limit < 100:
        await asyncio.sleep(poll_seconds)
        speed_limit = _read_cpu_speed_limit()
    logger.info("CPU_Speed_Limit back to 100%% -- resuming after %s.", context)


async def _get_candidates(
    session: aiohttp.ClientSession, limit: Optional[int], *, newest_first: bool = False
) -> List[dict]:
    """`/internal/transcription-backlog` itself only ever returns oldest-
    first (crud.list_transcription_backlog_candidates()'s own ORDER BY,
    no other option server-side) -- the same ordering the cloud workers'
    own idle-time auto-generation (find_auto_transcription_candidate())
    independently uses. With ~650 candidates and three independent
    consumers (two cloud workers plus this script) all reaching for the
    same end of the queue, a real overlap-in-progress risk exists: this
    script and a worker both picking the same meeting at nearly the same
    time, each transcribing it independently (wasted duplicate compute,
    not a correctness bug -- see the module docstring's dedup-by-source
    note -- but still real waste on a long run).

    `newest_first`, added 2026-08-23 at the user's own suggestion:
    deliberately reaches for the *opposite* end of the queue instead, so
    a long local run and the cloud workers' own oldest-first sweep stay
    mostly out of each other's way. No server-side "give me newest first"
    option exists, so this fetches the FULL current backlog (limit=None
    on the server call -- cheap at today's ~650-row scale, this script
    already does an unbounded fetch by default whenever --limit itself
    isn't passed) and slices the last `limit` entries off the end
    client-side instead, then reverses that slice so processing still
    proceeds newest-to-less-new within the selected batch, mirroring the
    normal oldest-first mode's own left-to-right order.
    """
    params = {}
    if limit is not None and not newest_first:
        params["limit"] = str(limit)
    data = await _request_json(
        session,
        "GET",
        f"{_base_url()}/internal/transcription-backlog",
        label="candidate list fetch",
        headers=_headers(),
        params=params,
        timeout=INGEST_TIMEOUT,
    )
    pages = data.get("pages", [])
    if newest_first:
        pages = list(reversed(pages[-limit:] if limit is not None else pages))
    return pages


async def _ingest(session: aiohttp.ClientSession, body: dict) -> dict:
    """POSTs `body` to /internal/ingest as-is. `body` must already carry
    `input_url_normalized` and `source` (see process_one()'s call site,
    which adds both before calling this) -- this function no longer adds
    them itself (WO-82, 2026-08-30), specifically so the exact dict passed
    in here is also the exact dict _save_local_backup() writes to disk on
    failure, making the documented recovery curl command actually work
    against a real saved backup instead of 422ing on a payload that's
    missing two required fields.
    """
    return await _request_json(
        session,
        "POST",
        f"{_base_url()}/internal/ingest",
        label=f"ingest push for {body.get('input_url_normalized', '?')}",
        json=body,
        headers=_headers(),
        timeout=INGEST_TIMEOUT,
    )


async def _mark_no_sound(session: aiohttp.ClientSession, slug: str) -> str:
    """Puts the "no sound" note on a silent recording's page (WO-2051), so
    readers see why there is no transcript and the page is tried again after
    180 days, not 30. Returns a short note for the run's log. Never raises:
    a page that does not exist yet (a `--urls-file` line) answers 404, and
    then there is nothing to mark."""
    try:
        await _request_json(
            session,
            "POST",
            f"{_base_url()}/internal/pages/{quote(slug, safe='')}/video-status",
            label=f"no-sound note for {slug}",
            json={"transcript_marker": NO_SOUND_WARNING},
            headers=_headers(),
            timeout=INGEST_TIMEOUT,
        )
    except Exception as e:
        return f"page not marked: {str(e)[:200]}"
    return "page marked"


async def _promote(session: aiohttp.ClientSession, slug: str, version_id: int) -> dict:
    """POST /internal/transcript-version/promote -- makes `version_id` the
    page's default TranscriptVersion. Added 2026-08-16 alongside
    ingest_resolution()'s new `version_id` return field, for --promote
    below: a fresh push here does NOT automatically become the page's
    default when the page already has a default with segments+language
    (see archive/db/crud.py's _is_real_improvement()), which is exactly the
    normal case for a manual re-transcription of an already-live page (the
    whole reason to re-run this script on it). Never demotes the old
    version out of existence -- promote_transcript_version()'s own
    docstring: it stays reachable via `?version=`, this only flips which
    one is_default.
    """
    return await _request_json(
        session,
        "POST",
        f"{_base_url()}/internal/transcript-version/promote",
        label=f"promote for {slug}",
        json={"slug": slug, "version_id": version_id},
        headers=_headers(),
        timeout=INGEST_TIMEOUT,
    )


def _yt_dlp_download_best_audio(
    video_id: str, out_dir: Path
) -> Tuple[Optional[Path], Optional[str]]:
    """Downloads the best available audio-only (or muxed, if a video's
    formats don't include an audio-only one) stream for a YouTube video
    via yt-dlp, into a file inside `out_dir` -- the raw container yt-dlp
    picks (typically webm/opus or m4a), NOT yet resampled to this
    pipeline's standard 16kHz mono mp3 shape.

    WO-136 (2026-09-09): this is the "future yt-dlp-audio fallback" this
    script's own transcribe_meeting() used to cite in its YouTube-rejection
    reason (see BACKLOG.md) -- embedding restrictions block playback in
    our iframe, not an audio download, so a channel that disabled
    embedding (or disabled captions) doesn't have to mean "no transcript
    possible," only "no transcript from the daily caption fetch."

    Deliberately returns the raw file rather than converting here: the
    caller runs it through extract_full_audio() (app/platforms/
    media_probe.py) -- the exact same ffmpeg step every other platform's
    whole-audio-cache path already uses, which now reads a local file
    path exactly as readily as a remote URL (media_probe.py's
    `_ffmpeg_input_header_args()` skips the `-headers` pair for anything
    that isn't an http(s) URL -- confirmed live 2026-09-09 that ffmpeg's
    local-file demuxer doesn't just ignore an unrecognized `-headers`
    option the way an HTTP client library would, it hard-fails with
    "Option headers not found", which this whole YouTube path was the
    first caller ever to hit) -- so a YouTube-sourced whole-audio file is
    indistinguishable from any other platform's by the time
    slice_cached_audio() touches it, with no separate conversion path to
    maintain.

    yt-dlp's default clients (WO-1991). This is a media/audio stream download, not the caption-track
    endpoint, so the two can be available independently.

    Blocking (yt-dlp's downloader is synchronous, like
    YouTubeAssetFinder._extract_info()) -- callers must run this via
    asyncio.to_thread().
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    template = str(out_dir / "yt_audio.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": template,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    except yt_dlp.utils.YoutubeDLError as e:
        return None, f"{type(e).__name__}: {str(e)[:300]}"
    matches = sorted(out_dir.glob("yt_audio.*"))
    if not matches:
        return None, "yt-dlp reported success but wrote no file"
    return matches[0], None


# WO-2035: the reason process_one() gives when a Vimeo page has no media URL
# (see transcribe_meeting()); youtube_drip's Vimeo audio lane reads it.
VIMEO_NO_MEDIA_URL_REASON = (
    "no Vimeo media URL: the headless player page gave none, and the player"
    " page itself is not media, so it was not probed"
)


# WO-2051: what transcribe_meeting() returns for a recording with no sound.
# process_one() puts the "no sound" note on the page when it sees `silent`.
SILENT_RECORDING_RESULT = {
    "ok": False,
    "silent": True,
    "reason": "the recording has no sound at the source",
}


async def transcribe_meeting(
    engine,
    source_url: str,
    platform: str,
    *,
    chunk_size_seconds: int,
    resume: bool = True,
    chunk_cooldown_seconds: float = 0.0,
    thermal_poll_seconds: float = 30.0,
    video_url: Optional[str] = None,
    on_youtube_downloaded: Optional[Callable[[], None]] = None,
    allow_youtube_fallback: bool = False,
) -> dict:
    """Re-resolves `source_url` fresh (HLS/signed URLs can go stale, same
    reasoning as worker/main.py's own re-resolve-before-each-chunk), probes
    its real duration, and transcribes it locally chunk by chunk (each
    chunk independently extracted/transcribed/offset -- see
    worker/segment_utils.py's shift_segments() -- then merged onto the
    running list via that module's merge_chunk_segments(), which drops a
    real seam-duplicate at the chunk boundary if one is detected -- see
    its own docstring), collecting every chunk's segments into one
    full-meeting-relative list.

    **WO-79 port (2026-08-31)**: when the fresh resolve finds more than one
    real `video_segments` entry -- some Swagit meetings with no single
    combined recording at the source, see app/platforms/swagit.py and
    media_probe.probe_multi_clip_chunk_plan()'s own docstring -- this calls
    that same function to build a per-clip chunk plan (real per-clip
    durations, cumulative meeting-relative offsets) and treats each clip as
    exactly one chunk, identical to worker/main.py's process_next_chunk()
    (per this repo's "two independent transcription paths" convention --
    CLAUDE.md -- the cloud worker's own WO-79 fix doesn't reach this script
    on its own). All-or-nothing, same as the worker: if any one clip fails
    to probe, this falls back to the ordinary single-clip probe/transcribe
    path below rather than risking a partial, understated duration. Two
    residuals explicitly NOT handled here, same as the worker (see
    BACKLOG.md): no live per-chunk re-resolve for a chunk-plan meeting (the
    frozen per-clip URLs from this one resolve are used directly), and no
    further sub-chunking of an individual clip that turns out to be very
    long.

    **Two kinds of resilience, both added 2026-08-22 after ten-plus
    confirmed real cases** (BACKLOG.md's own entry, and MEDIA_ATTEMPTS'
    comment above, have the specifics):

    * Each of the three calls that reaches a live government source --
      finder.resolve(), probe_duration(), extract_chunk_audio() -- gets
      MEDIA_ATTEMPTS tries with backoff via app/utils/retry.py, rather than
      recording a meeting as unusable on one transient failure. Genuinely
      permanent failures (an unregistered platform, ffmpeg missing from
      PATH) still fail on the first attempt with no delay -- retrying them
      would just make an unattended run slower at reaching the same answer.
    * A chunk that still fails after those retries **checkpoints the chunks
      already transcribed** to PARTIAL_PROGRESS_DIR (see
      _save_partial_progress()) instead of discarding them, and `resume`
      (default True, `--no-resume` turns it off) picks that checkpoint back
      up on the next run. This replaces the previous behavior, documented
      here until this change: "this whole function either finishes a
      meeting in one process lifetime or doesn't; a crash mid-meeting just
      means re-running this script tries that meeting again from scratch."
      That was fine in principle and expensive in practice -- one real
      55-chunk meeting lost 50 finished chunks (~44 minutes of Whisper
      compute) to a single failure on chunk 51.

    Still no DB job/checkpoint involved: the checkpoint is a local file, and
    this script continues to leave `transcription_jobs` alone entirely (see
    the module docstring).

    Returns {"ok": True, "segments": [...], "language": ..., "video_url":
    ..., "video_format": ..., "platform": ..., "external_id": ...} on
    success, or {"ok": False, "reason": "..."} -- callers treat every
    False the same way (skip and move on), matching the "skip infeasible
    candidates cheaply" brief: a re-resolve failure, an implausible
    duration, and an outright transcription failure are all just reasons
    this particular meeting isn't ready yet, not fatal errors for the run.

    `video_url` (WO-1073, optional -- process_one() passes the page's own
    stored `video_url`, the --url path passes None): when the fresh
    `source_url` re-resolve above fails or finds no usable media, this
    falls back to re-resolving THAT stored URL instead, via
    app/platforms/reresolve.py's `reresolve_for_transcription()` -- see
    that module's own Mary Esther, FL writeup for the real case this
    closes (a page whose stored source_url its own platform adapter can
    never parse, but whose stored video_url is a real, playable file).
    """
    try:
        finder = get_finder(platform)
    except UnsupportedPlatformError as e:
        return {"ok": False, "reason": f"unsupported platform: {e}"}

    try:
        result = await retry_async(
            lambda: reresolve_for_transcription(
                finder=finder,
                platform=platform,
                source_url=source_url,
                video_url=video_url,
                allow_youtube_fallback=allow_youtube_fallback,
            ),
            label=f"re-resolve of {source_url}",
            attempts=MEDIA_ATTEMPTS,
            base_delay=MEDIA_RETRY_BASE_DELAY_SECONDS,
            max_delay=MEDIA_RETRY_MAX_DELAY_SECONDS,
            logger=logger,
            # A platform with no registered finder can't start working
            # mid-run; anything else (a bare TimeoutError from eScribe, a
            # connection reset) is exactly the shape that cleared on an
            # unchanged re-run minutes later.
            permanent_exceptions=(UnsupportedPlatformError,),
        )
    except Exception as e:
        return {
            "ok": False,
            "reason": f"re-resolve failed after {MEDIA_ATTEMPTS} attempt(s): "
            f"{type(e).__name__}: {str(e)[:200]}",
        }

    # WO-1045: the playable video_url, or a server-only stream (ChampDS
    # VOD2) -- same helper as worker/main.py, so the two paths agree.
    source_media_url = transcription_media_url(result)
    if not source_media_url:
        # A resolve that *succeeded* and found no video is a real answer
        # about this meeting, not a transient failure -- no retry.
        return {"ok": False, "reason": "no usable audio/video source on re-resolve"}
    if result.video_format == "vimeo" and not getattr(result, "server_media_url", None):
        # WO-2035: Vimeo's media URL only comes from the headless render of
        # the player page (vimeo.capture_media_url()). Without it,
        # source_media_url is the player page itself (HTML), which ffprobe
        # can never read: on 2026-12-17 04:14 and 04:20 that probe was two
        # more requests per page, each answered "401 Unauthorized".
        return {"ok": False, "reason": VIMEO_NO_MEDIA_URL_REASON}

    # WO-136 (2026-09-09): a YouTube-backed video used to be rejected
    # outright here -- ffprobe/ffmpeg can't read a youtube.com/embed/
    # page at all (confirmed live on ashlandcowi event 395: resolved
    # video_format="youtube" correctly, then failed with the opaque
    # "ffprobe couldn't read the media" instead of a clear reason,
    # 2026-08-23) -- with the caption-fetch path
    # (scripts/fetch_youtube_transcripts.py) cited as the only real
    # option. But a channel that disables embedding elsewhere (or
    # disables captions) doesn't stop an audio *download* the way it
    # stops playback in our iframe or the caption endpoint -- see
    # _yt_dlp_download_best_audio()'s own docstring for the full
    # reasoning and how this reuses extract_full_audio() for the actual
    # conversion. Downloaded once, whole, same as every other seek-
    # hostile progressive source (WO-54/58's whole-audio-cache path) --
    # there's no meaningful "seek within a chunk" against a video id.
    youtube_audio_path: Optional[Path] = None
    youtube_audio_tmpdir: Optional[tempfile.TemporaryDirectory] = None
    if result.video_format == "youtube":
        video_id = YouTubeAssetFinder.extract_video_id(
            result.video_url
        ) or YouTubeAssetFinder.extract_video_id(source_url)
        if not video_id:
            return {
                "ok": False,
                "reason": "YouTube-backed video, but no video id could be extracted from "
                f"{result.video_url!r}",
            }
        youtube_audio_tmpdir = tempfile.TemporaryDirectory(
            prefix="rtr_local_transcribe_yt_"
        )
        try:
            raw_path, dl_reason = await retry_async(
                lambda: asyncio.to_thread(
                    _yt_dlp_download_best_audio,
                    video_id,
                    Path(youtube_audio_tmpdir.name),
                ),
                label=f"yt-dlp audio download for {video_id}",
                attempts=MEDIA_ATTEMPTS,
                base_delay=MEDIA_RETRY_BASE_DELAY_SECONDS,
                max_delay=MEDIA_RETRY_MAX_DELAY_SECONDS,
                logger=logger,
                retryable_failure=lambda r: None if r[0] is not None else r[1],
            )
        except Exception as e:
            youtube_audio_tmpdir.cleanup()
            return {
                "ok": False,
                "reason": f"yt-dlp audio download failed after {MEDIA_ATTEMPTS} attempt(s): "
                f"{type(e).__name__}: {str(e)[:200]}",
            }
        finally:
            # WO-1990: the drip's YouTube turn ends here. Everything after
            # this point (extraction, Whisper) makes no YouTube request.
            if on_youtube_downloaded is not None:
                on_youtube_downloaded()
        if raw_path is None:
            youtube_audio_tmpdir.cleanup()
            return {"ok": False, "reason": f"yt-dlp audio download failed: {dl_reason}"}

        youtube_audio_path = Path(youtube_audio_tmpdir.name) / "full_audio.mp3"
        ok, reason = await extract_full_audio(
            str(raw_path), source_page_url=source_url, out_path=youtube_audio_path
        )
        if not ok:
            youtube_audio_tmpdir.cleanup()
            return {
                "ok": False,
                "reason": f"converting downloaded YouTube audio failed: {reason}",
            }

    # WO-79 port (this repo's "two independent transcription paths"
    # convention -- CLAUDE.md -- the cloud worker's own fix for this
    # doesn't reach this script automatically): a meeting split into
    # several real per-clip files with no single combined recording at
    # the source (some Swagit tenants -- see app/platforms/swagit.py,
    # media_probe.probe_multi_clip_chunk_plan()'s own docstring) gets a
    # per-clip chunk plan instead of a duration probe of just the first
    # clip, so the eventual transcript covers the WHOLE meeting rather
    # than one clip's worth of it. Same all-or-nothing contract as the
    # worker: probe_multi_clip_chunk_plan() returns None (not a partial
    # plan) the moment any one clip fails to probe, and this falls back
    # to the ordinary single-clip probe/transcribe path below exactly
    # like worker/main.py's auto-generation path does.
    chunk_plan: Optional[list] = None
    duration: Optional[float] = None
    if len(result.video_segments) > 1:
        chunk_plan = await retry_async(
            lambda: probe_multi_clip_chunk_plan(
                result.video_segments,
                source_page_url=source_url,
                # WO-95, and deliberately this script's OWN cap rather
                # than the worker's: the 2GB ceiling that motivated the
                # cap doesn't apply on this Mac, so the same
                # memory_constrained=False that keeps ordinary chunks at
                # 900s keeps a sub-split clip's windows at 900s too.
                max_chunk_seconds=chunk_size_seconds_for_platform(
                    result.platform, memory_constrained=False
                ),
            ),
            label=f"multi-clip chunk-plan probe of {source_url}",
            attempts=MEDIA_ATTEMPTS,
            base_delay=MEDIA_RETRY_BASE_DELAY_SECONDS,
            max_delay=MEDIA_RETRY_MAX_DELAY_SECONDS,
            logger=logger,
            retryable_failure=lambda p: None if p else "clip probe(s) failed",
        )
        if chunk_plan:
            duration = chunk_plan[-1]["start"] + chunk_plan[-1]["duration"]

    if duration is None and youtube_audio_path is not None:
        # result.video_url is the useless youtube.com/embed/ shell here,
        # not readable media -- probe the file we already downloaded and
        # converted instead. A failure at this point is conclusive (the
        # file exists on local disk, already ffmpeg-validated non-empty
        # by extract_full_audio() above), so this returns directly rather
        # than falling through to the generic probe_duration(result.
        # video_url, ...) below, which would just fail the same way for
        # the wrong reason.
        duration = await probe_duration(
            str(youtube_audio_path), source_page_url=source_url
        )
        if duration is None:
            youtube_audio_tmpdir.cleanup()
            return {
                "ok": False,
                "reason": "ffprobe couldn't read the downloaded YouTube audio "
                "(this is a real bug, not a transient failure, since the file "
                "was already validated non-empty)",
            }

    if duration is None:
        duration = await retry_async(
            lambda: probe_duration(source_media_url, source_page_url=source_url),
            label=f"ffprobe of {source_media_url}",
            attempts=MEDIA_ATTEMPTS,
            base_delay=MEDIA_RETRY_BASE_DELAY_SECONDS,
            max_delay=MEDIA_RETRY_MAX_DELAY_SECONDS,
            logger=logger,
            # probe_duration() never raises -- it returns None for every
            # failure, including the 120s subprocess timeout that is the
            # whole reason this retry exists.
            retryable_failure=lambda d: (
                None if d is not None else "ffprobe read nothing"
            ),
        )
    if duration is None:
        return {
            "ok": False,
            "reason": "ffprobe couldn't read the media (unreachable, or not real media)",
        }
    if not is_plausible_meeting_duration(duration):
        if youtube_audio_tmpdir is not None:
            youtube_audio_tmpdir.cleanup()
        return {
            "ok": False,
            "reason": f"implausible duration ({duration:.0f}s) -- not a real meeting recording",
        }

    total_chunks = (
        len(chunk_plan) if chunk_plan else chunk_count(duration, chunk_size_seconds)
    )
    all_segments: list = []
    first_chunk = 0
    if resume:
        first_chunk, all_segments = _load_partial_progress(
            source_url,
            chunk_size_seconds=chunk_size_seconds,
            total_chunks=total_chunks,
            duration=duration,
        )
        if first_chunk:
            logger.info(
                "    resuming from a previous run's checkpoint: %d/%d chunk(s) "
                "already transcribed (%d segments), starting at chunk %d",
                first_chunk,
                total_chunks,
                len(all_segments),
                first_chunk + 1,
            )

    def _checkpoint(reason: str) -> str:
        """Saves what's been transcribed so far (reading `chunks_done`/
        `all_segments` as they stand at call time) and returns a note for
        the caller-facing reason string. No checkpoint (and no note) when
        nothing has actually been transcribed yet -- an empty file would
        just be litter the next run has to ignore."""
        if not all_segments or chunks_done <= 0:
            return ""
        path = _save_partial_progress(
            source_url,
            segments=all_segments,
            chunks_done=chunks_done,
            total_chunks=total_chunks,
            chunk_size_seconds=chunk_size_seconds,
            duration=duration,
            reason=reason,
        )
        logger.warning(
            "    saved %d/%d already-transcribed chunk(s) (%d segments) to %s -- "
            "re-running this script picks up from chunk %d instead of starting over",
            chunks_done,
            total_chunks,
            len(all_segments),
            path,
            chunks_done + 1,
        )
        return (
            f" -- kept {chunks_done}/{total_chunks} already-transcribed chunk(s) "
            f"in {path}, a re-run resumes from there"
        )

    # A progressive multi-chunk source (ChampDS above all -- see
    # media_probe.extract_full_audio()'s own docstring for the
    # measurements) pays a server-side seek scan per chunk that grows
    # with the offset, so the whole meeting's audio is pulled once here
    # and every chunk becomes a local slice instead. Same gate and same
    # functions worker/main.py's cloud pipeline already uses (WO-54);
    # ported here 2026-08-27 (WO-64) after this exact ChampDS timeout
    # took out 5 of 5 meetings in one local run that the cloud fix would
    # have carried through -- see BACKLOG_DONE.md's WO-64 entry. Unlike
    # the worker (which re-checks the gate on every poll, since each
    # chunk can be claimed by a different worker process), this script
    # processes one meeting sequentially in one process, so a failed
    # whole-file pull is remembered for the rest of THIS meeting's chunks
    # rather than being retried every chunk (that would burn a full
    # _FULL_AUDIO_TIMEOUT_SECONDS on every remaining chunk for no gain --
    # the worker only avoids that cost by luck, since a fresh poll after
    # a failure typically lands on the same still-failing state anyway).
    # WO-79 port: never cache-whole-audio for a chunk_plan meeting, even if
    # a future clip's media_url weren't HLS -- that cache is keyed only by
    # this meeting's single video_url and assumes every chunk is a
    # different OFFSET into the SAME underlying file. A chunk_plan
    # meeting's chunks are different CLIPS (different media_url each), so
    # reusing one meeting-wide cache across them would silently transcribe
    # the wrong clip's audio for every chunk after the first -- identical
    # reasoning to worker/main.py's process_next_chunk() (see its own
    # comment, and tests/test_worker_multi_clip_chunk_plan.py's
    # test_process_next_chunk_does_not_cache_whole_audio_for_a_chunk_plan_job).
    # A YouTube meeting always uses the whole-audio-cache path -- there's
    # no meaningful per-chunk seek against a video id the way there is
    # against a real progressive/HLS URL, and youtube_audio_path (already
    # downloaded + converted above) stands in for what extract_full_audio()
    # would otherwise pull on the first chunk, so should_cache_whole_audio()'s
    # own is_hls()/multi-chunk gate (meaningless against a youtube.com/
    # embed/ URL) is bypassed rather than consulted.
    use_whole_audio_cache = youtube_audio_path is not None or (
        (not chunk_plan) and should_cache_whole_audio(source_media_url, total_chunks)
    )
    whole_audio_cache_failed = False

    async def _extract_chunk(
        media_url: str,
        cache_path: Path,
        start: float,
        dur: float,
        out_path: Path,
        is_final_chunk: bool = False,
    ):
        # `is_final_chunk` (WO-935): whether this chunk runs to the end of
        # its media file, so it may legitimately decode shorter than asked
        # for. Passed on to both extraction functions, which fail a
        # valid-but-short chunk otherwise.
        nonlocal whole_audio_cache_failed
        if use_whole_audio_cache and not whole_audio_cache_failed:
            if not cache_path.exists():
                logger.info(
                    "    pulling whole-meeting audio once (seek-hostile source) "
                    "instead of seeking per chunk"
                )
                ok, reason = await extract_full_audio(
                    media_url, source_page_url=source_url, out_path=cache_path
                )
                if not ok:
                    cache_path.unlink(missing_ok=True)
                    whole_audio_cache_failed = True
                    logger.info(
                        "    whole-audio pull failed (%s) -- falling back to "
                        "per-chunk extraction for the rest of this meeting",
                        reason,
                    )
                    return await extract_chunk_audio_splitting_on_timeout(
                        media_url,
                        start=start,
                        duration=dur,
                        source_page_url=source_url,
                        out_path=out_path,
                        is_final_chunk=is_final_chunk,
                        extract=extract_chunk_audio,
                    )
                logger.info(
                    "    cached %s bytes of audio -- every remaining chunk of "
                    "this meeting is now a local slice with no network at all",
                    cache_path.stat().st_size,
                )
            sliced, slice_reason = await slice_cached_audio(
                cache_path,
                start=start,
                duration=dur,
                out_path=out_path,
                is_final_chunk=is_final_chunk,
            )
            if sliced or youtube_audio_path is not None:
                # A YouTube meeting has no URL ffmpeg can read directly
                # (only the local file above), so there is nothing to fall
                # back to -- report the slice's own failure.
                return sliced, slice_reason
            # WO-935: the slice now fails when this stretch of the cached
            # audio is undecodable or short (see slice_cached_audio()).
            # Re-slicing the same cache cannot fix that, so -- like
            # worker/main.py's WO-58 fallback -- cut just THIS chunk from the
            # source instead, and keep using the cache for the rest.
            logger.info(
                "    cached slice failed (%s) -- extracting this chunk "
                "straight from the source instead",
                slice_reason,
            )
            return await extract_chunk_audio_splitting_on_timeout(
                media_url,
                start=start,
                duration=dur,
                source_page_url=source_url,
                out_path=out_path,
                is_final_chunk=is_final_chunk,
                extract=extract_chunk_audio,
            )
        return await extract_chunk_audio_splitting_on_timeout(
            media_url,
            start=start,
            duration=dur,
            source_page_url=source_url,
            out_path=out_path,
            is_final_chunk=is_final_chunk,
            extract=extract_chunk_audio,
        )

    chunks_done = first_chunk
    try:
        with tempfile.TemporaryDirectory(prefix="rtr_local_transcribe_") as tmpdir:
            # Already downloaded + converted above (a separate, longer-lived
            # tmpdir -- youtube_audio_tmpdir, cleaned up in the `finally`
            # below) -- cache_path.exists() being true from the start is what
            # makes _extract_chunk() skip straight to slice_cached_audio()
            # for every chunk, never calling extract_full_audio() again.
            whole_audio_path = (
                youtube_audio_path
                if youtube_audio_path is not None
                else Path(tmpdir) / "full_audio.mp3"
            )

            def _local_or_source_url() -> Optional[str]:
                """What to read volume samples from: this meeting's audio on
                disk when there is any, else its media URL, but never a
                youtube.com URL (None)."""
                if whole_audio_path.exists():
                    return str(whole_audio_path)
                return None if youtube_audio_path is not None else source_media_url

            try:
                for idx in range(first_chunk, total_chunks):
                    chunk_wall_start = time.time()
                    chunk_mono_start = time.monotonic()
                    if chunk_plan:
                        # WO-79 port: this meeting's chunks are real per-clip
                        # boundaries, not the usual fixed chunk_size_seconds
                        # windows -- idx maps directly onto chunk_plan[idx],
                        # whose own `start` is already this clip's cumulative
                        # MEETING-relative offset (used below for
                        # shift_segments(), not the extraction's own start,
                        # which is always 0.0 -- a whole-clip chunk always
                        # extracts from the start of that clip's own file).
                        # Identical split to worker/main.py's
                        # process_next_chunk() -- see
                        # tests/test_worker_multi_clip_chunk_plan.py.
                        entry = chunk_plan[idx]
                        chunk_media_url = entry["media_url"]
                        # WO-95: a window WITHIN a clip now, not necessarily a
                        # whole clip -- .get(..., 0.0) keeps a pre-WO-95 plan
                        # working (every entry there is a whole clip).
                        start = entry.get("media_start", 0.0)
                        dur = entry["duration"]
                        meeting_offset = entry["start"]
                    else:
                        chunk_media_url = source_media_url
                        start = chunk_start(idx, chunk_size_seconds)
                        dur = chunk_duration(idx, chunk_size_seconds, duration)
                        meeting_offset = start
                    audio_path = Path(tmpdir) / f"chunk_{idx}.mp3"
                    # WO-935: same helper as worker/main.py, so both paths
                    # decide "may this chunk be short" identically.
                    is_final_chunk = is_last_window_of_source(
                        idx, total_chunks, chunk_plan
                    )
                    extracted, extraction_error = await retry_async(
                        lambda: _extract_chunk(
                            chunk_media_url,
                            whole_audio_path,
                            start,
                            dur,
                            audio_path,
                            is_final_chunk,
                        ),
                        label=f"chunk {idx + 1}/{total_chunks} extraction for {source_url}",
                        attempts=MEDIA_ATTEMPTS,
                        base_delay=MEDIA_RETRY_BASE_DELAY_SECONDS,
                        max_delay=MEDIA_RETRY_MAX_DELAY_SECONDS,
                        logger=logger,
                        retryable_failure=_retryable_extraction_failure,
                    )
                    # WO-2042, the same rule as worker/main.py's
                    # _source_ends_in_chunk(): a chunk that fails short or
                    # undecodable (already retried above) with nothing after it
                    # that decodes is the real end of the file. Keep what it
                    # holds and stop here instead of failing the meeting.
                    # Only after an earlier chunk held audio: a file that
                    # decodes nothing at all is broken, not short.
                    source_ended = (
                        not extracted
                        and idx > 0
                        and not chunk_plan
                        and is_source_end_failure(extraction_error)
                        and await no_audio_after(
                            str(whole_audio_path)
                            if whole_audio_path.exists()
                            else chunk_media_url,
                            after_seconds=start + dur,
                            duration_seconds=duration,
                            source_page_url=source_url,
                        )
                    )
                    if source_ended:
                        extracted, extraction_error = await _extract_chunk(
                            chunk_media_url,
                            whole_audio_path,
                            start,
                            dur,
                            audio_path,
                            True,
                        )
                        logger.info(
                            "    the source ends inside chunk %d/%d -- finishing "
                            "with what it holds",
                            idx + 1,
                            total_chunks,
                        )
                    if not extracted and not source_ended:
                        reason = (
                            f"ffmpeg extraction failed on chunk {idx + 1}/{total_chunks}"
                            + (f": {extraction_error}" if extraction_error else "")
                        )
                        return {"ok": False, "reason": reason + _checkpoint(reason)}

                    # WO-2051, the same rule as worker/main.py: a recording
                    # with no sound anywhere is not transcribed at all.
                    if (
                        extracted
                        and idx == 0
                        and await recording_is_silent(
                            _local_or_source_url(),
                            duration_seconds=duration,
                            source_page_url=source_url,
                            chunk_plan=chunk_plan,
                            first_chunk_path=audio_path,
                        )
                    ):
                        return dict(SILENT_RECORDING_RESULT)

                    raw_segments = (
                        await engine.transcribe_chunk(audio_path) if extracted else []
                    )
                    # merge_chunk_segments() (not a plain .extend()) -- HLS sources
                    # can restate the previous chunk's last sentence at the head of
                    # this one (extract_chunk_audio()'s fast seek lands on the
                    # nearest preceding HLS segment boundary, not the exact
                    # requested second; confirmed live 2026-08-16 against this same
                    # backlog, Boulder County CO -- see worker/segment_utils.py's
                    # "Seam-duplication dedup" note and BACKLOG_DONE.md). Shifted
                    # by meeting_offset, not `start` -- these are deliberately
                    # different values for a chunk_plan meeting (see above).
                    before = len(all_segments)
                    all_segments = merge_chunk_segments(
                        all_segments, shift_segments(raw_segments, meeting_offset)
                    )
                    chunks_done = idx + 1
                    dropped = before + len(raw_segments) - len(all_segments)
                    audio_path.unlink(missing_ok=True)
                    dedup_note = (
                        f", dropped {dropped} seam-duplicate segment(s)"
                        if dropped
                        else ""
                    )
                    logger.info(
                        "    chunk %d/%d transcribed (%d segments%s)",
                        idx + 1,
                        total_chunks,
                        len(raw_segments),
                        dedup_note,
                    )
                    _note_if_suspended(
                        chunk_wall_start,
                        chunk_mono_start,
                        f"chunk {idx + 1}/{total_chunks} of {source_url}",
                    )
                    await _thermal_pace(
                        cooldown_seconds=chunk_cooldown_seconds,
                        poll_seconds=thermal_poll_seconds,
                        context=f"chunk {idx + 1}/{total_chunks} of {source_url}",
                    )
                    if source_ended:
                        break
            except BaseException as e:
                # Deliberately BaseException, not Exception: a Ctrl-C or an
                # asyncio cancellation three hours into an overnight run is
                # exactly as expensive to discard as a failed chunk is, and the
                # checkpoint costs nothing on the way out. Re-raised unchanged
                # -- this only saves the work, it never swallows the failure
                # (main()'s own per-meeting except still records it, and a real
                # interrupt still stops the run).
                _checkpoint(f"{type(e).__name__}: {str(e)[:200]}")
                raise

            # The own-transcript early-end check, the same shared function
            # worker/main.py runs before its last chunk is reported (CLAUDE.md:
            # a fix to one transcription path does not reach the other on its
            # own). It may sample 30 seconds of the tail for volume, so it
            # runs here, while this meeting's whole-audio cache (or the
            # downloaded YouTube audio) is still on disk: a local read, no
            # network. A YouTube meeting with no local audio is never sampled
            # from its youtube.com URL (CLAUDE.md's drip-Mac rule).
            tail_sample_url = _local_or_source_url()
            early_end_warning = (
                await own_transcript_early_end_warning(
                    all_segments,
                    duration,
                    media_url=tail_sample_url,
                    source_page_url=source_url,
                    chunk_plan=chunk_plan,
                )
                if all_segments
                else None
            )
            # WO-2051: no speech found. Say "no sound" only when that is why.
            silent = not all_segments and await recording_is_silent(
                tail_sample_url,
                duration_seconds=duration,
                source_page_url=source_url,
                chunk_plan=chunk_plan,
            )
    finally:
        if youtube_audio_tmpdir is not None:
            youtube_audio_tmpdir.cleanup()

    # Every chunk is done -- drop any checkpoint from an earlier partial run
    # of this same meeting, so it can't be resumed from later (a --url
    # re-transcription of an already-finished page must start fresh).
    _clear_partial_progress(source_url)

    if silent:
        return dict(SILENT_RECORDING_RESULT)
    if not all_segments:
        return {"ok": False, "reason": "transcription produced no usable segments"}

    sorted_segments = sorted(all_segments, key=lambda s: s["start"])
    language = detect_language_from_texts(s["text"] for s in sorted_segments)
    # Real, confirmed gap closed 2026-08-16 (Port Coquitlam, BC -- see
    # worker/segment_utils.py's own "Hallucinated-transcription detection"
    # note and BACKLOG_DONE.md): nothing previously checked a Whisper-
    # produced transcript for garbled/hallucinated content before this
    # script pushed it live, unlike the scraped-caption path's existing
    # is_likely_garbled() check.
    # WO-2042: a short loop is collapsed and the rest re-scored, the same
    # call the Archive makes when a cloud job finishes.
    sorted_segments, warnings = trim_short_repetition_loops(sorted_segments)
    if early_end_warning:
        warnings = [*warnings, early_end_warning]
    return {
        "ok": True,
        "segments": sorted_segments,
        "language": language,
        "transcript_warnings": warnings,
        "video_url": result.video_url,
        "video_format": result.video_format,
        "platform": result.platform,
        "external_id": result.external_id,
        "title": result.title,
        "date": result.date,
        "jurisdiction": result.jurisdiction,
        "meeting_body": getattr(result, "meeting_body", None),
    }


def _page_from_queue_line(line: str) -> dict:
    """One `--urls-file` line -> the page dict `process_one()` takes (WO-1176).
    A full tier-3 queue line (`url<TAB>source_url<TAB>gov_id<TAB>title<TAB>
    date<TAB>meeting_body`, see `queue_probe.parse_queue_entry()`) keeps the
    government and metadata a bare file link's own resolver cannot supply; a
    bare-URL line still works, it just carries none of it. The
    `source_url` column is applied the way the feed applies it: only when
    the URL is itself a bare video link (`BARE_VIDEO_LINK_PLATFORMS`)."""
    entry = parse_queue_entry(line)
    normalized = normalize_url(entry.url)
    platform = detect_platform(entry.url)
    web_source = web_source_url(entry.source_url)
    source_url = (
        normalize_url(web_source)
        if web_source and platform in BARE_VIDEO_LINK_PLATFORMS
        else None
    )
    return {
        "slug": normalized,
        "platform": platform,
        "external_id": None,
        "source_url_normalized": normalized,
        "video_url": None,
        "video_format": None,
        "source_url_override": source_url,
        "gov_id": entry.gov_id,
        "queue_title": entry.title,
        "queue_date": entry.date,
        "queue_meeting_body": entry.meeting_body,
    }


def _ingest_payload_fields(page: dict, result: dict) -> dict:
    """The ingest payload for a finished transcription (WO-1176): the
    resolver's own title/date/meeting_body win when non-blank, the queue
    line's fill a blank one, a still-untitled page gets a title built from
    the meeting body, and the queue line's `gov_id` and source-URL override
    ride along (so a page on a shared host such as drive.google.com is not
    filed as rtr:unknown:<host>)."""
    payload = {
        "platform": result["platform"],
        "source_url": page.get("source_url_override") or page["source_url_normalized"],
        "external_id": result.get("external_id") or page.get("external_id"),
        "title": result.get("title"),
        "date": result.get("date"),
        "jurisdiction": result.get("jurisdiction"),
        "meeting_body": result.get("meeting_body"),
        "video_url": result["video_url"],
        "video_format": result["video_format"],
        "segments": result["segments"],
        "transcript_language": result["language"],
        "transcript_warnings": result["transcript_warnings"],
    }
    if page.get("gov_id"):
        payload["gov_id"] = page["gov_id"]
    apply_queue_metadata(
        payload,
        title=page.get("queue_title"),
        date=page.get("queue_date"),
        meeting_body=page.get("queue_meeting_body"),
    )
    return payload


def _resolve_chunk_seconds(
    *, override: Optional[int], engine_kind: str, platform: str
) -> int:
    """Decides the chunk size (seconds) for one specific meeting, now that
    its real platform is known -- the per-page hook WO-75 (2026-08-30)
    added so this script's chunking finally matches the two real
    job-creation paths (app/main.py, worker/main.py), both of which call
    chunk_size_seconds_for_platform() once the resolved platform is known
    rather than picking one value for a whole run. See CHUNK_SIZE_SECONDS'
    own comment above for what this replaces.

    Precedence, highest first:
      1. `override` (--chunk-seconds) -- an explicit operator choice always
         wins, whatever the platform turns out to be. Preserves this flag's
         original behavior exactly; it was already the top precedence
         before this change, just applied once globally instead of per-page.
      2. `engine_kind == "gemini"` -- GEMINI_DEFAULT_CHUNK_SECONDS. Gemini's
         small default is about the free-tier tokens-per-minute budget (see
         that constant's own comment), a concern that has nothing to do
         with Granicus's cold-CDN-fill timeout, so it stays a flat default
         rather than going through chunk_size_seconds_for_platform().
      3. Otherwise -- chunk_size_seconds_for_platform(platform), the same
         shared function app/main.py and worker/main.py already call,
         but with `memory_constrained=False` (WO-94, 2026-09-01).

    **Why `memory_constrained=False` here specifically.** That function's
    non-Granicus default dropped 900s -> 450s because faster-whisper's
    real peak RSS at 900s (1588MB measured) no longer fits Render's 2GB
    worker plan with usable margin. That is a constraint of where the
    *cloud worker* runs Whisper, and it does not apply to this script,
    which runs Whisper on this Mac -- see the module docstring's own "No
    chunk-size-driven memory concern locally" note. Passing False keeps
    the original 900s and therefore keeps this script's ffmpeg call count
    per meeting where it was, while still inheriting the 300s Granicus
    value, which is a subprocess-timeout constraint that applies here too
    (that was WO-75's whole point, and this preserves it).
    """
    if override is not None:
        return override
    if engine_kind == "gemini":
        return GEMINI_DEFAULT_CHUNK_SECONDS
    return chunk_size_seconds_for_platform(platform, memory_constrained=False)


async def process_one(
    session: aiohttp.ClientSession,
    engine,
    page: dict,
    *,
    dry_run: bool,
    chunk_seconds_override: Optional[int],
    engine_kind: str = "whisper",
    promote: bool = False,
    resume: bool = True,
    chunk_cooldown_seconds: float = 0.0,
    thermal_poll_seconds: float = 30.0,
    on_youtube_downloaded: Optional[Callable[[], None]] = None,
    allow_youtube_fallback: bool = False,
) -> dict:
    """Returns {"slug", "status": "ingested"|"skipped"|"failed", "detail"}.

    `allow_youtube_fallback` (WO-1992): only the YouTube drip Mac passes
    True. A page whose own source finds no media may then be transcribed
    from its stored YouTube `video_url`; see reresolve.py.

    `on_youtube_downloaded` (WO-1990): called once, as soon as a YouTube
    audio download has finished or failed. The drip uses it to end its
    YouTube turn while Whisper carries on in the background.

    `chunk_seconds_override`/`engine_kind`: see _resolve_chunk_seconds() --
    the actual chunk size used is decided here, per meeting, once this
    page's real platform is known (via the same fresh detect_platform()
    call already made below), not once for the whole run.

    `promote`: after a successful ingest, if response["version_id"] is not
    None (it's None only when this push produced literally no segments --
    see ingest_resolution()'s own docstring for why it's still set even
    when the push's content matched an already-existing version by content
    hash, not just a freshly-created one), calls POST /internal/
    transcript-version/promote to make that version the page's default
    immediately. Without this, a manual re-transcription of an already-live
    page (e.g. after a real transcription-quality fix ships) sits as a
    non-default version until someone promotes it by hand -- see
    _promote()'s own docstring for why ingest alone usually isn't enough to
    auto-promote in that case.
    """
    slug = page.get("slug", "?")

    # WO-136 (2026-09-09): a YouTube-backed page used to be skipped right
    # here, cheaply, before any real work -- ffprobe/ffmpeg can't read a
    # youtube.com/embed/{id} URL directly, and at the time nothing in
    # this script downloaded audio any other way. transcribe_meeting()
    # now does (see _yt_dlp_download_best_audio()'s own docstring), so
    # this pre-filter would just be an incorrect, stale gate on real
    # capability -- removed rather than updated. See
    # crud.list_transcription_backlog_candidates()'s own docstring for
    # why a YouTube page is still returned by the backlog endpoint rather
    # than filtered server-side.

    # detect_platform() fresh, not page["platform"] -- that field is whatever
    # was true at original ingest time, and a domain added to an adapter's
    # known-domains list *after* a page was ingested (real case, 2026-08-27:
    # several ProudCity .gov domains ingested as "unknown" before #425-428
    # added ProudCity support) leaves it stale forever. get_finder() on a
    # stale "unknown" raises UnsupportedPlatformError, which reads identically
    # to a genuinely-unsupported site -- silently hiding now-resolvable
    # meetings from every unattended (non --url) run. main()'s --url path
    # already does this fresh lookup; this brings the default candidate-list
    # path in line with it.
    platform = detect_platform(page["source_url_normalized"])
    chunk_size_seconds = _resolve_chunk_seconds(
        override=chunk_seconds_override, engine_kind=engine_kind, platform=platform
    )
    result = await transcribe_meeting(
        engine,
        page["source_url_normalized"],
        platform,
        chunk_size_seconds=chunk_size_seconds,
        resume=resume,
        chunk_cooldown_seconds=chunk_cooldown_seconds,
        thermal_poll_seconds=thermal_poll_seconds,
        video_url=page.get("video_url"),
        on_youtube_downloaded=on_youtube_downloaded,
        allow_youtube_fallback=allow_youtube_fallback,
    )
    if not result["ok"]:
        detail = result["reason"]
        if result.get("silent"):
            detail += (
                " -- [dry-run] page not marked"
                if dry_run
                else f" -- {await _mark_no_sound(session, slug)}"
            )
        return {"slug": slug, "status": "skipped", "detail": detail}

    # transcript_warnings can also carry the early-end warning, which is not
    # a hallucination -- label each kind for what it is.
    hallucinated_note = ""
    if any(
        "hallucinated by the transcription model" in w
        for w in result["transcript_warnings"]
    ):
        hallucinated_note += " -- LOOKS HALLUCINATED"
    if any(
        "may end before the meeting did" in w for w in result["transcript_warnings"]
    ):
        hallucinated_note += " -- MAY END BEFORE THE MEETING DID"

    if dry_run:
        return {
            "slug": slug,
            "status": "skipped",
            "detail": f"[dry-run] would push {len(result['segments'])} segments "
            f"(language={result['language']}){hallucinated_note}",
        }

    payload = _ingest_payload_fields(page, result)
    # Built here, before the ingest call, rather than inside _ingest() --
    # so that on a failure below, the exact dict handed to
    # _save_local_backup() is already the complete POST body (WO-82,
    # 2026-08-30: previously _ingest() added these two fields to its own
    # local copy, so the backup written on failure was missing both, and
    # the documented recovery curl command 422'd against a real saved
    # backup -- see BACKLOG.md).
    ingest_body = dict(payload)
    ingest_body["input_url_normalized"] = page["source_url_normalized"]
    ingest_body["source"] = "transcribed"  # see module docstring -- never omit this
    try:
        response = await _ingest(session, ingest_body)
    except Exception as e:
        # _ingest() already retried transient failures inside _request_json()
        # -- this only fires once those retries are exhausted, meaning the
        # push is genuinely not going through right now. The transcription
        # itself (the expensive part) already succeeded, so save it to disk
        # rather than just discarding it along with the "failed" result --
        # see _save_local_backup()'s docstring for how to recover it later.
        backup_path = _save_local_backup(ingest_body, slug)
        raise RuntimeError(
            f"{e} -- transcription itself succeeded ({len(result['segments'])} segments, "
            f"language={result['language']}); saved locally to {backup_path} so it isn't "
            f"lost, re-push it manually once /internal/ingest is reachable again"
        ) from e
    page_url = response.get("url", "")
    version_id = response.get("version_id")
    detail = f"{len(result['segments'])} segments (language={result['language']}){hallucinated_note} -> {page_url}"

    promote_note = ""
    if promote:
        if version_id is None:
            promote_note = " (--promote: skipped, push produced no segments)"
        else:
            await _promote(session, response.get("slug", slug), version_id)
            promote_note = f" (promoted version {version_id} to default)"

    return {
        "slug": slug,
        "status": "ingested",
        "detail": f"{detail}{promote_note}",
        "segment_count": len(result["segments"]),
        "version_id": version_id,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Transcribe and report, but don't push"
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Process at most this many meetings"
    )
    parser.add_argument(
        "--newest-first",
        action="store_true",
        help="Target the newest end of the backlog queue instead of the oldest. Both the two "
        "cloud workers' own idle-time auto-generation and this script's default ordering reach "
        "for the oldest candidates first -- with ~650 candidates and three independent "
        "consumers, that's a real (if rare-per-meeting) risk of this script and a worker "
        "transcribing the same meeting independently around the same time. This flag has this "
        "script work the opposite end instead, so a long local run and the workers' own sweep "
        "mostly stay out of each other's way. See _get_candidates()'s own docstring for the "
        "mechanics (fetches the full current backlog and slices client-side -- no server-side "
        "'newest first' option exists). Ignored when --url is set.",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Transcribe one specific meeting URL directly, bypassing the oldest-first backlog "
        "queue entirely (e.g. to target one known page, or re-try one that previously failed, "
        "without waiting for it to come up in queue order). Same "
        "GET /internal/transcription-backlog "
        "-vs- '/admin/recheck-archive-page?url=' pattern app/main.py already offers for a live "
        "resolve. Ignores --limit when set. Mutually exclusive with --urls-file.",
    )
    parser.add_argument(
        "--urls-file",
        default=None,
        help="Transcribe every meeting in this file (one per line -- pass FULL tier-3 queue lines, "
        "url<TAB>source_url<TAB>gov_id<TAB>title<TAB>date<TAB>meeting_body, not bare URLs, so the "
        "government is kept and a shared host such as drive.google.com is not filed as "
        "rtr:unknown:<host>; a bare URL still works; blank lines and lines starting "
        "with '#' are skipped), bypassing the oldest-first backlog queue the same way --url "
        "does -- for a specific, pre-filtered candidate list (e.g. WO-136's 'YouTube pages with "
        "no transcript and no captions available' list) rather than either one URL or the whole "
        "backlog. Same per-meeting resume/checkpoint behavior, and the same --chunk-cooldown-"
        "seconds/--cpu-threads thermal pacing, as every other path through this script -- a long "
        "file gets exactly the same overnight-safe treatment the plain backlog queue does. "
        "Mutually exclusive with --url; ignores --limit/--newest-first the same way --url does.",
    )
    parser.add_argument(
        "--engine",
        choices=["whisper", "gemini"],
        default="whisper",
        help="Which TranscriptionEngine to use (worker/transcription_engine.py). "
        "'whisper' (default): self-hosted faster-whisper, same as the cloud worker's engine "
        "but with real RAM to use a bigger model (see --model-size). "
        "'gemini': Gemini 3.5 Transcribe via the Google API -- evaluated 2026-08-26 against a "
        "real, live Whisper `tiny` bug (see CLAUDE_BACKLOG.md's 'On-demand transcription "
        "follow-ups' entry) and requires GEMINI_API_KEY (or GOOGLE_API_KEY) in .env. Free-tier "
        "rate-limited (see GeminiTranscriptionEngine's own docstring) -- fine for this script's "
        "occasional manual runs, NOT sized for the cloud pipeline's continuous volume. "
        "--model-size/--cpu-threads are ignored (and warned about) when this is 'gemini'.",
    )
    parser.add_argument(
        "--gemini-tokens-per-minute",
        type=int,
        default=None,
        help="Override GeminiTranscriptionEngine's token-per-minute rate-limit pacing budget "
        "(default: the real observed free-tier ceiling, 10000). Raise this if using a paid-tier "
        "key, where that ceiling doesn't apply. Ignored for --engine whisper.",
    )
    parser.add_argument(
        "--model-size",
        default=None,
        help="faster-whisper model size (tiny|base|small|medium|large-v3|...). "
        "Defaults based on this Mac's real total RAM -- see _pick_default_model_size(). "
        "Ignored for --engine gemini.",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Force Whisper to transcribe in this language (ISO 639-1 code, e.g. 'en') instead "
        "of auto-detecting per chunk. Auto-detection decides from each chunk's first seconds "
        "and can lock a whole chunk into the wrong language when a real meeting opens with "
        "silence/music -- the confirmed Kitchener case (BACKLOG_DONE.md's WO-36 audit entry): "
        "an English meeting transcribed end-to-end as Welsh-script gibberish. Default None "
        "(auto-detect) preserves the original behavior; only force a code when the meeting's "
        "real spoken language is known, since forcing the wrong one produces exactly the "
        "failure this flag exists to fix. Ignored (with a warning) for --engine gemini, whose "
        "engine already pins en-US in its own request config.",
    )
    parser.add_argument(
        "--chunk-seconds",
        type=int,
        default=None,
        help="Seconds of audio per extraction call, applied to every meeting this run "
        "processes regardless of its platform -- an explicit override that always wins over "
        "the defaults below (see _resolve_chunk_seconds()). Without this flag, --engine whisper "
        f"now picks a per-meeting default via the same chunk_size_seconds_for_platform() "
        f"app/main.py and worker/main.py already use: {CHUNK_SIZE_SECONDS}s for most platforms, "
        "300s for Granicus specifically (a cold-CDN-fill timeout risk at 900s, see that "
        "function's own comment -- WO-75, 2026-08-30). --engine gemini ignores platform "
        f"entirely and always defaults to {GEMINI_DEFAULT_CHUNK_SECONDS}s -- a "
        f"{CHUNK_SIZE_SECONDS}s chunk alone is {CHUNK_SIZE_SECONDS * 25} estimated input tokens, "
        "well over the free tier's entire 10000-tokens/minute budget in one call, a concern "
        "unrelated to Granicus's CDN timeout so it isn't platform-dependent.",
    )
    parser.add_argument(
        "--promote",
        action="store_true",
        help="After a successful ingest, automatically promote the TranscriptVersion this push "
        "corresponds to (freshly created, or an existing content-hash duplicate if re-running an "
        "identical transcription) to be the page's default (POST /internal/transcript-version/"
        "promote). Off by default -- a plain re-run of the normal backlog queue pushes brand-new "
        "pages, where the very first version is already is_default=True on creation and this is a "
        "no-op; it matters specifically for --url against an already-live page whose existing "
        "default already has segments+language, where ingest_resolution()'s automatic promotion "
        "won't fire on its own (see _promote()'s own docstring). Skipped only if the push produced "
        "no segments at all.",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Ignore any partial-progress checkpoint left by an earlier run and transcribe every "
        "meeting from chunk 1. By default a meeting that failed partway through (see "
        "transcribe_meeting()) resumes from the chunks it already finished, which is the whole "
        "point of the checkpoint -- one real 55-chunk meeting lost 50 finished chunks to a single "
        "failure on chunk 51. Use this when you suspect the saved chunks themselves are bad (e.g. "
        "they were transcribed with a smaller --model-size, or before a transcription-quality fix "
        "shipped), since the checkpoint only validates the chunking, not the model that produced "
        "the text.",
    )
    parser.add_argument(
        "--cpu-threads",
        type=int,
        default=None,
        help="Cap faster-whisper/CTranslate2 to this many CPU threads. Defaults to half this "
        "Mac's real physical core count (minimum 1) -- see _pick_default_cpu_threads(). Fewer "
        "threads means slower transcription but a lower sustained power draw / less heat, the "
        "direct lever for running a long unattended batch without overheating an older machine. "
        "Pass 0 to use CTranslate2's own default (every visible core -- the worker's own "
        "behavior) if this machine has real thermal headroom to spare.",
    )
    parser.add_argument(
        "--chunk-cooldown-seconds",
        type=float,
        default=0.0,
        help="Rest this many seconds after every ~--chunk-seconds of Whisper work, before "
        "starting the next chunk -- the thermal duty-cycle knob for a long unattended run on "
        "older/fanless hardware. 0 (default) preserves the original back-to-back-chunks "
        "behavior. Combined with a CPU_Speed_Limit check via `pmset -g therm`: if macOS is "
        "already throttling after this sleep, the script waits longer (see "
        "--thermal-poll-seconds) instead of piling more work onto an already-hot CPU.",
    )
    parser.add_argument(
        "--thermal-poll-seconds",
        type=float,
        default=30.0,
        help="When --chunk-cooldown-seconds is set and macOS reports CPU_Speed_Limit < 100 "
        "(pmset -g therm) after a cooldown, re-check every this-many seconds until it recovers "
        "to 100 before resuming (default 30). No effect if --chunk-cooldown-seconds is 0, or on "
        "a non-Mac where pmset isn't available.",
    )
    args = parser.parse_args()

    if args.url and args.urls_file:
        logger.error("--url and --urls-file are mutually exclusive.")
        sys.exit(1)

    if not _base_url():
        logger.error("ARCHIVE_BASE_URL is not set (check the repo's .env). Stopping.")
        sys.exit(1)
    if not os.environ.get("ARCHIVE_INGEST_TOKEN"):
        logger.error(
            "ARCHIVE_INGEST_TOKEN is not set (check the repo's .env). Stopping."
        )
        sys.exit(1)

    # Gap 2, WO-82 (2026-08-30, see BACKLOG.md): surface any already-saved
    # failed-ingest backup before doing anything else, so a leftover finished
    # transcription doesn't sit unnoticed the way chino-valley-az-2026-02-10
    # did for 2 real days. Checked this early (before model loading, which
    # can itself take a while) so it's visible fast even if the rest of the
    # run is interrupted or still warming up.
    _warn_about_stale_backups()

    # No longer resolved to one value here -- as of WO-75 (2026-08-30) each
    # meeting gets its own chunk size in process_one(), via
    # _resolve_chunk_seconds(), once that meeting's real platform is known.
    # args.chunk_seconds (None unless --chunk-seconds was passed) is just
    # passed through as the override every meeting checks first.
    chunk_seconds_display = (
        f"{args.chunk_seconds} (explicit --chunk-seconds override)"
        if args.chunk_seconds is not None
        else (
            f"{GEMINI_DEFAULT_CHUNK_SECONDS} (--engine gemini default)"
            if args.engine == "gemini"
            else f"per-platform default via chunk_size_seconds_for_platform() "
            f"(usually {CHUNK_SIZE_SECONDS}, 300 for Granicus)"
        )
    )

    if args.engine == "gemini":
        if args.model_size is not None:
            logger.warning("--model-size is ignored with --engine gemini")
        if args.cpu_threads is not None:
            logger.warning("--cpu-threads is ignored with --engine gemini")
        if args.language is not None:
            logger.warning(
                "--language is ignored with --engine gemini (its request config already pins en-US)"
            )
        model_size = cpu_threads = None
    else:
        if args.gemini_tokens_per_minute is not None:
            logger.warning(
                "--gemini-tokens-per-minute is ignored with --engine whisper"
            )
        model_size = args.model_size or _pick_default_model_size()
        cpu_threads = (
            args.cpu_threads
            if args.cpu_threads is not None
            else _pick_default_cpu_threads()
        )

    # A real, plain-English "what is this run actually doing" line up front
    # -- someone checking on an unattended overnight run should be able to
    # see the real config (engine, model size, whether it's a dry run, how
    # many meetings it's targeting) from the top of the log without reading
    # Python source.
    logger.info(
        "Run started: engine=%s, language=%s, model_size=%s (%s), cpu_threads=%s (%s), "
        "chunk_cooldown_seconds=%s, limit=%s, newest_first=%s, dry_run=%s, chunk_seconds=%s, "
        "promote=%s, resume=%s, target=%s",
        args.engine,
        args.language or "(auto-detect)",
        model_size,
        "explicit --model-size" if args.model_size else "auto-picked from local RAM",
        cpu_threads,
        "explicit --cpu-threads"
        if args.cpu_threads is not None
        else "auto-picked from local core count",
        args.chunk_cooldown_seconds,
        args.limit if args.limit is not None else "(none -- full backlog)",
        args.newest_first,
        args.dry_run,
        chunk_seconds_display,
        args.promote,
        not args.no_resume,
        args.url
        or (
            f"--urls-file {args.urls_file}"
            if args.urls_file
            else "(oldest-first backlog queue)"
        ),
    )

    register_all_finders()

    if args.engine == "gemini":
        from worker.transcription_engine import GeminiTranscriptionEngine

        gemini_kwargs = {}
        if args.gemini_tokens_per_minute is not None:
            gemini_kwargs["tokens_per_minute"] = args.gemini_tokens_per_minute
        try:
            engine = GeminiTranscriptionEngine(**gemini_kwargs)
        except RuntimeError as e:
            logger.error(str(e))
            sys.exit(1)
        logger.info("Gemini 3.5 Transcribe engine ready.")
    else:
        logger.info(
            "Loading faster-whisper model (this can take a while on first run, while weights download)..."
        )
        from worker.transcription_engine import FasterWhisperEngine

        engine = FasterWhisperEngine(
            model_size=model_size, cpu_threads=cpu_threads, language=args.language
        )
        logger.info("Model loaded.")

    async with aiohttp.ClientSession() as session:
        if args.url:
            # Bypasses the discovery queue entirely -- doesn't need to be a
            # page crud.list_transcription_backlog_candidates() would even
            # return (e.g. it's fine to target a page that already has a
            # transcript, to force a re-transcription). detect_platform()
            # is the same classifier /api/resolve itself uses; process_one()
            # re-resolves fresh regardless, so no other field here needs to
            # be real -- video_format is deliberately left unset (not
            # "youtube") so the cheap pre-filter in process_one() never
            # blocks an explicit, operator-chosen target.
            normalized = normalize_url(args.url)
            pages = [
                {
                    "slug": normalized,
                    "platform": detect_platform(args.url),
                    "external_id": None,
                    "source_url_normalized": normalized,
                    "video_url": None,
                    "video_format": None,
                }
            ]
        elif args.urls_file:
            # Same shape as the --url branch above, one dict per line --
            # see that branch's own comment for why the other fields can
            # stay unset (process_one() re-resolves fresh regardless).
            try:
                raw_lines = Path(args.urls_file).read_text().splitlines()
            except OSError as e:
                logger.error("Could not read --urls-file %s: %s", args.urls_file, e)
                sys.exit(1)
            urls = [
                line.strip()
                for line in raw_lines
                if line.strip() and not line.strip().startswith("#")
            ]
            if not urls:
                logger.info(
                    "%s has no URLs to process -- nothing to do.", args.urls_file
                )
                return
            # WO-1176: each line is parsed as a full tier-3 queue line, so
            # gov_id/title/date/meeting_body (and the source_url override)
            # reach the ingest payload; a bare-URL line still works.
            pages = [_page_from_queue_line(u) for u in urls]
        else:
            # Retries transient failures internally (see _request_json());
            # if it still fails after those retries, this is a real outage
            # or a bad token, not something more retrying would fix -- fail
            # clearly and immediately rather than an unhandled traceback,
            # since this is the very first thing a real overnight run does
            # and losing it here means losing the whole run before it even
            # starts (the real incident this whole change responds to).
            try:
                pages = await _get_candidates(
                    session, args.limit, newest_first=args.newest_first
                )
            except Exception as e:
                logger.error(
                    "Could not fetch the candidate list from %s, even after retrying: %s "
                    "-- nothing was transcribed this run. This is usually a real Archive "
                    "outage or a bad ARCHIVE_INGEST_TOKEN, not a bug in this script; check "
                    "the Archive service and .env before restarting.",
                    _base_url(),
                    e,
                )
                sys.exit(1)
        if not pages:
            logger.info("Transcription backlog is empty -- nothing to do.")
            return

        logger.info(
            "%s%d candidate meeting(s) from %s",
            "[DRY RUN] " if args.dry_run else "",
            len(pages),
            _base_url(),
        )

        run_start = time.monotonic()
        results = []
        ingested_count = skipped_count = failed_count = 0
        for i, page in enumerate(pages):
            item_wall_start = time.time()
            item_start = time.monotonic()
            logger.info(
                "Meeting %d/%d starting: %s -- %s",
                i + 1,
                len(pages),
                page.get("slug", "?"),
                page.get("source_url_normalized", ""),
            )
            try:
                result = await process_one(
                    session,
                    engine,
                    page,
                    dry_run=args.dry_run,
                    chunk_seconds_override=args.chunk_seconds,
                    engine_kind=args.engine,
                    promote=args.promote,
                    resume=not args.no_resume,
                    chunk_cooldown_seconds=args.chunk_cooldown_seconds,
                    thermal_poll_seconds=args.thermal_poll_seconds,
                )
            except Exception as e:
                result = {
                    "slug": page.get("slug", "?"),
                    "status": "failed",
                    "detail": f"{type(e).__name__}: {str(e)[:300]}",
                }
            elapsed = time.monotonic() - item_start
            results.append(result)

            if result["status"] == "ingested":
                ingested_count += 1
                log_fn = logger.info
            elif result["status"] == "skipped":
                skipped_count += 1
                log_fn = logger.info
            else:
                failed_count += 1
                log_fn = logger.error
            log_fn(
                "Meeting %d/%d finished in %.1fs: %s -- %s",
                i + 1,
                len(pages),
                elapsed,
                result["status"].upper(),
                result["detail"],
            )
            # Running totals after every meeting, not just at the very end --
            # the whole point of this is a run that might not make it to the
            # end unattended, so whoever checks the log partway through
            # should see real progress, not just individual meeting lines.
            logger.info(
                "Progress so far: %d ingested, %d skipped, %d failed (of %d total)",
                ingested_count,
                skipped_count,
                failed_count,
                len(pages),
            )
            _note_if_suspended(
                item_wall_start, item_start, f"meeting {page.get('slug', '?')}"
            )
            if i < len(pages) - 1:
                await asyncio.sleep(REQUEST_DELAY_SECONDS)

        total_elapsed = time.monotonic() - run_start
        logger.info(
            "RUN COMPLETE: %d ingested, %d skipped, %d failed (of %d candidates) in %.1fs.",
            ingested_count,
            skipped_count,
            failed_count,
            len(pages),
            total_elapsed,
        )


if __name__ == "__main__":
    load_dotenv()
    asyncio.run(main())

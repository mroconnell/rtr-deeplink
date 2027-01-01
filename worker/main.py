"""Entry point for the transcription worker service (see render.yaml's
`type: worker` block). Loads the transcription model once, then loops:
claim the oldest pending chunk, extract its audio, transcribe it, persist
the result, repeat.

Deliberately reaches into archive.db directly (not through the token-gated
/internal/* HTTP pattern app/ uses to talk to the Archive) -- this process
IS Archive backend logic, just running in a process shape (long-lived, no
web request timeout) the Archive's own web dyno can't provide. It also
imports app.platforms (via register_all_finders()/get_finder()) purely to
re-resolve a fresh media URL before each chunk -- read-only, stateless,
no state coupling back the other way. See app/platforms/media_probe.py's
docstring for the fuller dependency-direction reasoning.
"""

import asyncio
import contextlib
import logging
import os
import resource
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


def _init_sentry() -> None:
    """No-op when SENTRY_DSN unset, same degrade pattern as app/main.py's
    matching _init_sentry() (deliberately duplicated per service). This
    process never serves HTTP, so there's no ASGI app to auto-instrument
    -- what this buys here is the SDK's logging integration, which turns
    every existing logger.exception() call in the loop below (and in
    archive.db/archive.utils.email, which this process calls directly)
    into a Sentry event with no per-call-site changes needed."""
    dsn = os.environ.get("SENTRY_DSN", "")
    if not dsn:
        return
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        traces_sample_rate=0,
    )


_init_sentry()

from app.platforms import register_all_finders
from app.platforms.base import UnsupportedPlatformError, get_finder
from app.platforms.coverage_check import (
    is_source_end_failure,
    no_audio_after,
    own_transcript_early_end_warning,
    recording_is_silent,
)
from app.platforms.embedded_captions import EMBEDDED_CAPTIONS_MARKER
from app.platforms.failure_labels import with_label
from app.platforms.lanes import wrong_lane_reason
from app.platforms.media_probe import (
    chunk_size_seconds_for_platform,
    extract_chunk_audio,
    extract_chunk_audio_splitting_on_timeout,
    extract_full_audio,
    is_plausible_meeting_duration,
    last_probe_error,
    probe_duration,
    probe_multi_clip_chunk_plan,
    should_cache_whole_audio,
    slice_cached_audio,
    transcription_media_url,
)
from app.platforms.models import TranscriptSegment
from app.platforms.direct_file import (
    is_asf_direct_media_url,
    is_granicus_feed_url,
)
from app.platforms.reresolve import reresolve_for_transcription
from app.utils.retry import retry_async
from app.utils.vtt_parser import detect_language_from_texts, is_likely_garbled
from archive.db import crud, hub_slugs
from archive.utils import email as email_utils
from worker.segment_utils import (
    chunk_duration,
    chunk_start,
    count_seam_overlap_segments,
    is_last_window_of_source,
    shift_segments,
)
from worker.transcription_engine import TranscriptionEngine, build_default_engine

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("rtr_worker")

# How often to poll when there's real work to keep chasing, vs. how long to
# back off after an empty claim (nothing queued) -- no cron/external
# trigger needed since this is a persistent process (see the plan this was
# built from for why that's the ~$/mo tradeoff already accepted).
POLL_INTERVAL_SECONDS = 5
EMPTY_POLL_BACKOFF_SECONDS = 15
# Real gap this closes: originally an empty poll logged nothing at all, so
# "no new log lines" was ambiguous between "nothing queued" and "silently
# stuck" -- confirmed confusing in practice (2026-08-08). Logged only every
# Nth empty poll (~5 min at EMPTY_POLL_BACKOFF_SECONDS=15s), not every poll,
# so this stays a liveness signal rather than log spam.
EMPTY_POLL_HEARTBEAT_EVERY = 20

# Excerpt length for the completion email -- plain character count, not
# trying to break on a sentence boundary; good enough for "here's a taste,
# click through for the rest."
EMAIL_EXCERPT_CHARS = 500

# How often to even check for an auto-generation candidate, separate from
# the much shorter poll/backoff cadence above -- checking on literally
# every empty poll (every 15s) would be wasteful (a full-table scan plus a
# live re-resolve + feasibility probe against a real source, not a cheap
# DB-only check). 5 minutes is frequent enough that a freshly-archived,
# transcript-less meeting doesn't sit idle for long once the queue is
# otherwise empty.
AUTO_GENERATION_CHECK_INTERVAL_SECONDS = 300

# Auto-generated jobs need *some* requester_email (the column is required)
# -- decided 2026-08-09 to use a real person's address. It used to double
# as a per-job activity feed (one "ready" email per job); since WO-1979
# (2026-11-02) self-generated jobs send no per-job requester email (see
# _is_self_generated()) and the daily worker report lists them instead. Auto-generation is simply disabled
# (maybe_generate_auto_job() always returns False) if this isn't set,
# rather than guessing at a placeholder address.
AUTO_TRANSCRIPTION_REQUESTER_EMAIL = os.environ.get(
    "AUTO_TRANSCRIPTION_REQUESTER_EMAIL", ""
)

# Retry/backoff for maybe_generate_auto_job()'s live feasibility check --
# the one place in this process that had the same one-shot-no-retry gap
# scripts/transcribe_backlog_locally.py had (BACKLOG.md's entry on that
# script; checked here as part of the same fix, 2026-08-22).
#
# Why this path specifically and not the chunk-processing path below: a
# chunk failure already gets three tries (crud.MAX_CONSECUTIVE_CHUNK_
# FAILURES) plus job-level retries for user-priority jobs, and everything
# transcribed so far is already persisted in TranscriptionJob.
# partial_segments -- the worker never discards finished chunks. The
# feasibility check had neither: one transient resolve/probe failure wrote
# a real `failed` TranscriptionJob row via
# create_failed_auto_transcription_job(), which is what
# _cooldown_active() counts, so a single flaky moment pushed that page a
# full day out (doubling per consecutive failure, up to 30 days) even
# though nothing was wrong with it.
#
# Same MEDIA_ATTEMPTS=2 default and short backoff as the local script, for
# the same reason and with the same honest limit (one retry demonstrably
# isn't enough for every real case -- see that script's own constant
# comment). Sleeping a few seconds here is free: this only ever runs when
# this worker found nothing claimable, gated behind
# AUTO_GENERATION_CHECK_INTERVAL_SECONDS.
AUTO_GENERATION_ATTEMPTS = 2
AUTO_GENERATION_RETRY_BASE_DELAY_SECONDS = 10.0
AUTO_GENERATION_RETRY_MAX_DELAY_SECONDS = 60.0

# --- Batch top-up (WO-1148) -----------------------------------------------
#
# scripts/bulk_queue_transcription_backlog.py's hourly GitHub Actions cron
# existed to give both cloud workers real *concurrent* work beyond what
# maybe_generate_auto_job()'s one-at-a-time idle trickle produces (see that
# script's own module docstring). Confirmed live 2026-09-27 (BACKLOG.md):
# running that feasibility check from a GitHub Actions runner produces a
# real, high-volume false-negative -- Granicus, Cablecast, IQM2, ChampDS
# and CivicClerk all served a real HTTP 403/404/timeout to GitHub's own
# runner IPs that this worker's IP never sees (confirmed by re-running the
# identical check from a residential Mac and by this worker's own
# uneventful day-to-day extraction from these same hosts for real jobs).
# WO-83's cooldown mechanism can't tell that failure apart from a
# genuinely dead source, so it quietly pushed nearly the entire backlog
# into escalating (1-to-30-day) cooldown -- both workers sat at
# active_jobs=0 with backlog_no_transcript=541 behind them.
#
# The fix is to run the SAME feasibility check from a location these hosts
# don't block, instead of trying to detect-and-exempt a connection-level
# failure after the fact. This worker's own IP already qualifies (it
# extracts real audio from these hosts every day), and it already has
# direct, in-process access to archive.db.crud and app.platforms -- no
# HTTP round trip needed. The GitHub Actions cron is retired (see
# .github/workflows/bulk-queue-transcription-backlog.yml's own comment);
# scripts/bulk_queue_transcription_backlog.py stays for manual/dry-run use.
#
# Gated by BULK_TOPUP_ENABLED (render.yaml) rather than always-on: with
# two worker services sharing one database, running this on both would
# double the live probe traffic against these hosts for no benefit --
# create_transcription_job()'s own dedup means whichever one loses the
# race just gets the winner's job back. Only rtr-transcription-worker
# (not -2) carries this env var.
BULK_TOPUP_ENABLED = os.environ.get("BULK_TOPUP_ENABLED", "") == "true"

# Separate, much longer cadence than AUTO_GENERATION_CHECK_INTERVAL_SECONDS:
# this does a real pool fetch plus up to BULK_TOPUP_JOB_LIMIT live
# re-resolve+ffprobe feasibility checks, not one cheap DB-only decision.
BULK_TOPUP_CHECK_INTERVAL_SECONDS = 1800  # 30 minutes

# Same defaults scripts/bulk_queue_transcription_backlog.py's
# CANDIDATE_POOL_SIZE/BATCH_SIZE used -- large enough to clear a dense
# skippable band (e.g. a run of YouTube-backed pages) in one pass without
# unbounded per-candidate probing cost, and well under
# MAX_CONCURRENT_TRANSCRIPTION_JOBS=15 so a real live visitor's own
# request always still has headroom.
BULK_TOPUP_POOL_SIZE = 100
BULK_TOPUP_JOB_LIMIT = 8

# Idle-time hub-slug freeze sweep (backlog triage 2026-10-16). The Archive
# web service has no scheduler, so a government that went quiet after
# earning its freeze would otherwise wait for someone to run
# scripts/freeze_hub_slugs.py by hand. hub_slugs.sweep_unfrozen() is
# bounded (hub_slugs.SWEEP_LIMIT governments per pass, one short
# transaction each) and idempotent, so both worker services running it is
# harmless. Hourly is plenty: the gate is measured in days.
HUB_SLUG_FREEZE_CHECK_INTERVAL_SECONDS = 3600

_RESULT_CREATED = "created"  # a real TranscriptionJob now exists
_RESULT_INGESTED = "ingested"  # resolved directly via embedded captions, no job needed
_RESULT_FAILED = "failed"  # feasibility check failed, recorded for cooldown
_RESULT_CAPPED = "capped"  # too_many_active_jobs -- stop, don't try another candidate


def _auto_media_kind(video_format) -> str:
    return "audio" if (video_format or "") in ("mp3", "wav") else "video"


async def _generate_one_candidate(candidate: dict) -> str:
    """Runs the exact feasibility gate maybe_generate_auto_job() always
    ran -- live re-resolve, embedded-captions check, chunk-plan/duration
    probe, then either a direct ingest, a real job, or a recorded probe
    failure -- for ONE candidate dict (meeting_page_id, slug, source_url,
    platform, video_url, gov_id). Split out from maybe_generate_auto_job()
    (WO-1148) so maybe_generate_batch_auto_jobs() can drive it over
    several candidates in one pass without duplicating this ~150-line
    gate. Returns one of the _RESULT_* constants above.
    """
    slug = candidate["slug"]
    source_url = candidate["source_url"]
    platform = candidate["platform"]
    video_url = candidate.get("video_url")

    async def _fail(reason: str, *, meeting_date=None) -> None:
        # WO-2091: the label goes in front; it decides the next try.
        reason = with_label(reason, meeting_date=meeting_date)
        logger.info("Auto-generation: %s not feasible (%s)", slug, reason)
        await crud.create_failed_auto_transcription_job(
            meeting_page_id=candidate["meeting_page_id"],
            requester_email=AUTO_TRANSCRIPTION_REQUESTER_EMAIL,
            error_message=reason,
        )

    try:
        finder = get_finder(platform)
        # get_finder() stays outside the retry on purpose: an unregistered
        # platform is a permanent answer, and its failure message shape
        # ("Re-resolve failed: ...") is unchanged from before this retry
        # existed. `finder` is also needed below (unconditionally, once
        # this succeeds) for the embedded-captions check, which is always
        # about this page's own ORIGINAL platform -- never the WO-1073
        # video_url fallback's platform, even when that fallback is what
        # actually supplied the media.
        #
        # WO-1073: `reresolve_for_transcription()` (not a bare
        # `finder.resolve(source_url)`) so a page whose stored
        # source_url its own adapter can't parse (e.g. a bare CivicClerk
        # portal root with no event id -- see that module's own Mary
        # Esther, FL writeup) can still fall back to its stored
        # `video_url` instead of failing this re-resolve forever.
        result = await retry_async(
            lambda: reresolve_for_transcription(
                finder=finder,
                platform=platform,
                source_url=source_url,
                video_url=video_url,
            ),
            label=f"auto-generation re-resolve of {source_url}",
            attempts=AUTO_GENERATION_ATTEMPTS,
            base_delay=AUTO_GENERATION_RETRY_BASE_DELAY_SECONDS,
            max_delay=AUTO_GENERATION_RETRY_MAX_DELAY_SECONDS,
            logger=logger,
            permanent_exceptions=(UnsupportedPlatformError,),
        )
    except Exception as e:
        await _fail(f"Re-resolve failed: {e}")
        return _RESULT_FAILED

    # WO-1065: some Invintus meetings have real captions baked directly
    # into the video stream (CEA-608), which app/platforms/invintus.py's
    # resolve() only ever cheaply *probes* for -- see
    # app/platforms/embedded_captions.py's module docstring. When the
    # fresh re-resolve above says a page is in that state, extracting the
    # real text here is strictly cheaper than a Whisper transcription job
    # (no model, and it's the government's own words), so it's tried
    # first, before ever falling into the ordinary chunk-job path below.
    # `getattr` duck-types on the exact method name invintus.py's
    # InvintusAssetFinder.extract_embedded_captions() docstring commits
    # to, rather than importing that class directly -- any future
    # adapter that grows the same method gets this for free.
    extractor = getattr(finder, "extract_embedded_captions", None)
    if extractor is not None and any(
        EMBEDDED_CAPTIONS_MARKER in w for w in (result.transcript_warnings or [])
    ):
        logger.info("Auto-generation: %s has embedded captions, extracting", slug)
        started = time.monotonic()
        try:
            cues = await extractor(source_url)
        except Exception as e:
            await _fail(f"Embedded caption extraction failed: {e}")
            return _RESULT_FAILED
        elapsed = time.monotonic() - started
        logger.info(
            "Auto-generation: %s embedded-caption extraction finished in %.0fs "
            "(%s cues)",
            slug,
            elapsed,
            len(cues),
        )
        if cues:
            result.segments = [TranscriptSegment(**cue) for cue in cues]
            result.transcript_warnings = [
                w
                for w in (result.transcript_warnings or [])
                if EMBEDDED_CAPTIONS_MARKER not in w
            ]
            result.transcript_language = detect_language_from_texts(
                cue["text"] for cue in cues
            )
            # Same wording (and _GARBLED_MARKER substring) as
            # app/platforms/invintus.py's own scraped-caption path -- kept
            # identical on purpose so a garbled embedded-captions page is
            # classified the same way everywhere else already checks for
            # this exact text (archive/db/crud.py's _GARBLED_MARKER).
            if is_likely_garbled(cues, lang=result.transcript_language):
                result.transcript_warnings.append(
                    "This transcript looks garbled at the source (not "
                    "a parsing bug on our end) -- treat it as "
                    "approximate. You can request a transcript from "
                    "the audio instead."
                )
            payload = {**result.model_dump(), "source": "sourced"}
            # Per CLAUDE.md's "send gov_id in every ingest payload" rule --
            # this pins the SAME page find_auto_transcription_candidate()
            # already picked, so it can never raise GovernmentMismatch; it
            # just keeps a passive re-resolve from silently re-deriving
            # identity for an already-keyed page.
            if candidate.get("gov_id"):
                payload["gov_id"] = candidate["gov_id"]
            try:
                await crud.ingest_resolution(
                    payload=payload, input_url_normalized=source_url
                )
            except crud.SharedListingConflict as e:
                await _fail(str(e))
                return _RESULT_FAILED
            logger.info(
                "Auto-generation: %s ingested %d embedded-caption segments",
                slug,
                len(cues),
            )
            return _RESULT_INGESTED
        # The resolve-time probe said yes, but a full extraction over the
        # whole stream found no real words -- fall through to the
        # ordinary Whisper chunk-job path below unchanged, same as any
        # other page with no embedded-captions marker at all.
        logger.info(
            "Auto-generation: %s embedded-caption extraction found no words, "
            "falling back to transcription",
            slug,
        )

    # WO-1045: the playable video_url, or a server-only stream (ChampDS VOD2).
    media_url = transcription_media_url(result)
    if not media_url:
        # A resolve that succeeded and found no media is a real answer
        # about this page, not a transient failure -- recorded immediately,
        # no retry, exactly as before.
        await _fail(
            "No usable audio or video source was found.", meeting_date=result.date
        )
        return _RESULT_FAILED

    # WO-2091: the pick only knew the video stored on the page. This fresh
    # resolve may have found one on YouTube, Vimeo or Viebit, which Render
    # must not fetch. Store it, so the lane that can read it sees the page.
    lane_reason = wrong_lane_reason(result)
    if lane_reason:
        try:
            payload = {**result.model_dump(), "source": "sourced"}
            if candidate.get("gov_id"):
                payload["gov_id"] = candidate["gov_id"]
            await crud.ingest_resolution(
                payload=payload, input_url_normalized=source_url
            )
        except Exception:
            logger.warning(
                "Auto-generation: %s: could not store the new video address",
                slug,
                exc_info=True,
            )
        await _fail(lane_reason)
        return _RESULT_FAILED

    # WO-79: a meeting split into several real per-clip files with no
    # single combined recording (some Swagit tenants -- see
    # app/platforms/swagit.py, app/platforms/media_probe.py's
    # probe_multi_clip_chunk_plan()) gets a per-clip chunk plan instead
    # of a duration probe of just the first clip -- the whole point being
    # that the eventual transcript covers the WHOLE meeting, not a
    # fraction of it. Same retry policy as the ordinary single-probe
    # below, for the same reason (this only runs when idle, so a few
    # seconds of backoff here is free). Falls back to the ordinary
    # single-clip path (unchanged) if the plan can't be built -- see that
    # function's own "all-or-nothing" docstring.
    chunk_plan: Optional[list] = None
    duration: Optional[float] = None
    if len(result.video_segments) > 1:
        chunk_plan = await retry_async(
            lambda: probe_multi_clip_chunk_plan(
                result.video_segments,
                source_page_url=source_url,
                # WO-95: same cap the fixed-window path gets, so one very
                # long clip can't become one very long chunk.
                max_chunk_seconds=chunk_size_seconds_for_platform(result.platform),
            ),
            label=f"auto-generation multi-clip chunk-plan probe of {source_url}",
            attempts=AUTO_GENERATION_ATTEMPTS,
            base_delay=AUTO_GENERATION_RETRY_BASE_DELAY_SECONDS,
            max_delay=AUTO_GENERATION_RETRY_MAX_DELAY_SECONDS,
            logger=logger,
            retryable_failure=lambda p: None if p else "clip probe(s) failed",
        )
        if chunk_plan:
            duration = chunk_plan[-1]["start"] + chunk_plan[-1]["duration"]

    if duration is None:
        duration = await retry_async(
            lambda: probe_duration(media_url, source_page_url=source_url),
            label=f"auto-generation ffprobe of {media_url}",
            attempts=AUTO_GENERATION_ATTEMPTS,
            base_delay=AUTO_GENERATION_RETRY_BASE_DELAY_SECONDS,
            max_delay=AUTO_GENERATION_RETRY_MAX_DELAY_SECONDS,
            logger=logger,
            # probe_duration() never raises -- None covers every failure,
            # including the 120s subprocess timeout this retry is aimed at.
            retryable_failure=lambda d: (
                None if d is not None else "ffprobe read nothing"
            ),
        )
    if duration is None:
        detail = last_probe_error(media_url)
        await _fail(
            "Found a media source but couldn't read it."
            + (f" ({detail})" if detail else "")
        )
        return _RESULT_FAILED
    if not is_plausible_meeting_duration(duration):
        await _fail("Media duration doesn't look like a full meeting recording.")
        return _RESULT_FAILED

    try:
        job = await crud.create_transcription_job(
            payload=result.model_dump(),
            input_url_normalized=source_url,
            requester_email=AUTO_TRANSCRIPTION_REQUESTER_EMAIL,
            media_url=media_url,
            media_kind=_auto_media_kind(result.video_format),
            probed_duration_seconds=duration,
            chunk_size_seconds=chunk_size_seconds_for_platform(result.platform),
            skip_confirmation=True,
            priority=crud.PRIORITY_LOW,
            chunk_plan=chunk_plan,
            auto_candidate_page_id=candidate.get("meeting_page_id"),
        )
    except crud.SharedListingConflict as e:
        # WO-2094: the page's address is a list, and it now gives another
        # meeting. Recorded, so the page cools down instead of being picked
        # again on every poll.
        await _fail(str(e))
        return _RESULT_FAILED
    if job.get("error") == "resolved_page_cooling_down":
        # WO-1981: the re-resolve landed on a different page that is busy
        # or cooling down. crud recorded a failure on the candidate page,
        # so it cools down too instead of being re-picked every poll.
        logger.info(
            "Auto-generation: %s resolves to page %s, which is busy or "
            "cooling down -- no job made, candidate cools down",
            slug,
            job.get("slug"),
        )
        return _RESULT_FAILED
    # WO-1148: only reachable in practice via maybe_generate_batch_auto_jobs()
    # -- the single-candidate caller only ever runs when run_forever() has
    # already confirmed the active job table is empty, so this can't fire
    # there. The batch caller has no such guarantee once it's created a few
    # jobs of its own, so this has to be checked here rather than assumed.
    if job.get("error") == "too_many_active_jobs":
        logger.info(
            "Auto-generation: %s -- too_many_active_jobs, headroom used up", slug
        )
        return _RESULT_CAPPED
    logger.info("Auto-generation: created job %s for %s", job.get("job_id"), slug)
    return _RESULT_CREATED


async def maybe_generate_auto_job() -> bool:
    """Looks for a MeetingPage missing a good transcript and, if one
    exists and isn't in cooldown, creates a low-priority self-generated
    transcription job for it -- see BACKLOG_DONE.md's auto-idle-time entry.
    Caller (run_forever()) is responsible for only calling this when the
    job queue is confirmed empty and the check interval has elapsed.
    Returns True if a job (real or feasibility-failed) was created, so the
    caller can treat that the same as "did work" for polling-cadence
    purposes -- False means there was nothing to do (or auto-generation
    isn't configured), not that something went wrong.
    """
    if not AUTO_TRANSCRIPTION_REQUESTER_EMAIL:
        return False

    candidate = await crud.find_auto_transcription_candidate()
    if candidate is None:
        return False

    logger.info(
        "Auto-generation: trying candidate %s (%s)",
        candidate["slug"],
        candidate["source_url"],
    )
    await _generate_one_candidate(candidate)
    return True


async def maybe_generate_batch_auto_jobs() -> int:
    """The batch counterpart to maybe_generate_auto_job() (WO-1148) --
    pulls a pool of backlog candidates across ANY platform (not just the
    single oldest one) and runs the same feasibility gate over each,
    stopping once BULK_TOPUP_JOB_LIMIT real jobs exist or headroom under
    MAX_CONCURRENT_TRANSCRIPTION_JOBS runs out. See this module's own
    "Batch top-up" comment block for why this exists and why it must run
    from here (this worker's own IP) rather than from GitHub Actions.

    No-op (returns 0 immediately) unless BULK_TOPUP_ENABLED and
    AUTO_TRANSCRIPTION_REQUESTER_EMAIL are both set. Returns the number of
    REAL jobs created this pass -- an embedded-captions direct ingest or a
    recorded probe failure both still represent real work done on a
    candidate, but neither consumes active-job headroom, so neither counts
    toward the job-limit stop condition.
    """
    if not (BULK_TOPUP_ENABLED and AUTO_TRANSCRIPTION_REQUESTER_EMAIL):
        return 0

    # WO-2041: render_fetchable_only drops YouTube (drip Mac only, see
    # docs/YOUTUBE_DRIP_RUNBOOK.md), Vimeo (challenges Render; the Mac's
    # Vimeo lane) and Viebit (robots.txt forbids us) before the pool is
    # counted, so they never cost a re-resolve or a recorded "failure".
    candidates = await crud.list_transcription_backlog_candidates(
        limit=BULK_TOPUP_POOL_SIZE, render_fetchable_only=True
    )
    created = 0
    for row in candidates:
        if created >= BULK_TOPUP_JOB_LIMIT:
            break
        # Belt and braces for the filter above, same helper.
        if not crud.render_may_fetch(
            row.get("platform"), row.get("video_format"), row.get("video_url")
        ):
            continue
        candidate = {
            "meeting_page_id": row["meeting_page_id"],
            "slug": row["slug"],
            "source_url": row["source_url_normalized"],
            "platform": row["platform"],
            "video_url": row.get("video_url"),
            "gov_id": row.get("gov_id"),
        }
        logger.info(
            "Batch top-up: trying candidate %s (%s)",
            candidate["slug"],
            candidate["source_url"],
        )
        try:
            outcome = await _generate_one_candidate(candidate)
        except Exception:
            logger.exception(
                "Batch top-up: unhandled error on candidate %s", candidate["slug"]
            )
            continue
        if outcome == _RESULT_CREATED:
            created += 1
        elif outcome == _RESULT_CAPPED:
            if created:
                logger.info("Batch top-up: created %d job(s) this pass", created)
            return created

    if created < BULK_TOPUP_JOB_LIMIT:
        created += await _second_chance_pass(BULK_TOPUP_JOB_LIMIT - created)

    if created:
        logger.info("Batch top-up: created %d job(s) this pass", created)
    return created


async def _second_chance_pass(slots: int) -> int:
    """WO-2028: fill the batch's leftover slots with resting pages owed
    their one extra try (crud.list_second_chance_candidates()). Runs only
    after the ordinary backlog, so it never displaces it. Returns the real
    jobs created.

    The cap lives in the job history: any job made on the page after
    crud.SECOND_CHANCE_CUTOFF ends its eligibility. _generate_one_candidate()
    makes one on every outcome but two -- an embedded-caption ingest and
    an unhandled error -- so those two record a failed job here, or the
    page would be offered again every pass. A capped result makes no job
    and leaves the page due for the next pass, which is what we want."""
    created = 0
    for candidate in await crud.list_second_chance_candidates(limit=slots):
        logger.info(
            "Second chance: trying resting page %s (%s)",
            candidate["slug"],
            candidate["source_url"],
        )
        try:
            outcome = await _generate_one_candidate(candidate)
        except Exception as e:
            logger.exception("Second chance: unhandled error on %s", candidate["slug"])
            outcome = None
            note = f"Second-chance try (WO-2028) hit an error: {e}"
        else:
            note = "Second-chance try (WO-2028) used: ingested embedded captions."
        if outcome in (None, _RESULT_INGESTED):
            await crud.create_failed_auto_transcription_job(
                meeting_page_id=candidate["meeting_page_id"],
                requester_email=AUTO_TRANSCRIPTION_REQUESTER_EMAIL,
                error_message=note[:1000],
            )
        elif outcome == _RESULT_CREATED:
            created += 1
        elif outcome == _RESULT_CAPPED:
            break
    return created


async def maybe_freeze_hub_slugs() -> int:
    """One bounded pass of the hub-slug freeze sweep. Returns how many
    governments it froze. Runs only from run_forever()'s idle branch,
    never on a read path -- see hub_slugs.apply_gate()'s docstring."""
    return await hub_slugs.sweep_unfrozen()


# --- Keeping a live claim alive ------------------------------------------

# How often a working worker refreshes its claim. Well under
# archive/db/crud.py's STALE_CLAIM_AFTER (5 minutes), so several
# heartbeats have to be missed before another worker considers the job
# abandoned -- one slow query or a brief hiccup must not hand the job to
# somebody else while this process is still working on it.
CLAIM_HEARTBEAT_SECONDS = 60

# WO-57 made this heartbeat unconditional -- a working worker refreshes
# its claim "for as long as this genuinely runs" -- specifically because
# ffmpeg extraction is bounded (2x _SUBPROCESS_TIMEOUT_SECONDS per call;
# WO-1995's split-on-timeout makes at most 15 calls for a 900 s chunk with
# a 60 s floor, at most about 60 min, under STUCK_JOB_THRESHOLD) but
# faster-whisper transcription is not: engine.transcribe_chunk() ->
# asyncio.to_thread(self._transcribe_sync, ...)
# (worker/transcription_engine.py) has no wait_for and no timeout. That
# was deliberate (a legitimately slow chunk must never be reclaimed out
# from under its own worker, see tests/test_claim_heartbeat.py), but it
# also meant nothing bounded a *wedged* call -- one that hangs forever --
# so it could pin a job in_progress with no error and no failure email
# (BACKLOG.md's WO-57 heartbeat entry, WO-936).
#
# crud.STUCK_JOB_THRESHOLD is the fix: past that much time with no chunk
# finished, _heartbeat_loop() below stops refreshing so STALE_CLAIM_AFTER
# can finally reclaim the job. It reuses the SAME threshold
# crud.list_stuck_transcription_jobs() uses to flag a job in the daily
# report -- see that constant's own comment in archive/db/crud.py for why
# one number sized with a wide margin over any real per-chunk pace (job
# 911, ~15 min/chunk, the slowest ever measured) makes this safe rather
# than reopening WO-57's double-claim corruption: nothing legitimate has
# ever run remotely close to it, so this only ever fires on a job that is
# genuinely wedged or OOM-looping. This does NOT cancel the stuck
# transcription call itself (asyncio.to_thread can't be cancelled -- the
# thread and its loaded model leak until the process is redeployed) --
# it only stops protecting the claim, which is the cheap, safe half.


async def _heartbeat_loop(job_id: int) -> None:
    """Refresh this job's claim until cancelled. Never raises out: a
    failed heartbeat is worth a log line, but it must not take down the
    chunk that is otherwise going fine -- the worst case is the claim
    going stale, which is a recoverable state the system already
    handles.

    Capped at crud.STUCK_JOB_THRESHOLD (WO-936) -- see that module-level
    comment above for why stopping here, past that ceiling, is safe
    rather than a regression of WO-57's own fix.
    """
    started = time.monotonic()
    max_lifetime_seconds = crud.STUCK_JOB_THRESHOLD.total_seconds()
    while True:
        await asyncio.sleep(CLAIM_HEARTBEAT_SECONDS)
        if time.monotonic() - started >= max_lifetime_seconds:
            logger.warning(
                "Job %s: heartbeat reached its %.0fs ceiling with no chunk "
                "finished or failed yet -- stopping so the claim can go "
                "stale and be reclaimed instead of pinning this job "
                "forever (see crud.STUCK_JOB_THRESHOLD)",
                job_id,
                max_lifetime_seconds,
            )
            return
        try:
            if not await crud.heartbeat_claim(job_id):
                logger.info(
                    "Job %s: claim no longer in_progress, stopping heartbeat", job_id
                )
                return
        except Exception:
            logger.warning("Job %s: claim heartbeat failed", job_id, exc_info=True)


@asynccontextmanager
async def _keeping_claim_alive(job_id: int):
    """Hold a job's claim for as long as this block genuinely runs.

    Without this, a chunk slower than STALE_CLAIM_AFTER looked exactly
    like a crashed worker: the other replica claimed the same job, derived
    the same chunk_index from an unchanged chunks_completed, and both
    reported success -- appending the same window twice and skipping a
    real chunk, silently. See STALE_CLAIM_AFTER's own comment.

    Safe to wrap the whole chunk in because neither half blocks the event
    loop: extraction is subprocess I/O, and transcription goes through
    asyncio.to_thread (worker/transcription_engine.py). A heartbeat that
    could not actually fire during the slow part would be worse than
    none, since it would look like protection while providing none.
    """
    task = asyncio.create_task(_heartbeat_loop(job_id))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# --- Whole-meeting audio cache, for seek-hostile progressive sources ----

# Where a job's once-downloaded audio lives between chunks. Deliberately
# the worker's own local disk and NOT shared storage: it is a cache, not
# state. Two workers can claim different chunks of the same job, so a
# second worker simply finds no cache and downloads its own copy -- worst
# case two downloads instead of one per chunk, which is still an order of
# magnitude better than the per-chunk seeking this replaces. Nothing is
# ever *correct* only because the cache was there.
_AUDIO_CACHE_ROOT = Path(tempfile.gettempdir()) / "rtr_job_audio"


def _job_audio_cache_path(job_id: int) -> Path:
    return _AUDIO_CACHE_ROOT / f"job_{job_id}.mp3"


def _clear_job_audio_cache(job_id: int) -> None:
    """Drop a finished job's cached audio. Called on every terminal
    outcome; a missed one costs disk, not correctness, and
    _reset_audio_cache_root() sweeps those on the next restart."""
    try:
        _job_audio_cache_path(job_id).unlink(missing_ok=True)
    except OSError:
        logger.warning(
            "Could not remove cached audio for job %s", job_id, exc_info=True
        )


def _reset_audio_cache_root() -> None:
    """Wipe the cache directory at startup. A worker that crashed or was
    redeployed mid-job leaves files nothing will ever ask for again, and
    Render's disk is not large."""
    try:
        if _AUDIO_CACHE_ROOT.exists():
            shutil.rmtree(_AUDIO_CACHE_ROOT, ignore_errors=True)
        _AUDIO_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.warning("Could not reset the job audio cache", exc_info=True)


async def _chunk_audio_via_cache(
    *,
    job_id: int,
    media_url: str,
    source_url: str,
    start: float,
    duration: float,
    out_path: Path,
    is_final_chunk: bool = False,
) -> tuple[bool, Optional[str]]:
    """Slice this chunk out of the job's cached audio, downloading that
    cache first if this worker does not have it yet. `is_final_chunk` is
    passed through to slice_cached_audio() (WO-935): a last chunk may
    legitimately be shorter than requested, a middle one may not."""
    cached = _job_audio_cache_path(job_id)
    if not cached.exists():
        logger.info(
            "Job %s: pulling whole-meeting audio once (seek-hostile source)", job_id
        )
        ok, reason = await extract_full_audio(
            media_url, source_page_url=source_url, out_path=cached
        )
        if not ok:
            # Leave nothing half-written behind for the next chunk to
            # mistake for a good cache.
            cached.unlink(missing_ok=True)
            return False, reason
        logger.info(
            "Job %s: cached %s bytes of audio; every later chunk of this job "
            "is now a local slice with no network at all",
            job_id,
            cached.stat().st_size,
        )
    return await slice_cached_audio(
        cached,
        start=start,
        duration=duration,
        out_path=out_path,
        is_final_chunk=is_final_chunk,
    )


async def process_next_chunk(engine: TranscriptionEngine) -> bool:
    """Claims and processes one chunk. Returns True if a chunk was claimed
    (regardless of whether it succeeded), False if there was nothing to do
    -- the caller uses that to decide how long to sleep before polling
    again.
    """
    claim = await crud.claim_next_chunk()
    if claim is None:
        return False

    job_id = claim["job_id"]
    chunk_index = claim["chunk_index"]
    source_url = claim["source_url"]
    platform = claim["platform"]
    chunk_size = claim["chunk_size_seconds"]
    total_duration = claim["probed_duration_seconds"]
    total_chunks = claim["total_chunks"]

    logger.info("Claimed job %s: chunk %s/%s", job_id, chunk_index + 1, total_chunks)

    chunk_plan = claim.get("chunk_plan")
    if chunk_plan:
        # WO-79: this job's chunks are real per-clip boundaries (some
        # Swagit meetings with no single combined recording -- see
        # archive/db/models.py's TranscriptionJob.chunk_plan docstring),
        # not the usual fixed chunk_size_seconds windows -- chunk_index
        # maps directly onto chunk_plan[chunk_index], whose own `start`
        # is already this entry's cumulative MEETING-relative offset (used
        # below for shift_segments -- see that function's own docstring).
        # Extraction reads `media_start`/`duration` off the entry, which
        # since WO-95 may be a window within a long clip rather than the
        # whole clip -- same extract_chunk_audio() call either way, just
        # against that clip's own file.
        #
        # Deliberately skips the live re-resolve-and-refresh below: doing
        # that safely for a specific clip would mean re-resolving the
        # whole meeting AND re-matching this clip by its own `seq` (the
        # single-video case only ever needs to refresh one URL) -- out of
        # scope for this pass (see BACKLOG.md/WO-79's own PR notes). The
        # frozen per-clip URL is used directly; every confirmed real
        # tenant's clip URLs are the same non-signed
        # archive-stream.granicus.com shape the ordinary single-video
        # Swagit path already uses without a staleness problem, so this
        # is a real but so-far-unobserved risk, not a known-broken
        # shortcut.
        entry = chunk_plan[chunk_index]
        media_url = entry["media_url"]
        # WO-95: an entry is a window WITHIN a clip now, not necessarily a
        # whole clip, so extraction starts at its own intra-clip offset.
        # .get(..., 0.0) because a plan frozen onto a job before WO-95 has
        # no such key, and every one of its entries is a whole clip.
        start = entry.get("media_start", 0.0)
        duration = entry["duration"]
        meeting_offset = entry["start"]
    else:
        start = chunk_start(chunk_index, chunk_size)
        duration = chunk_duration(chunk_index, chunk_size, total_duration)
        meeting_offset = start

        # Re-resolve fresh rather than trusting the media_url frozen at
        # submit time -- HLS/signed URLs can go stale over a job that
        # sits queued a while or runs long. Falls back to the frozen URL
        # if the re-resolve itself fails (still worth trying the
        # extraction rather than giving up the chunk outright).
        media_url = claim["media_url"]
        try:
            if is_asf_direct_media_url(media_url) or is_granicus_feed_url(source_url):
                # A Granicus feed enclosure (DownloadFile.php) or other
                # .wmv/.asf: stable, so keep the frozen file. source_url
                # may be a Granicus feed address that must not be fetched.
                raise UnsupportedPlatformError("frozen ASF/WMV media_url")
            finder = get_finder(platform)
            result = await finder.resolve(source_url)
            if transcription_media_url(result):
                media_url = transcription_media_url(result)
        except UnsupportedPlatformError:
            pass
        except Exception:
            logger.warning(
                "Fresh re-resolve failed for job %s chunk %s, falling back to the frozen media_url",
                job_id,
                chunk_index,
                exc_info=True,
            )

    # WO-935: the chunk audio is checked against the length asked for, so a
    # valid-but-short chunk fails instead of silently transcribing only what
    # survived -- except a chunk that runs to the END of its media file,
    # whose asked-for length is "what is left of the probed duration" and
    # may legitimately be a little more than the audio holds. Decided by the
    # same helper scripts/transcribe_backlog_locally.py uses.
    is_final_chunk = is_last_window_of_source(chunk_index, total_chunks, chunk_plan)

    # Both halves below can legitimately outlast STALE_CLAIM_AFTER on a
    # slow source -- WO-54's whole-file pull alone gets its own 360s
    # budget -- so the claim is refreshed for as long as this genuinely
    # runs. Wraps extraction AND transcription: either can be the slow
    # one, and a heartbeat covering only the first would be protection
    # exactly where it is not needed.
    async with _keeping_claim_alive(job_id):
        # TemporaryDirectory is a *sync* context manager -- it has no
        # __aenter__, so it cannot join the `async with` above. Nested
        # deliberately rather than combined.
        with tempfile.TemporaryDirectory(prefix="rtr_transcribe_") as tmpdir:
            audio_path = Path(tmpdir) / f"chunk_{chunk_index}.mp3"

            async def _extract(may_be_short: bool) -> tuple[bool, Optional[str]]:
                # A progressive multi-chunk source pays a server-side seek
                # scan per chunk that grows with the offset (see
                # media_probe.extract_full_audio()'s measurements), so the
                # whole meeting's audio is pulled once and every chunk is
                # then a local slice. HLS keeps the per-chunk path, where
                # fetching is already minimal.
                #
                # WO-79: never cache-whole-audio for a chunk_plan job, even
                # if a future clip's media_url weren't HLS -- that cache is
                # keyed only by job_id and assumes every chunk of a job is a
                # different OFFSET into the SAME underlying file. A
                # chunk_plan job's chunks are different CLIPS (different
                # media_url each), so reusing one job-wide cache across them
                # would silently transcribe the wrong clip's audio for every
                # chunk after the first.
                if not chunk_plan and should_cache_whole_audio(media_url, total_chunks):
                    extracted, extraction_error = await _chunk_audio_via_cache(
                        job_id=job_id,
                        media_url=media_url,
                        source_url=source_url,
                        start=start,
                        duration=duration,
                        out_path=audio_path,
                        is_final_chunk=may_be_short,
                    )
                    if extracted:
                        return extracted, extraction_error
                    # Fall back to the per-chunk path rather than failing
                    # the chunk outright (WO-58). The whole-file pull is an
                    # optimisation for sources where seeking is expensive;
                    # on a source where it is NOT -- IQM2, measured
                    # 2026-08-25 -- per-chunk extraction works fine and is
                    # what this gate would otherwise have taken away.
                    # Without this, a file too large to pull inside
                    # _FULL_AUDIO_TIMEOUT_SECONDS turns a job that used to
                    # work into one that fails.
                    logger.info(
                        "Job %s: whole-audio path failed (%s), falling back "
                        "to per-chunk extraction for chunk %s",
                        job_id,
                        extraction_error,
                        chunk_index,
                    )
                return await extract_chunk_audio_splitting_on_timeout(
                    media_url,
                    start=start,
                    duration=duration,
                    source_page_url=source_url,
                    out_path=audio_path,
                    is_final_chunk=may_be_short,
                    # The module-level name, looked up at call time, so a
                    # test that replaces it controls every piece.
                    extract=extract_chunk_audio,
                )

            extracted, extraction_error = await _extract(is_final_chunk)
            # WO-2042: a file that holds less audio than its stated length
            # fails here the same way on every try. When this is the second
            # such failure in a row and nothing after this chunk decodes
            # either, this chunk is the real end: keep what it holds and
            # finish the job.
            source_ended = not extracted and await _source_ends_in_chunk(
                claim=claim,
                job_id=job_id,
                media_url=media_url,
                source_url=source_url,
                after_seconds=start + duration,
                total_duration=total_duration,
                chunk_plan=chunk_plan,
                extraction_error=extraction_error,
            )
            if source_ended:
                extracted, extraction_error = await _extract(True)
                logger.info(
                    "Job %s: the source ends inside chunk %s/%s; finishing with "
                    "what it holds (%s)",
                    job_id,
                    chunk_index + 1,
                    total_chunks,
                    "some audio" if extracted else "no audio",
                )
            if not extracted and not source_ended:
                logger.warning(
                    "Job %s: ffmpeg extraction failed for chunk %s/%s (%s) (will retry on next poll)",
                    job_id,
                    chunk_index + 1,
                    total_chunks,
                    extraction_error,
                )
                failure_result = await crud.report_chunk_result(
                    job_id,
                    success=False,
                    chunk_index=chunk_index,
                    error=extraction_error or "ffmpeg extraction failed",
                )
                await _handle_job_failure_result(job_id, failure_result)
                return True

            # WO-2051: before spending a whole job on a recording with no
            # sound, check. Only on the first chunk, and an ordinary chunk
            # with sound costs one local decode.
            recording_silent = (
                extracted
                and chunk_index == 0
                and await _recording_is_silent(
                    job_id=job_id,
                    media_url=media_url,
                    source_url=source_url,
                    total_duration=total_duration,
                    chunk_plan=chunk_plan,
                    first_chunk_path=audio_path,
                )
            )

            try:
                raw_segments = (
                    await engine.transcribe_chunk(audio_path)
                    if extracted and not recording_silent
                    else []
                )
            except Exception as e:
                logger.exception(
                    "Job %s: transcription failed for chunk %s/%s (will retry on next poll)",
                    job_id,
                    chunk_index + 1,
                    total_chunks,
                )
                failure_result = await crud.report_chunk_result(
                    job_id, success=False, chunk_index=chunk_index, error=str(e)
                )
                await _handle_job_failure_result(job_id, failure_result)
                return True

    # meeting_offset == start for an ordinary fixed-window chunk, and a
    # chunk_plan entry's own cumulative meeting-relative offset for a
    # WO-79 multi-clip chunk (see the branch above) -- shift_segments()
    # itself is unaware of the distinction, same call either way.
    shifted = shift_segments(raw_segments, meeting_offset)
    # Detect a real seam-duplicate against what the previous chunk already
    # persisted -- confirmed live 2026-08-16 (Boulder County, CO, see
    # worker/segment_utils.py's own "Seam-duplication dedup" note and
    # BACKLOG_DONE.md): extract_chunk_audio()'s fast HLS seek can land
    # several real seconds before this chunk's requested start, so its
    # transcript can restate the end of the previous chunk's own segments.
    drop_previous_tail = count_seam_overlap_segments(
        claim.get("partial_segments") or [], shifted
    )
    finished_warnings = None
    is_last_chunk = source_ended or recording_silent or chunk_index + 1 >= total_chunks
    if (
        is_last_chunk
        and not recording_silent
        and not any(
            (s.get("text") or "").strip()
            for s in [*(claim.get("partial_segments") or []), *shifted]
        )
    ):
        # The job ran and found no speech. Say "no sound" only when that is
        # why; music, or a voice filter that is too strict, is not silence.
        async with _keeping_claim_alive(job_id):
            recording_silent = await _recording_is_silent(
                job_id=job_id,
                media_url=media_url,
                source_url=source_url,
                total_duration=total_duration,
                chunk_plan=chunk_plan,
            )
    if is_last_chunk:
        finished_warnings = await _finished_transcript_warnings(
            job_id=job_id,
            previous_segments=claim.get("partial_segments") or [],
            drop_previous_tail=drop_previous_tail,
            shifted=shifted,
            total_duration=total_duration,
            media_url=media_url,
            source_url=source_url,
            chunk_plan=chunk_plan,
        )
    if is_last_chunk:
        # Marks where the finishing write starts, so an out-of-memory kill
        # inside it is told apart from one inside transcription (WO-1996:
        # Render's 30 s memory samples were too coarse to show which).
        logger.info(
            "Job %s: saving the finished transcript (peak memory so far %s MB)",
            job_id,
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
        )
    result = await crud.report_chunk_result(
        job_id,
        success=True,
        shifted_segments=shifted,
        drop_previous_tail=drop_previous_tail,
        finished_transcript_warnings=finished_warnings,
        **({"source_ended": True} if source_ended else {}),
        **({"recording_silent": True} if recording_silent else {}),
    )
    if drop_previous_tail:
        logger.info(
            "Job %s: dropped %s seam-duplicate segment(s) from the previous chunk's tail",
            job_id,
            drop_previous_tail,
        )
    logger.info(
        "Job %s: chunk %s/%s done (%s segments), job status now %s",
        job_id,
        chunk_index + 1,
        total_chunks,
        len(shifted),
        result.get("status"),
    )

    if result.get("status") == "completed":
        logger.info(
            "Job %s completed -> transcript_version %s",
            job_id,
            result.get("transcript_version_id"),
        )
        _clear_job_audio_cache(job_id)
        await _send_completion_email(job_id)
    # A success=True report_chunk_result() call can only ever return
    # "completed" or "in_progress" -- a "failed"/"retry_scheduled" status
    # only comes back from the success=False call sites above, handled by
    # _handle_job_failure_result() there. No branch for it needed here.

    return True


async def _source_ends_in_chunk(
    *,
    claim: dict,
    job_id: int,
    media_url: str,
    source_url: str,
    after_seconds: float,
    total_duration: Optional[float],
    chunk_plan: Optional[list],
    extraction_error: Optional[str],
) -> bool:
    """WO-2042: True when this chunk's failure means the source file simply
    ends here. Needs all three: the error is a short or undecodable chunk
    (coverage_check.is_source_end_failure()), the same chunk already failed
    at least once before (so one network blip cannot end a job early), and
    no audio after this chunk decodes (coverage_check.no_audio_after(),
    reading the job's whole-audio cache when this worker has one). Never
    on the first chunk: a file that decodes nothing is broken. A
    multi-clip plan (WO-79) is left alone: a short clip there is not the
    end of the meeting. Never raises."""
    if chunk_plan or not is_source_end_failure(extraction_error):
        return False
    # Only after an earlier chunk held audio: a file that decodes nothing
    # at all is broken, not short.
    if not claim.get("chunk_index"):
        return False
    if not claim.get("consecutive_chunk_failures"):
        return False
    cached = _job_audio_cache_path(job_id)
    read_url = str(cached) if cached.exists() else media_url
    try:
        return await no_audio_after(
            read_url,
            after_seconds=after_seconds,
            duration_seconds=total_duration,
            source_page_url=source_url,
        )
    except Exception:
        logger.warning(
            "Job %s: source-end check failed, treating it as an ordinary failure",
            job_id,
            exc_info=True,
        )
        return False


async def _recording_is_silent(
    *,
    job_id: int,
    media_url: str,
    source_url: str,
    total_duration: Optional[float],
    chunk_plan: Optional[list],
    first_chunk_path: Optional[Path] = None,
) -> bool:
    """coverage_check.recording_is_silent() for this job, reading the job's
    whole-audio cache when this worker has one (a local file, no network)."""
    cached = _job_audio_cache_path(job_id)
    return await recording_is_silent(
        str(cached) if (not chunk_plan and cached.exists()) else media_url,
        duration_seconds=total_duration,
        source_page_url=source_url,
        chunk_plan=chunk_plan,
        first_chunk_path=first_chunk_path,
    )


async def _finished_transcript_warnings(
    *,
    job_id: int,
    previous_segments: list,
    drop_previous_tail: int,
    shifted: list,
    total_duration: float,
    media_url: str,
    source_url: str,
    chunk_plan: Optional[list],
) -> Optional[list]:
    """Warnings for the whole finished transcript, worked out before the
    LAST chunk is reported, so report_chunk_result() can store them on the
    new version. Today: the own-transcript early-end warning, from the one
    shared check scripts/transcribe_backlog_locally.py also calls
    (coverage_check.own_transcript_early_end_warning()).

    That check may sample 30 seconds of audio near the end, so it runs
    here, under the claim heartbeat, not inside report_chunk_result()'s DB
    session. It reads the job's whole-audio cache when this worker has one
    (a local file, no network), else the same media URL the chunk was cut
    from. Never raises: a failure here must not lose a finished transcript.
    """
    kept = (
        previous_segments[: len(previous_segments) - drop_previous_tail]
        if drop_previous_tail
        else previous_segments
    )
    cached = _job_audio_cache_path(job_id)
    sample_url = str(cached) if (not chunk_plan and cached.exists()) else media_url
    try:
        async with _keeping_claim_alive(job_id):
            warning = await own_transcript_early_end_warning(
                [*kept, *shifted],
                total_duration,
                media_url=sample_url,
                source_page_url=source_url,
                chunk_plan=chunk_plan,
            )
    except Exception:
        logger.warning(
            "Job %s: early-end check failed, finishing without it",
            job_id,
            exc_info=True,
        )
        return None
    if warning:
        logger.info("Job %s: finished transcript stops early: %s", job_id, warning)
        return [warning]
    return None


async def _handle_job_failure_result(job_id: int, result: dict) -> None:
    """Real gap closed 2026-08-19: this is the only place a chunk failure's
    outcome (from either success=False report_chunk_result() call site
    above) was ever inspected -- previously neither call site looked at
    what it got back, so a job reaching "failed" never triggered
    _send_failure_email() at all despite that function existing and being
    tested in isolation (see BACKLOG.md). Now also handles
    "retry_scheduled" (crud.report_chunk_result()'s escalating-backoff
    retry for real user-priority jobs) -- logged, not emailed, since a
    scheduled retry isn't a final outcome yet.
    """
    status = result.get("status")
    if status == "retry_scheduled":
        logger.info(
            "Job %s: chunk failure budget exhausted, scheduled retry #%s for %s",
            job_id,
            result.get("retry_count"),
            result.get("next_retry_at"),
        )
    elif status == "failed":
        logger.info(
            "Job %s gave up for good after %s retr%s",
            job_id,
            result.get("retry_count", 0),
            "y" if result.get("retry_count") == 1 else "ies",
        )
        # Terminal, so nothing will ask for this job's cached audio again.
        # Deliberately NOT cleared on "retry_scheduled" above: that job is
        # coming back, and keeping the cache is exactly what makes the
        # retry cheap.
        _clear_job_audio_cache(job_id)
        await _send_failure_email(job_id)


def _is_self_generated(status: dict) -> bool:
    """True for a job the system queued for itself (PRIORITY_LOW: the idle
    trickle, the batch top-up, scripts/bulk_queue_transcription_backlog.py).

    WO-1979 (2026-11-02): those jobs no longer send the requester-facing
    "ready" / "snag" emails. They all went to one address (Ryan's), and in
    October 2026 they used up the Resend account's 3,000-a-month quota and
    hit its 100-a-day cap, which also blocks real visitors' emails. The
    daily worker report now lists every finished and failed job instead,
    and since 2026-12-11 the admin failure alert is skipped too (only a
    visitor's job alerts at once).

    A missing priority counts as a visitor's job, so the safe default is
    to keep sending.
    """
    return status.get("priority", crud.PRIORITY_MEDIUM) < crud.PRIORITY_MEDIUM


async def _send_completion_email(job_id: int) -> None:
    status = await crud.get_transcription_job_status(job_id)
    if status is None or not status.get("meeting_page_slug"):
        return
    if _is_self_generated(status):
        logger.info(
            "Job %s: self-generated job, no completion email "
            "(listed in the daily worker report)",
            job_id,
        )
        return

    excerpt = ""
    page = await crud.get_page_by_slug(status["meeting_page_slug"])
    if page:
        version = next(
            (
                v
                for v in page["versions"]
                if v["id"] == status.get("transcript_version_id")
            ),
            None,
        )
        if version:
            excerpt = " ".join(s["text"] for s in version["segments"])[
                :EMAIL_EXCERPT_CHARS
            ]

    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    page_url = f"{base}/m/{status['meeting_page_slug']}"
    sent = await email_utils.send_completion_email(
        status["requester_email"],
        meeting_title=status.get("meeting_page_title") or "your meeting",
        excerpt=excerpt,
        page_url=page_url,
    )
    logger.info(
        "Job %s: completion email to Resend %s",
        job_id,
        "accepted" if sent else "FAILED (see prior log line)",
    )


async def _send_failure_email(job_id: int) -> None:
    # Mirrors _send_completion_email()'s shape exactly -- same status
    # lookup, same "no resolvable meeting page, nothing to email" bail-out
    # (shouldn't happen in practice: a job always belongs to an existing
    # MeetingPage, but matches the defensive style already used above).
    # Since WO-1979 a self-generated job skips the branded requester
    # email below, and since 2026-12-11 the admin alert too: the daily
    # worker report lists it (see _is_self_generated()).
    status = await crud.get_transcription_job_status(job_id)
    if status is None or not status.get("meeting_page_slug"):
        return

    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    page_url = f"{base}/m/{status['meeting_page_slug']}"
    # A terminally-failed job now publishes the chunks it did finish
    # (crud._publish_partial_transcript()), so `transcript_version_id`
    # being set on a *failed* job means there is real transcript waiting
    # on the page. That flips the email from "we couldn't do it" to
    # "here's what we got", which is the whole point of publishing the
    # partial in the first place.
    partial_coverage = None
    if status.get("transcript_version_id") and status.get("transcribed_seconds"):
        partial_coverage = crud._duration_words(status["transcribed_seconds"])
    # WO-1979: a self-generated job skips the branded requester email (it
    # only ever reached Ryan, with a CC, as a second copy of the admin
    # alert below).
    if _is_self_generated(status):
        logger.info("Job %s: self-generated job, no requester failure email", job_id)
    else:
        sent = await email_utils.send_transcription_failed_email(
            status["requester_email"],
            meeting_title=status.get("meeting_page_title") or "your meeting",
            page_url=page_url,
            partial_coverage=partial_coverage,
        )
        logger.info(
            "Job %s: failure email to Resend %s",
            job_id,
            "accepted" if sent else "FAILED (see prior log line)",
        )

    # WO-1979 follow-up (2026-12-11): a self-generated job's failure is no
    # longer emailed one at a time either. These alerts were 28 of the
    # last 140 Resend emails (about 2 a day, all to Ryan), and every one of
    # them is already in the worker daily report's failure section
    # (crud.list_recent_transcription_failures(), which lists every failed
    # job whatever path it took). A visitor's job still alerts at once.
    if _is_self_generated(status):
        logger.info(
            "Job %s: self-generated job, no admin failure alert "
            "(listed in the daily worker report)",
            job_id,
        )
        return

    # Separate operator-facing alert with the real diagnostics (job id,
    # source URL, requester, chunk progress, retry history) the branded
    # requester-facing email above deliberately doesn't carry -- real gap
    # flagged 2026-08-19 after job 256 (Redwood City, CA) failed with no
    # one noticing until asked directly. See BACKLOG.md.
    admin_sent = await email_utils.send_admin_job_failure_alert(
        job_id=job_id,
        requester_email=status["requester_email"],
        meeting_title=status.get("meeting_page_title") or "(untitled)",
        page_url=page_url,
        source_url=status.get("source_url"),
        chunks_completed=status.get("chunks_completed"),
        total_chunks=status.get("total_chunks"),
        retry_count=status.get("retry_count", 0),
        error_message=status.get("error_message"),
        failure_history=status.get("failure_history") or [],
        created_at=status.get("created_at"),
    )
    logger.info(
        "Job %s: admin failure alert to Resend %s",
        job_id,
        "accepted" if admin_sent else "FAILED or not configured (see prior log line)",
    )


async def run_forever() -> None:
    register_all_finders()
    # A crash or redeploy mid-job leaves cached audio nothing will ever
    # ask for again, and Render's ephemeral disk is not large.
    _reset_audio_cache_root()
    logger.info("Loading transcription model (this can take a while on first run)...")
    engine = build_default_engine()
    logger.info("Model loaded. Entering poll loop.")

    empty_polls = 0
    last_auto_check = 0.0
    last_bulk_topup_check = 0.0
    last_hub_slug_freeze = 0.0
    while True:
        try:
            processed = await process_next_chunk(engine)
        except Exception:
            logger.exception("Unhandled error in worker loop iteration.")
            processed = False

        if processed:
            empty_polls = 0
        else:
            empty_polls += 1
            if empty_polls % EMPTY_POLL_HEARTBEAT_EVERY == 0:
                logger.info(
                    "Still polling, nothing queued (checked %s times since last job).",
                    empty_polls,
                )

            # process_next_chunk() returning False means *this* worker's
            # own claim_next_chunk() call found nothing claimable right
            # now -- with a second worker process now possible (see
            # render.yaml's rtr-transcription-worker-2), that's no longer
            # proof the queue is globally empty, just that nothing was
            # available to this process at this instant (the other worker
            # could be mid-claim on the last row, or claim something a
            # moment later). claim_next_chunk()'s SKIP LOCKED already makes
            # an auto-generation check firing here harmless even if that
            # happens -- create_transcription_job() only ever adds a job,
            # it never steps on one already in flight. Gated separately by
            # AUTO_GENERATION_CHECK_INTERVAL_SECONDS so this doesn't run on
            # every single empty poll.
            now = time.monotonic()
            if now - last_auto_check >= AUTO_GENERATION_CHECK_INTERVAL_SECONDS:
                last_auto_check = now
                try:
                    if await maybe_generate_auto_job():
                        empty_polls = 0
                except Exception:
                    logger.exception("Unhandled error in auto-generation check.")

            # WO-1148: separate, much longer cadence -- see
            # maybe_generate_batch_auto_jobs()'s own docstring. Runs
            # independently of the single-candidate check above (not
            # instead of it): this only fires on rtr-transcription-worker
            # (BULK_TOPUP_ENABLED), the single-candidate check still runs
            # on both, and either one finding real work resets empty_polls.
            if now - last_bulk_topup_check >= BULK_TOPUP_CHECK_INTERVAL_SECONDS:
                last_bulk_topup_check = now
                try:
                    if await maybe_generate_batch_auto_jobs():
                        empty_polls = 0
                except Exception:
                    logger.exception("Unhandled error in batch top-up check.")

            # Hub-slug freeze sweep: a cheap DB-only pass, so it does not
            # reset empty_polls (it is not transcription work).
            if now - last_hub_slug_freeze >= HUB_SLUG_FREEZE_CHECK_INTERVAL_SECONDS:
                last_hub_slug_freeze = now
                try:
                    await maybe_freeze_hub_slugs()
                except Exception:
                    logger.exception("Unhandled error in hub slug freeze sweep.")

        await asyncio.sleep(
            POLL_INTERVAL_SECONDS if processed else EMPTY_POLL_BACKOFF_SECONDS
        )


if __name__ == "__main__":
    asyncio.run(run_forever())

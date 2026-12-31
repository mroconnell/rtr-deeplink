"""Feeds the worker's auto-transcription idle-time mechanism
(worker/main.py's maybe_generate_auto_job(), see BACKLOG_DONE.md's
2026-08-09 "auto-idle-time transcription job generation" entry) a fixed
batch of "tier 3" pages per run -- same pattern as
feed_granicus_auto_transcription.py, for a different platform mix.

Why this needed a NEW script rather than reusing feed_granicus_
auto_transcription.py's bulk_ingest.py call directly: that script's real
(non-dry-run) ingest still goes through bulk_ingest.py's own client-side
gate (`segments or agenda_items or agenda_link`), which Granicus pages
pass because they carry real agenda_items (AgendaViewer.php chapter
markers) even with zero transcript. This queue's pages -- confirmed live
2026-08-16 to have a real video_url but zero segments AND zero
agenda_items AND no agenda_link -- would be silently skipped by that same
gate and never become a real MeetingPage for the worker to find.

/internal/ingest itself (archive/main.py) has no such requirement --
confirmed reading its source: it's `crud.ingest_resolution(payload, ...)`
unconditionally once the auth token checks out. The segments-or-agenda
gate is a courtesy check bulk_ingest.py/app/main.py's /api/resolve choose
to apply themselves, not something the server enforces. So this script
resolves each URL and pushes it directly (mirroring bulk_ingest.py's own
_ingest() POST shape) whenever a real video_url comes back, regardless of
transcript/agenda content -- exactly the "video present, no transcript"
state find_auto_transcription_candidate() (archive/db/crud.py) is built
to find. worker/main.py's own feasibility check re-resolves live at
pickup time anyway (get_finder(platform) + finder.resolve()), so a stale
or now-broken candidate here just fails cleanly there, the same way a
Granicus queue entry would.

Run via GitHub Actions (.github/workflows/feed-tier3-transcription.yml)
every 6 hours, cron-offset from feed-granicus-transcription.yml's ":13"
so the two don't land in the same minute (same reasoning as daily-report.
yml / send-search-alerts.yml's offset).

**Batch size lowered 48 -> 12 again, 2026-08-22 -- the 48 was sized
from a throughput figure production never actually reached.** The
2026-08-21 raise (see BACKLOG_DONE.md's "Tier-3 feed rate raised to
match real two-worker throughput") derived 192/day from "each worker
~5x realtime on a real completed 900s chunk, ~10x combined", implying
roughly 200 meetings/day. Measured the next day, real output was **35
completed jobs in 24h** (/internal/transcription-queue-stats) -- about
6x under the estimate. Against that, this script at 48/6h plus
feed_granicus_auto_transcription.py's 12/6h pushed ~240 URLs/day, ~210
of which became live pages at this queue's ~88% feasibility rate, so the
site gained transcript-less pages at roughly +150/day (781 of 2,403
archived pages had no good transcript; 478 of 1,577 jurisdictions had
none at all).

**The shortfall is idle workers, not slow ones -- check this before
ever re-raising the rate.** `active_jobs` was **1** against
bulk_queue_transcription_backlog.py's cap of 15 when this was measured.
The hourly top-up workflow that is supposed to keep both workers fed had
created **zero jobs for at least 25 hours**: five runs sampled between
2026-08-21T18:59Z and 2026-08-22T19:39Z each logged "0 created, 8
skipped (of 8 candidates)", and in every run all 8 candidates were
`archive-stream.granicus.com` HLS URLs failing with "ffprobe couldn't
read the media" -- the already-root-caused Granicus origin 504 (see
BACKLOG.md's "Some old/archived Granicus clips' `chunklist.m3u8`
genuinely times out at Granicus's own origin"). The 35 jobs/day were
coming entirely from worker/main.py's own idle-time
maybe_generate_auto_job() trickle. So feeding faster could not have
helped: the constraint sits at job *creation*, downstream of this
script.

Worth stating plainly because it is the tempting wrong answer: the
ffmpeg-timeout retry rate is **not** the explanation. It is real (106
timeout failures across 18 jobs in two days,
/internal/transcription-failure-analysis?days=2) but small as a
throughput tax -- 106 x 120s is ~3.5 hours against ~96 worker-hours
available over the same window, ~4%, consistent with the existing
finding that timeouts account for only 2 of 218 terminal job failures.

12/6h (48/day) restores the pre-2026-08-21 rate. It does not close the
gap on its own -- the Granicus feed contributes another 48/day against
~55-60/day of real output (35 cloud + 15-25 local Whisper) -- see
BACKLOG.md's entry under "Transcription queue & workers" for the
remaining dials and for the top-up-driver bug that deserves the effort
first. Per-request pacing is unchanged either way
(REQUEST_DELAY_SECONDS), and this queue still spans many distinct
government-site domains, so batch size was never a single-domain
hammering question.
"""

import asyncio
import csv
import os
import shutil
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Tuple
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import certifi  # noqa: E402

# Must run before `import aiohttp` -- see scripts/transcribe_backlog_
# locally.py's own longer comment on this same fix (confirmed live
# 2026-08-21: a fresh Homebrew-Python venv has an empty default SSL trust
# store, and aiohttp caches its default SSLContext at import time, not
# lazily on first connection). Real incident: without this, every URL in a
# real run failed with SSLCertVerificationError, and since this script
# advances (consumes) the queue file regardless of per-URL outcome, that
# batch was silently dropped from the queue without ever reaching Archive
# -- recovered by hand from git history afterward. Don't remove this.
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import aiohttp  # noqa: E402

from app.platforms import register_all_finders  # noqa: E402
from app.platforms.base import (
    detect_platform,
    get_finder,
    UnsupportedPlatformError,
    CalendarPageError,
)  # noqa: E402
from app.platforms.queue_probe import (  # noqa: E402
    BARE_VIDEO_LINK_PLATFORMS,
    DEFAULT_SIDECAR_PATH,
    DRIVE_RETRY_MARKER,
    append_probe_row,
    apply_queue_metadata,
    has_owner,
    parse_queue_entry,
    parse_queue_line,
    probe_from_known_duration,
    web_source_url,
    probe_queue_entry,
)
from app.platforms.direct_file import (  # noqa: E402
    DRIVE_NOT_FOUND_WARNING,
    is_drive_file_url,
)
from app.platforms.failure_labels import (  # noqa: E402
    NOT_POSTED,
    TOO_SLOW,
    TRY_LATER,
    UNKNOWN,
    VIDEO_GONE,
    label_of,
    retry_wait,
    tries_used_up,
)
from app.platforms.media_probe import transcription_media_url  # noqa: E402
from app.utils.url_normalize import normalize_url  # noqa: E402
from scripts.bulk_ingest import (  # noqa: E402
    _base_url,
    _headers,
    _ingest,
    REQUEST_DELAY_SECONDS,
)

QUEUE_FILE = REPO_ROOT / "scripts" / "tier3_auto_transcription_queue.txt"
# Raised 12 -> 40 on 2026-12-16 (Ryan). Both Render workers were idle
# about 90% of the time: the Dec 16 daily report counted 113 chunks in
# 17 hours, and the Granicus feed's queue is empty. GitHub ran this
# workflow about once a day, not every 6 hours, and since 2026-12-12
# 57 of the 72 lines it took were Google Drive files it cannot read
# ("drive-not-served", kept and moved to the back). At 12 a run the
# queue (310 lines) barely moved. Job creation is not the limit this
# time: worker 1's idle check makes up to 288 jobs a day.
#
# Raised 40 -> 80 on 2026-12-30 (Ryan: "fewer jobs at greater depth").
# The workflow asks for a run every 6 hours and GitHub starts about two
# a day (Dec 25-29: 2, 3, 3, 2, 2 runs). The Dec 29 11:17 PM PT run
# took 40 lines in 10.5 minutes with no rejects, so 80 lines is about
# 20 minutes. This only makes pages sooner. Transcripts are still set
# by the Render worker, about 30 jobs a day that week.
BATCH_SIZE = 80

# WO-1073: the platforms a queue line's second (source_url override)
# field was actually designed for -- a QUEUED url that is itself a bare
# video link with no meeting-page structure of its own, discovered via a
# different real page (see BACKLOG_DONE.md's 2026-08-29 entry).
# `_push_if_has_video()` only applies the override when `detect_platform
# (url)` is one of these; see that function's own WO-1073 comment for
# why applying it to a real meeting-page platform (CivicClerk, CivicWeb,
# Granicus, ...) is the bug this closes.
_BARE_VIDEO_LINK_PLATFORMS = BARE_VIDEO_LINK_PLATFORMS  # WO-1176: shared

# WO-1143: a `reject-dead` probe result whose real cause is "GitHub
# Actions' runner IPs can't reach this," not "this meeting is dead" --
# `queue_probe.py` has no way to know that, so it reports the same
# `reject-dead` verdict either way. Measured live from
# `tier3_auto_transcription_queue_feed_log.csv` (2026-09-22 to 09-27):
# every one of these had a real, playable meeting behind it.
#
# `probe.probe_method` is checked alongside the literal "403" so this
# never matches an unrelated 403 buried in a different kind of message
# (e.g. a resolve-time HTTP error) -- only the three shapes
# `queue_probe._probe_hls()`/`_probe_direct_file()` actually produce for
# a plain access-denied response: "HLS master/variant playlist returned
# HTTP 403" and "HEAD/ranged-GET on the media file returned HTTP 403".
# Granicus, Cablecast and Swagit all 403 GitHub's IP ranges even with the
# correct Referer/User-Agent this probe already sends (the same headers
# that work fine from an office connection) -- proven live 2026-09-27 on
# a real dropped line, evansville.granicus.com/MediaPlayer.php?view_id=
# 1&clip_id=8744 (10,109s, hls-master+variant, from an office Mac; HTTP
# 403 to the same URL, same headers, from this GitHub Actions runner).
# A 404/DNS-failure/timeout/zero-segments verdict is left alone -- those
# are real signs of a dead recording, not a blocked runner, and keep
# today's behavior (dropped as a genuine reject-dead).
_GITHUB_BLOCKABLE_403_PROBE_METHODS = frozenset(
    {"hls-master+variant", "head+ffprobe", "ranged-get+ffprobe"}
)


def blocked_from_github_reason(probe) -> Optional[str]:
    """None, or a short tag naming why a `reject-dead` probe result is
    plausibly "not reachable from this GitHub Actions runner" rather than
    a genuinely dead meeting -- WO-1143, same bug family as WO-1064's
    YouTube fix (`BACKLOG_DONE.md`), for a different pair of causes:

    - "youtube-bot-wall": yt-dlp's own message carries YouTube's literal
      "Sign in to confirm you're not a bot" text. In the normal case
      `main()` installs `youtube_fetch_guard` before any line runs, so a
      real attempt to reach YouTube is refused before it leaves this
      machine and `needed_youtube()` (keyed off the guard's own REFUSED
      count, not this text) already catches it -- this check is a second,
      independent net for the same outcome should a YouTube request ever
      reach the network anyway (guard not installed, or a code path that
      doesn't go through `socket.getaddrinfo`/aiohttp's resolver).
    - "hls-403": see `_GITHUB_BLOCKABLE_403_PROBE_METHODS` above.
    """
    if probe.verdict != "reject-dead" or not probe.reason:
        return None
    reason = probe.reason.lower()
    if "sign in to confirm" in reason:
        return "youtube-bot-wall"
    if "403" in reason and probe.probe_method in _GITHUB_BLOCKABLE_403_PROBE_METHODS:
        return "hls-403"
    return None


# WO-2090: the tag for a meeting page (not its media file) answering 403.
PAGE_403_TAG = "page-403"


def retry_later_reason(probe) -> Optional[str]:
    """WO-1993: None, or a short tag naming why a `reject-dead` probe is a
    host that refused for now, not a dead meeting. Today only Google Drive
    (`queue_probe.DRIVE_RETRY_MARKER`): on 2026-12-11 the direct drip logged
    53 readable Drive files as dead in one morning."""
    if probe.verdict != "reject-dead" or not probe.reason:
        return None
    if probe.reason.startswith(DRIVE_RETRY_MARKER):
        return "drive-not-served"
    return None


# 2026-12-17: the title of the page Drive serves in place of a large file.
# From 2026-12-12 to 12-16 the GitHub feed and the Mac both got this page on
# 55 of 77 Drive lines, even after pressing its "Download anyway" form
# (queue_probe._check_drive_media()). The same files were served as
# video/mp4 to a cloud container on 2026-12-17 (one: 1,185,569,300 bytes,
# 3,806 s), and the Render workers read Drive files for jobs 14281 and
# 14378. So the page refuses this runner, not the file. Ryan, 2026-12-17:
# get these meetings transcribed; pressing "Download anyway" is fine for
# Drive links we found ourselves. A line that only hit this page is now
# ingested, and the Render worker's own probe at pickup decides whether it
# can be read. Any other Drive page (a quota or sign-in page) still waits.
DRIVE_SCAN_WARNING_TITLE = "Virus scan warning"


def drive_scan_warning_only(probe) -> bool:
    """True when a Drive probe failed only because Drive served its
    virus-scan warning page. See DRIVE_SCAN_WARNING_TITLE."""
    if retry_later_reason(probe) != "drive-not-served":
        return False
    return DRIVE_SCAN_WARNING_TITLE in (probe.reason or "")


# WO-937: a durable per-line record of _push_if_has_video()'s own
# [OK]/[SKIP]/[FAIL]/[NO-OWNER] result (also [YOUTUBE], WO-1064, and
# [NOT-REACHABLE-FROM-GITHUB], WO-1143 -- both applied by main(), never
# returned by _push_if_has_video() itself) -- before this, the only place a
# result lived was stdout, so once a line is popped off QUEUE_FILE (which
# advances "regardless of individual outcomes," see main()'s own comment),
# its fate only survived in that one day's GitHub Actions run transcript.
# Real gap raised directly by Ryan, 2026-09-09, mid-run on the
# 2,404-candidate batch -- every other batch ingest script here
# (nationwide_*_ingest.py, wo130_county_ingest.py,
# wo134_confirmed_hits_ingest.py) already writes a resumable per-row CSV
# log; this was the one that didn't. Append-only, same shape as the probe
# sidecar CSV (DEFAULT_SIDECAR_PATH) -- and, like that file, the
# .github/workflows/feed-tier3-transcription.yml workflow's own commit
# step must `git add` this path too or every run's rows are discarded
# with the ephemeral runner (WO-254's own real incident, for the probe
# sidecar CSV, before that workflow fix).
FEED_LOG_CSV = REPO_ROOT / "scripts" / "tier3_auto_transcription_queue_feed_log.csv"
FEED_LOG_HEADER = ["timestamp", "url", "tag", "detail"]


def _append_feed_log_row(url: str, result: str) -> None:
    """`result` is `_push_if_has_video()`'s own `"[TAG] rest of message"`
    string -- split into a `tag` column (OK/SKIP/FAIL/NO-OWNER) and a
    `detail` column so a later reader can filter/count by outcome without
    parsing free text."""
    tag = "UNKNOWN"
    detail = result
    if result.startswith("[") and "]" in result:
        end = result.index("]")
        tag = result[1:end]
        detail = result[end + 1 :].strip()
    is_new = not FEED_LOG_CSV.exists()
    FEED_LOG_CSV.parent.mkdir(parents=True, exist_ok=True)
    with FEED_LOG_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(FEED_LOG_HEADER)
        writer.writerow(
            [datetime.now(timezone.utc).isoformat(timespec="seconds"), url, tag, detail]
        )


def _parse_queue_line(line: str) -> Tuple[str, Optional[str], Optional[str]]:
    """A queue line is a bare URL, `URL<TAB>SOURCE_URL` when the queued
    URL is itself a bare video link discovered via a *different* page
    (see BACKLOG_DONE.md's tier3 source_url-override entry), or, as of
    WO-1016, `URL<TAB>SOURCE_URL<TAB>GOV_ID` when the sweep that queued
    this line already knew the government. The second field, when
    present, overrides what gets recorded as the meeting's source_url --
    otherwise a bare YouTube/Vimeo link would be ingested under its own
    URL as source_url, the exact bug already fixed for direct ingests (a
    reader's "View original source" link should point at the government
    page the video was found on, not the video host). The third field, a
    gov_id, is handled by `_push_if_has_video()`'s own precedence rule
    against `has_owner()`'s pin -- see that function's docstring. WO-1176
    added optional 4th-6th columns (title, date, meeting body), read with
    `queue_probe.parse_queue_entry()` (what `main()` uses); this wrapper
    keeps returning only the first three.

    This is now a thin wrapper over `app.platforms.queue_probe.
    parse_queue_line()` (WO-1016) -- kept as a module-level name here,
    rather than inlined at every call site, because `scripts/youtube_
    drip.py` and `scripts/probe_tier3_queue.py` already import this exact
    name (`from scripts.feed_tier3_auto_transcription import
    _parse_queue_line`); moving the real parsing logic into queue_probe.py
    (already the shared home for queue-line decisions via
    `finish_candidate()`) means every reader tolerates a 3rd field
    identically instead of drifting. Was a 2-tuple (url, source_url)
    before WO-1016; every existing caller was updated in the same change
    to unpack the new 3rd `gov_id` element (see BACKLOG_DONE.md's
    WO-1016 entry for the full list)."""
    return parse_queue_line(line)


async def _push_if_has_video(
    session: aiohttp.ClientSession,
    url: str,
    source_url_override: Optional[str] = None,
    line_gov_id: Optional[str] = None,
    *,
    probe_sidecar_path: Path = DEFAULT_SIDECAR_PATH,
    queue_title: Optional[str] = None,
    queue_date: Optional[str] = None,
    queue_meeting_body: Optional[str] = None,
) -> str:
    """`probe_sidecar_path` defaults to the tracked CSV (this script's own
    GitHub Actions run and every other caller). WO-248: the always-on
    YouTube drip (scripts/youtube_drip.py) passes its own LOCAL, gitignored
    buffer here instead -- appending to the tracked file hundreds of times
    a day, hours apart from the one daily commit, is what produced a merge
    conflict on every `git pull` on the drip Mac. The drip's daily
    `advance` step folds that local buffer into the tracked file once,
    right before the commit, the same shape as the queue file itself."""
    try:
        platform = detect_platform(url)
        finder = get_finder(platform)
    except UnsupportedPlatformError:
        return f"[SKIP] unsupported platform: {url}"

    try:
        result = await finder.resolve(url)
    except CalendarPageError as e:
        return f"[SKIP] calendar page, not a single meeting: {url} ({e})"
    except Exception as e:
        if is_drive_file_url(url):
            # WO-2000: see the no-video case just below.
            return (
                f"[RETRY-LATER] drive-not-served: {DRIVE_RETRY_MARKER} "
                f"(resolve raised: {e}) ({url})"
            )
        if getattr(e, "status", None) == 403:
            # WO-2090: the meeting PAGE refused this runner. eScribe served 21
            # pages to the 2026-12-30 run and refused 4 of the same three
            # cities' pages (HTTP 403) ten hours later; those 4 were dropped.
            return f"[NOT-REACHABLE-FROM-GITHUB] {PAGE_403_TAG}: {e} ({url})"
        return f"[SKIP] resolve raised: {url} ({e})"

    # WO-1045: a server-only stream (ChampDS VOD2) is transcribable too.
    media_url = transcription_media_url(result)
    if not media_url:
        if is_drive_file_url(url):
            # WO-2000: a Drive link resolves to no video when Drive answers
            # the resolver's HEAD with a page (its virus-scan warning)
            # instead of the file: the same "refused for now" the probe
            # below reports as RETRY-LATER (WO-1993). From 2026-12-11 to
            # 12-14 the direct drip dropped 7 Drive lines this way, each
            # after hours of RETRY-LATER turns on the same file. The drip
            # parks a line that keeps coming back here, so a deleted file
            # is not retried forever.
            warnings = "; ".join(getattr(result, "video_warnings", None) or [])
            if DRIVE_NOT_FOUND_WARNING in warnings:
                # WO-2043: a 404 is a deleted or unshared file, not a refusal.
                return f"[SKIP] no video found on re-resolve: {warnings} ({url})"
            return (
                f"[RETRY-LATER] drive-not-served: {DRIVE_RETRY_MARKER} "
                f"(no video on re-resolve: {warnings}) ({url})"
            )
        return f"[SKIP] no video found on re-resolve: {url}"

    # WO-1991 (Ryan, 2026-12-10): a transcript that came with the resolve is
    # proof the video plays, so there is no length check and no second lookup.
    length_probe = None
    if not result.segments:
        # WO-144: probe the resolved video before it becomes a real Archive
        # page -- the worker's own claim-time duration gate
        # (worker/main.py's probe_duration()/is_plausible_meeting_duration())
        # still runs later as a second, independent check, but only a probe
        # here stops a dead link or an implausibly short clip from becoming a
        # page at all. Same sidecar CSV scripts/probe_tier3_queue.py writes
        # to, so a row from either path tells the same story.
        if result.video_format == "youtube" and result.video_duration_seconds:
            # WO-1991: the resolve already read the length.
            length_probe = probe_from_known_duration(
                url, platform, result.video_duration_seconds, result.date
            )
        probe = length_probe or await probe_queue_entry(
            url,
            video_url=media_url,
            source_page_url=result.source_url,
            platform=platform,
            # WO-937: without this, a direct-file candidate whose URL itself
            # carries no recognized extension (a ChampDS DOWNLOAD-MEDIA
            # redirect, a CivicPlus DocumentCenter link) lost the one signal
            # probe_queue_entry()'s dispatch needs once this caller already
            # has `result` in hand -- the resolve-from-scratch path (when a
            # caller passes no video_url at all) already carried this
            # through correctly; only a caller passing video_url= separately
            # could drop it. Confirmed live via this same gap in
            # wo169_probe_rejected_rerun.py's own _real_probe_hook() (see
            # BACKLOG.md's matching entry) -- this is the same class of bug
            # in a second caller, not a new one.
            video_format=result.video_format,
        )
        append_probe_row(probe_sidecar_path, probe)
        # WO-1143: don't drop a line whose probe only failed because THIS
        # RUNNER can't reach it -- see blocked_from_github_reason()'s own
        # docstring. main() reads this tag to decide where the line goes
        # (the drip Mac for a YouTube-shaped block, back into the queue for
        # an HLS 403) instead of the ordinary "reject- -> dropped" path below.
        github_block = blocked_from_github_reason(probe)
        if github_block:
            return f"[NOT-REACHABLE-FROM-GITHUB] {github_block}: {probe.reason} ({url})"
        retry_tag = retry_later_reason(probe)
        scan_warning_only = drive_scan_warning_only(probe)
        if retry_tag and not scan_warning_only:
            return f"[RETRY-LATER] {retry_tag}: {probe.reason} ({url})"
        if probe.verdict.startswith("reject-") and not scan_warning_only:
            return f"[SKIP] {probe.verdict}: {probe.reason} ({url})"
        if is_drive_file_url(url) and probe.verdict in ("accept", "flag-long"):
            # Drive serves a large file to the first read and its warning
            # page to a second read moments later (2026-12-18 02:49, run
            # 50212094546: 18 of 18 Drive lines accepted here, then refused
            # by _ingest()'s repeat probe). This probe already read the same
            # file, so hand its verdict on instead of asking Drive twice.
            length_probe = probe
        if scan_warning_only:
            # _ingest() would probe the file again from this same runner and
            # get the same warning page (seen live 2026-12-17 20:45, run
            # 50152126365: 34 of 34 Drive lines). Hand it a verdict instead,
            # so the only real read of the file happens on Render.
            length_probe = replace(
                probe,
                verdict="accept",
                reason=(
                    f"{DRIVE_SCAN_WARNING_TITLE} page only; Render reads the "
                    f"file at job pickup ({probe.reason})"
                ),
            )

    # WO-1073: the override exists for exactly one shape -- the QUEUED
    # url itself being a bare video link (YouTube/Vimeo/a direct file, no
    # meeting-page structure of its own) discovered via a DIFFERENT real
    # page, so that different page's URL should be recorded as source_url
    # instead of the video host (see BACKLOG_DONE.md's 2026-08-29 "tier3
    # source_url override" entry). It must NOT be applied when the queued
    # url is ITSELF a real meeting page on a platform that can be
    # re-resolved on its own (a CivicClerk event, a Diligent/CivicWeb
    # MeetingInformation page, a Granicus clip, ...) -- overwriting
    # `source_url` there discards the one URL this page's own platform
    # adapter can actually re-resolve later (worker/main.py's idle-time
    # auto-generation, this script's own future re-runs), leaving the page
    # to fail every re-resolve forever (see app/platforms/reresolve.py's
    # Mary Esther, FL writeup -- confirmed live 2026-09-25, that exact
    # root cause: a queue line paired a real CivicClerk event URL with a
    # bare-portal-root override, and this function applied it
    # unconditionally).
    override_note = ""
    source_url_override = web_source_url(source_url_override)
    if source_url_override:
        if platform in _BARE_VIDEO_LINK_PLATFORMS:
            result.source_url = source_url_override
        else:
            override_note = (
                f" [override ignored: queued URL is itself a {platform!r} "
                f"meeting page, not a bare video link -- keeping it as "
                f"source_url instead of {source_url_override!r}]"
            )

    # WO-346: refuse to advance a line whose source_url has no owner --
    # a MULTI_GOV_HOSTS host (youtube.com, vimeo.com, ...) with no
    # tenant_overrides.csv pin matching THIS page ingests as
    # rtr:unknown:{host} (no hub link, no identity), exactly the gap the
    # tier-3 queue ownership audit found sitting unrecorded across 478 of
    # 3,012 queue+deferred lines. Checked on the FINAL source_url (after
    # source_url_override above), since that's what
    # archive/db/crud.py::_resolve_page_government() actually parses the
    # tenant host from. This line is put BACK into the queue (not
    # dropped) so it can still ingest once a pin exists -- see main()'s
    # own handling of a [NO-OWNER] result below.
    #
    # WO-1176: a line that carries its OWN gov_id counts as owned -- the
    # sweep that queued it already named the government, which is exactly
    # what a shared host (drive.google.com, ...) lacks. The disagreement
    # check against a tenant_overrides.csv pin below still applies.
    owned, owner_gov_id, reason = has_owner(result.source_url)
    if not owned and not line_gov_id:
        return f"[NO-OWNER] {reason} ({url})"

    # WO-1016: a queue line can now carry its OWN gov_id (a research
    # sweep that already knew the government, filed as the line's 3rd
    # tab field -- see _parse_queue_line()'s own docstring), separate
    # from `owner_gov_id` above (a tenant_overrides.csv pin has_owner()
    # found on a SHARED host). The line's gov_id wins when both exist and
    # agree -- it's the more specific, per-sweep fact. When both exist
    # and DISAGREE, don't guess which one is right (CLAUDE.md's "reports
    # report, they never guess" standard applies just as much to a
    # feeder's own ingest decision as to a written report) -- skip this
    # line with a clear reason instead of ingesting under either gov_id.
    # A line with no gov_id of its own keeps today's behavior unchanged
    # (owner_gov_id, or None on a single-tenant host).
    final_gov_id = owner_gov_id
    if line_gov_id:
        if owner_gov_id and owner_gov_id != line_gov_id:
            return (
                f"[SKIP] gov_id disagreement: queue line says {line_gov_id}, "
                f"tenant_overrides.csv pin says {owner_gov_id} -- not "
                f"ingesting under either without a human check ({url})"
            )
        final_gov_id = line_gov_id

    normalized = normalize_url(url)
    try:
        # already_probed=True: the probe just above ran on this exact
        # video_url. WO-156's gate in bulk_ingest._ingest() only honors
        # that flag when the payload also carries real segments, though
        # -- this queue's payloads never do (tier-3 is video-only by
        # definition), so this still re-probes there today. That's
        # deliberate (see _ingest()'s own docstring): a video-only
        # payload is exactly WO-149's Boardroom-clip shape, so the final
        # gate never skips on an upstream caller's say-so for that shape
        # alone. Passed anyway so the call site is honest about what
        # already happened, and so nothing changes here if segments ever
        # do show up on a future tier-3 payload.
        #
        # gov_id (WO-346, extended WO-1016): send whichever gov_id this
        # line resolved to above (`final_gov_id` -- the line's own gov_id
        # when it had one, else has_owner()'s tenant_overrides.csv pin) --
        # CLAUDE.md's "send the government's id in every ingest payload"
        # rule, so this page keys correctly the moment it ingests even if
        # the Archive service's own deployed copy of tenant_overrides.csv
        # hasn't picked up this WO's new pins yet. None for a
        # single-tenant host with no line gov_id either (has_owner()
        # doesn't run the full ladder to derive one) -- the Archive's own
        # server-side resolve still handles that case fine. _ingest()
        # itself has no gov_id parameter (see bulk_ingest.py's
        # process_one(), the pattern this follows) -- it rides in the
        # payload dict instead.
        payload = result.model_dump()
        if final_gov_id:
            payload["gov_id"] = final_gov_id
        # WO-1176: a bare file link's resolver returns no title/date/body;
        # the queue line fills blanks only (resolver's own value wins), and
        # a still-untitled page gets one built from the meeting body.
        apply_queue_metadata(
            payload,
            title=queue_title,
            date=queue_date,
            meeting_body=queue_meeting_body,
        )
        response = await _ingest(
            session,
            payload,
            normalized,
            already_probed=True,
            caller="feed_tier3_auto_transcription",
            **({"length_probe": length_probe} if length_probe else {}),
        )
    except Exception as e:
        # WO-1993: _ingest() probes a video-only payload a second time
        # (WO-156's gate). Drive can serve the file to the first probe and a
        # page to the second; that is the same "refused for now" as above,
        # so it must not become a [FAIL] the drip records in `fed` (and
        # `advance` then drops). Seen live 2026-12-11 16:56.
        if DRIVE_RETRY_MARKER in str(e):
            return f"[RETRY-LATER] drive-not-served: {e} ({url})"
        return f"[FAIL] ingest failed: {url} ({e})"

    page_url = response.get("url") if response else None
    return f"[OK] {url} -> {page_url or '(no url in response)'}{override_note}"


# WO-2091: tags of a line that stayed in the queue because it may work later.
# A run of them in the feed log is that line's list of failed tries.
TRY_AGAIN_TAG = "TRY-AGAIN"
_KEPT_TAGS = frozenset({TRY_AGAIN_TAG, "NOT-REACHABLE-FROM-GITHUB", "RETRY-LATER"})
_COULD_NOT_READ = "could not read a duration"


def read_tries(log_path: Path) -> dict[str, tuple[int, datetime, str]]:
    """{url: (failed tries in a row, time of the last one, its label)} for
    every URL whose newest feed-log row kept it in the queue."""
    tries: dict[str, tuple[int, datetime, str]] = {}
    if not log_path.exists():
        return tries
    with log_path.open(newline="", encoding="utf-8") as f:
        # Two branches' rows can merge out of order (merge=union).
        rows = sorted(csv.DictReader(f), key=lambda row: row.get("timestamp") or "")
    for row in rows:
        url = row.get("url") or ""
        if row.get("tag") not in _KEPT_TAGS:
            tries.pop(url, None)
            continue
        try:
            at = datetime.fromisoformat(row["timestamp"])
        except ValueError:
            continue
        n = tries[url][0] if url in tries else 0
        tries[url] = (n + 1, at, label_of(row.get("detail")))
    return tries


def is_due(tried: Optional[tuple[int, datetime, str]], now: datetime) -> bool:
    """False while a line waits out its label's days (failure_labels.py)."""
    return tried is None or now >= tried[1] + retry_wait(tried[2], tried[0])


def try_again_label(result: str, meeting_date: Optional[str]) -> Optional[str]:
    """The label of a [SKIP]/[FAIL] result that is worth another try, or
    None when the line should drop as it always has. An answer about the
    line itself (no owner, two different gov_ids, a clip of seconds, a page
    with no video for an old meeting) does not change by asking again."""
    if not result.startswith(("[SKIP]", "[FAIL]")):
        return None
    detail = result.split("]", 1)[1].strip()
    label = label_of(detail, meeting_date=meeting_date)
    if label in (TRY_LATER, TOO_SLOW, NOT_POSTED, VIDEO_GONE):
        return label
    if label == UNKNOWN and _COULD_NOT_READ in detail:
        return label
    return None


def select_batch(
    lines: list[str],
    claimed_by_drip: Callable[[str], bool],
    size: int = BATCH_SIZE,
    due: Callable[[str], bool] = lambda url: True,
) -> tuple[list[str], list[str]]:
    """(batch, remainder): the first `size` lines the YouTube drip does
    NOT claim, and everything else in its original order.

    WO-1064 (2026-09-25): this used to be a plain `lines[:BATCH_SIZE]`.
    The queue also holds YouTube lines, which only the drip Mac may fetch
    (`docs/YOUTUBE_DRIP_RUNBOOK.md`), and once 35 of them were queued at
    the front (#1423) this GitHub-runner feed took them first. YouTube
    answered "Sign in to confirm you're not a bot", the line was logged
    `reject-dead` and dropped: 148 real meetings between 2026-09-22 and
    2026-09-25, none of them dead. A claimed line now stays exactly where
    it is for the drip's feed lane.

    WO-2091: so does a line that is not `due` yet after a failed try."""
    batch: list[str] = []
    remainder: list[str] = []
    for line in lines:
        url, _src, _gov_id = _parse_queue_line(line)
        if len(batch) < size and not claimed_by_drip(url) and due(url):
            batch.append(line)
        else:
            remainder.append(line)
    return batch, remainder


def needed_youtube(result: str, refused_before: int, refused_now: int) -> bool:
    """True when a push was stopped by the YouTube guard (a YouTube host
    was refused during it) and didn't still make a page. Such a line
    isn't dead -- it embeds YouTube indirectly (e.g. a CivicClerk event
    whose media is a YouTube video), which the drip's URL check can't
    see -- so the caller keeps it in the queue instead of dropping it."""
    return refused_now > refused_before and not result.startswith("[OK]")


def route_kept_line(result: str) -> Optional[str]:
    """WO-1143: which non-drop bucket a `_push_if_has_video()` result
    (before `needed_youtube()`'s own guard-based rewrite, which is
    checked first in main() and takes priority) belongs in --
    `"youtube"` (the drip Mac) or `"not-reachable"` (kept in the ordinary
    queue, see blocked_from_github_reason()) -- or `None` for an ordinary
    OK/SKIP/FAIL/NO-OWNER result that drops (or ingests) as it always
    has. A pure function, kept separate from main()'s loop, the same
    "test the decision, not the wiring" split `needed_youtube()` and
    `select_batch()` above already use."""
    if result.startswith("[NOT-REACHABLE-FROM-GITHUB] youtube-bot-wall"):
        return "youtube"
    if result.startswith("[NOT-REACHABLE-FROM-GITHUB]"):
        return "not-reachable"
    if result.startswith("[RETRY-LATER]"):
        # WO-1993: kept in the queue and tried again later, same as above.
        return "not-reachable"
    return None


async def main() -> None:
    if not QUEUE_FILE.exists():
        print("No queue file found -- nothing to do.")
        return

    lines = [
        line.strip() for line in QUEUE_FILE.read_text().splitlines() if line.strip()
    ]
    if not lines:
        print("Queue is empty -- nothing left to feed. This script can be retired.")
        return

    # WO-1983 (2026-11-25): refuse to run without ffprobe. Without it every
    # direct-file line's duration probe fails with FileNotFoundError, which
    # queue_probe reports as "ffprobe could not read a duration" -- the same
    # words as a genuinely dead file -- so the line is dropped for good.
    # GitHub's ubuntu-latest runner has no ffmpeg; this workflow ran without
    # it from 2026-09-26 to 2026-11-25 and dropped 594 real queue lines that
    # way. Stopping here leaves the queue untouched.
    if shutil.which("ffprobe") is None:
        sys.exit(
            "ffprobe is not on PATH. Every direct-file line would be dropped as "
            "dead. Install ffmpeg first (see feed-tier3-transcription.yml)."
        )

    # WO-1064: this process must make no YouTube request at all, direct or
    # through an adapter (CLAUDE.md; the runbook's rule 5). Installed here,
    # not at import, because the drip Mac imports this module for
    # `_push_if_has_video()` and must keep its own YouTube access.
    from scripts import youtube_fetch_guard
    from scripts.youtube_drip import _classify_queue_url

    youtube_fetch_guard.install()

    now = datetime.now(timezone.utc)
    tries = read_tries(FEED_LOG_CSV)
    batch, remainder = select_batch(
        lines,
        lambda url: _classify_queue_url(url)[0],
        BATCH_SIZE,
        due=lambda url: is_due(tries.get(url), now),
    )
    waiting = sum(
        1
        for line in remainder
        if not is_due(tries.get(_parse_queue_line(line)[0]), now)
    )
    if waiting:
        print(f"{waiting} line(s) are waiting for their next try.")
    print(
        f"Feeding {len(batch)} URL(s), {len(remainder)} remaining after this run "
        "(YouTube lines are left for the drip Mac; a line this runner can't "
        "reach, e.g. a Granicus/Cablecast 403, is kept and retried later)."
    )

    register_all_finders()

    # WO-346: a [NO-OWNER] line is put back at the end of the queue
    # rather than dropped -- it's a real, fixable gap (a missing
    # tenant_overrides.csv pin), not a dead link, so the same "advance
    # the queue regardless of individual outcomes" rule below would
    # otherwise permanently lose it the moment its batch slot comes up.
    no_owner_lines: list[str] = []
    youtube_lines: list[str] = []
    # WO-1143: an HLS/direct-file line that 403'd only because this
    # runner's IP is blocked (Granicus/Cablecast/Swagit -- see
    # blocked_from_github_reason()'s own docstring). Not a dead link,
    # same "keep it, don't drop it" treatment as no_owner_lines/
    # youtube_lines above -- it just has no drip-equivalent claimant, so
    # it goes back into the ordinary queue rotation instead of a
    # dedicated lane.
    not_reachable_lines: list[str] = []
    # WO-2091: failures worth another try on another day.
    try_again_lines: list[str] = []
    # WO-2090: hosts whose meeting page answered 403 this run. Their other
    # lines are kept without asking again until the next run.
    refusing_hosts: set[str] = set()
    async with aiohttp.ClientSession() as session:
        for i, line in enumerate(batch):
            entry = parse_queue_entry(line)
            url, source_url_override, line_gov_id = (
                entry.url,
                entry.source_url,
                entry.gov_id,
            )
            host = urlsplit(url).netloc.lower()
            if host in refusing_hosts:
                print(f"[KEPT] {host} refused this run already: {url}")
                not_reachable_lines.append(line)
                continue
            refused_before = len(youtube_fetch_guard.REFUSED)
            result = await _push_if_has_video(
                session,
                url,
                source_url_override,
                line_gov_id,
                queue_title=entry.title,
                queue_date=entry.date,
                queue_meeting_body=entry.meeting_body,
            )
            if needed_youtube(result, refused_before, len(youtube_fetch_guard.REFUSED)):
                result = f"[YOUTUBE] needs YouTube, left in the queue: {url} ({result})"
                youtube_lines.append(line)
            else:
                bucket = route_kept_line(result)
                if bucket == "youtube":
                    # The guard normally catches this first (the branch
                    # above) -- this is the second, independent net
                    # described in blocked_from_github_reason()'s
                    # docstring, for a YouTube request that reached the
                    # network anyway. Same destination either way: the
                    # drip Mac.
                    result = (
                        f"[YOUTUBE] needs YouTube (bot-check reached the "
                        f"network), left in the queue: {url} ({result})"
                    )
                    youtube_lines.append(line)
                elif bucket == "not-reachable":
                    not_reachable_lines.append(line)
                    if PAGE_403_TAG in result.split(":", 1)[0]:
                        refusing_hosts.add(host)
                elif label := try_again_label(result, entry.date):
                    n = (tries[url][0] if url in tries else 0) + 1
                    if tries_used_up(label, n):
                        # The whole line goes in the log, so its gov_id,
                        # title and date survive for a person to put back.
                        result = (
                            f"[GAVE-UP] [{label}] after {n} tries: {result} "
                            f"| queue line: {' | '.join(line.split(chr(9)))}"
                        )
                    else:
                        result = f"[{TRY_AGAIN_TAG}] [{label}] try {n}: {result}"
                        try_again_lines.append(line)
            print(result)
            _append_feed_log_row(url, result)
            if result.startswith("[NO-OWNER]"):
                no_owner_lines.append(line)
            if i < len(batch) - 1:
                await asyncio.sleep(REQUEST_DELAY_SECONDS)

    if no_owner_lines:
        print(
            f"[NO-OWNER] {len(no_owner_lines)} line(s) refused and left in the "
            "queue -- needs a tenant_overrides.csv pin (see BACKLOG.md's "
            "queue-ownership entry / WO-346)."
        )
        remainder = remainder + no_owner_lines

    if youtube_lines:
        # WO-1064: same reasoning as [NO-OWNER] -- not a dead link. The
        # drip Mac can't claim these by URL either (see BACKLOG.md), so
        # they go to the end rather than blocking the front.
        print(
            f"[YOUTUBE] {len(youtube_lines)} line(s) needed YouTube and were left "
            "in the queue."
        )
        remainder = remainder + youtube_lines

    if not_reachable_lines:
        # WO-1143: same reasoning as [NO-OWNER]/[YOUTUBE] -- these are
        # real, playable meetings that only this runner can't reach
        # (Granicus/Cablecast/Swagit 403ing GitHub Actions' IP ranges).
        # No pre-batch filter exists for this shape the way select_batch()
        # has for YouTube (a 403 can't be predicted before probing), so
        # unlike a YouTube line this one still takes a batch slot each
        # time it comes back around -- but it goes to the very end of the
        # queue afterward, same as the other two kept-not-dropped shapes,
        # so it never blocks the 12 lines behind it. Find these later by
        # the feed log's own NOT-REACHABLE-FROM-GITHUB tag (`scripts/
        # tier3_auto_transcription_queue_feed_log.csv`) -- a plain HTTP
        # request to the same URL from an office/home connection succeeds
        # (see BACKLOG_DONE.md's WO-1143 entry for the proof).
        print(
            f"[NOT-REACHABLE-FROM-GITHUB] {len(not_reachable_lines)} line(s) were "
            "refused by the vendor's CDN to this runner's IP (HTTP 403) and were "
            "left in the queue -- probably reachable from an office/home "
            "connection."
        )
        remainder = remainder + not_reachable_lines

    if try_again_lines:
        print(
            f"[{TRY_AGAIN_TAG}] {len(try_again_lines)} line(s) failed in a way that "
            "may pass and were left in the queue for another day."
        )
        remainder = remainder + try_again_lines

    # Advance the queue regardless of individual outcomes -- same "don't
    # retry failing commands in a loop" reasoning as
    # feed_granicus_auto_transcription.py. The exceptions are the lines
    # folded back into `remainder` above: a fixable gap, or a failure that
    # may pass, is not a dead link.
    QUEUE_FILE.write_text("\n".join(remainder) + ("\n" if remainder else ""))

    # Report the new depth to the Archive so its own
    # /internal/transcription-queue-stats reads a real, current number
    # from the database instead of needing this file present in its
    # deploy tree (see archive/db/models.py's Tier3QueueState docstring).
    # Best-effort: the queue file above is the real source of truth, so a
    # failed report here shouldn't fail the whole run -- the next run's
    # report just catches the count back up.
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{_base_url()}/internal/tier3-queue-remaining",
                params={"remaining": len(remainder)},
                headers=_headers(),
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status != 200:
                    print(
                        f"[WARN] failed to report queue depth to Archive: "
                        f"HTTP {response.status}"
                    )
    except Exception as e:
        print(f"[WARN] failed to report queue depth to Archive: {e}")


if __name__ == "__main__":
    asyncio.run(main())

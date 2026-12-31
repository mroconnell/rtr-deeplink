"""One always-on, politely paced YouTube process for a dedicated Mac.

WO-1990: the only thing the YouTube lanes share is the gate, one YouTube
fetch per turn. The audio lane's turn is the download (Whisper then runs in
the background), a lead's second fetch takes its own turn, and a failing
lane is skipped. `--lanes direct` and `--lanes vimeo,feed` run as separate
processes. See docs/YOUTUBE_DRIP_RUNBOOK.md.

Three lanes share ONE YouTube request budget (about one request every
three to four minutes, measured safe over five hours on 2026-09-11 where
the daily launchd burst was blocked within 9-38 pages every morning):

  captions  pages on the site waiting for a transcript
            (GET /internal/transcript-wanted) -> one caption request each,
            via scripts/fetch_youtube_transcripts.process_one(), which
            ingests or writes the permanent marker exactly as the daily job did.
  feed      the YouTube lines of scripts/tier3_auto_transcription_queue.txt
            -> scripts/feed_tier3_auto_transcription._push_if_has_video(),
            so the WO-144 probe and WO-156 ingest gate are unchanged. A page
            fed here is caption-fetched next by the captions lane. Its
            WO-144 probe rows go to a LOCAL, gitignored buffer
            (tier3_auto_transcription_queue_probe.local.csv), not the
            tracked sidecar CSV -- see `advance` below.
  audio     pages whose captions the lane could not use but whose video
            plays (WO-2005: captions disabled or an empty track; see
            CAPTION_REASON_RULES; already-tried ones are queued on start.
            WO-2029: also a video whose only captions are in a language the
            government does not meet in, and a page whose captions were
            saved in such a language and later marked garbled) -> audio download + local Whisper via
            scripts/transcribe_backlog_locally.process_one(), capped per day
            because YouTube blocked this office's address after three
            downloads in a row on 2026-09-09. WO-1969: readers' "Request
            Transcript from Audio" presses on YouTube meetings
            (GET /internal/youtube-audio-requests) go first, and since
            WO-2091 may take every one of the daily downloads; see
            pick_audio_page().
  resting   (WO-2048) Archive pages resting after failed Render jobs, on
            hosts no other lane owns -> local Whisper via
            transcribe_backlog_locally.process_one(), one job at a time,
            --resting-per-day a day. Runs in the direct process
            (--lanes direct,resting); see resting_lane_picks().

leads     (WO-1027) one channel from the leads file per turn. A video that
            looks like a meeting is added as a page on the next turn
            (WO-1991); if that cannot finish, its line is buffered for the
            queue instead. WO-2063: a government is passed only when the
            Archive has a page under its gov_id with a meeting under 2 years
            old; until then its other leads are tried, one at a time.

A "page needs to be reloaded" error from yt-dlp never consumes a line or a
lead (WO-1991).

A block signal (429, IpBlocked, "Sign in to confirm you're not a bot")
pauses every lane and sleeps 15 min, then 30, 1 h, 2 h, 4 h (cap); a
success resets the ladder. The audio lane has its own ladder because its
block is a different mechanism. Nothing here retries through a block.
Any other error in a tick (an Archive timeout, say) is logged and the
tick retried five minutes later; the process never exits on one.

  vimeo     (WO-1147, 2026-09-27, opt-in -- not in the default --lanes)
            pages on the site waiting for a transcript
            (GET /internal/transcript-wanted?platform=vimeo) -> one resolve
            each, via scripts/fetch_vimeo_transcripts.process_one(), which
            ingests or writes Vimeo's own permanent no-captions marker.
            This lane is NOT part of the YouTube request budget above --
            Vimeo is a completely different host/service with no shared
            rate-limit reason to pace jointly with YouTube (unlike the
            three lanes above, which really do share one budget because
            they all ultimately talk to YouTube). It lives in this same
            process purely for operational convenience: one always-on Mac,
            one tick loop, one state file, one lock file -- not because
            Vimeo shares YouTube's block sensitivity. It reuses the same
            `--spacing-seconds` as every other lane (no separate pacing
            knob -- Vimeo has no documented rate-limit history the way
            YouTube does) and has its own independent block ladder
            (`vimeo_blocked_until`/`vimeo_block_level`), since a Vimeo
            challenge is a different, unrelated signal from a YouTube one.
            WO-1997 (Ryan, 2026-12-14): only a lane-wide signal (HTTP 429)
            uses that ladder now. Vimeo's human check on ONE video is
            handled for that item alone: robots.txt first (a video every
            path to which is disallowed goes to
            scripts/vimeo_robots_disallowed_queue.txt, its own lane),
            captions the headless browser read are kept, and a gated video
            with no captions goes to the Vimeo Whisper path below
            (`vimeo-audio` in the log). WO-2035: that path starts at most
            one download every 5 minutes (--vimeo-audio-gap-seconds), with
            no daily cap, skips a government the Archive already covers,
            and gives a failed page at most 3 tries (1 when the audio was
            silent).
            See BACKLOG.md's "Vimeo blocks Render" entry for why this
            exists at all: as of 2026-09-26, Render's own cloud IP gets a
            challenge page on every Vimeo caption fetch, the same
            structural problem YouTube has always had here.

  direct    (WO-1168, 2026-09-29, opt-in -- not in the default --lanes)
            feeds the tier-3 queue's non-YouTube, non-Vimeo lines --
            everything scripts/feed_tier3_auto_transcription.py's own
            GitHub Actions run either can't reach (Granicus/Cablecast
            403 GitHub's IP ranges even with a correct Referer, see that
            script's WO-1143 handling) or never claims in the first
            place -- straight to the Archive from this Mac's own office
            connection, via feed._push_if_has_video(). Both cloud
            transcription workers went idle 2026-09-29 (0 active jobs, 1
            finished in 24h) because that GitHub run is the only thing
            feeding new non-YouTube meetings in and its last run
            ingested 0 of 12; the same push run by hand from an office
            Mac that day ingested 31 of 40. This lane is that same push,
            run continuously but demand-gated: it only feeds while
            GET /internal/transcription-backlog reports fewer than
            --direct-low-water (default 10) non-YouTube, non-Vimeo pages
            still waiting for a transcript, so it tops the cloud queue
            up rather than dumping the whole ~930-line remainder in at
            once. That count is a full Archive scan, so it's cached 30
            minutes and decremented locally by one per successful feed
            in between real checks. Like the feed lane, a terminal
            outcome (OK/SKIP/FAIL) lands in the shared `fed` dict so
            `advance` drops that line from the queue file; a [NO-OWNER]
            line, or one the feed lane's own route_kept_line() would
            keep (a YouTube-bot-wall or GitHub-unreachable result), goes
            into `direct_parked` instead -- skipped on later ticks but
            never dropped by `advance`, since those are real, fixable
            gaps, not dead lines. Shares the YouTube-family spacing and
            block ladder like every lane except vimeo, since a Granicus
            or CivicClerk page can itself embed a YouTube video this Mac
            would then be fetching, sharing the same budget.

State lives outside the repo (--state-dir, default ~/.rtr/youtube_drip),
so a restart resumes. A lock file stops a second instance on the same
machine -- two pingers on one address is what this replaces. No alert
emails: the three reused functions never send any, and a block is
routine here, not an incident. Read docs/YOUTUBE_DRIP_RUNBOOK.md before
running this. Never rewrites a tracked file while the drip is running:
`advance` drops the fed queue lines and folds the feed lane's local probe
buffer into the tracked sidecar CSV (fold_probe_sidecar(), WO-248) --
both for the one daily PR, the same shape as the GitHub feed's. Before
WO-248, the feed lane appended straight to the tracked sidecar CSV live,
hours ahead of that one daily commit, while `main` kept growing the same
file through merged sweeps -- a merge conflict on every `git pull` on the
drip Mac, append-only so nothing was lost, but hand-resolved every day.

WO-2047 (2026-12-23): the one exception to "never rewrites a tracked file".
Between turns, at most once an hour across the three drips, one of them
fetches origin/main and fast-forwards this worktree, keeping the probe CSV's
local-only lines (scripts/drip_self_update.py). Anything more than that
raises an ALERT and changes nothing. The queue files are read from disk on
every turn (lane_feed, lane_direct, needs_youtube_lines, lane_leads), so new
lines are seen on the next turn with no restart. When a .py file this
process imported changed (or a data file under app/), the drip restarts
itself with os.execv at the next safe point: no Whisper job running, state
saved. --no-self-update turns all of it off.
"""

import argparse
import asyncio
import csv
import fcntl
import json
import logging
import os
import random
import re
import sys
import threading
import time
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Callable, Collection, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import certifi  # noqa: E402

# Before `import aiohttp` anywhere in this process -- see CLAUDE.md's SSL
# trust-store convention and scripts/transcribe_backlog_locally.py.
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

import aiohttp  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")
# Also walk up from cwd: a worktree has no .env of its own (CLAUDE.md).
load_dotenv()

from app.platforms.base import UnsupportedPlatformError, detect_platform  # noqa: E402
from app.platforms.queue_probe import DEFAULT_SIDECAR_PATH  # noqa: E402
from app.platforms.youtube import YOUTUBE_CAPTIONS_DISABLED_MARKER  # noqa: E402
from scripts import drip_self_update  # noqa: E402
from scripts import youtube_fetch_guard  # noqa: E402

logger = logging.getLogger("youtube_drip")

# WO-1175: the drip's own drip.log handler, kept so tick() can put it back.
# Found live 2026-10-03: importing scripts/transcribe_backlog_locally.py (the
# audio lane does, on first use) runs logging.basicConfig(force=True), which
# silently removed this handler -- the drip kept working for 11+ hours with
# an empty log and nobody could tell it from a stall.
_DRIP_FILE_HANDLER: Optional[logging.Handler] = None

QUEUE_FILE = REPO_ROOT / "scripts" / "tier3_auto_transcription_queue.txt"
# WO-1016: this script's own three `_parse_queue_line()` call sites now
# unpack a 3-tuple (url, source_url, gov_id) -- that function is a thin
# wrapper over app.platforms.queue_probe.parse_queue_line(), which
# tolerates a queue line carrying an optional 3rd gov_id field. This Mac
# runs its OWN checkout (CLAUDE.md's "YouTube is fetched only by the
# drip Mac"), so this tolerance only takes effect here once this file's
# `git pull` picks up this change -- see docs/YOUTUBE_DRIP_RUNBOOK.md and
# BACKLOG_DONE.md's WO-1016 entries for the rollout order. Writers that
# know a gov_id emit the 3rd field since 2026-09-23
# (queue_probe.EMIT_GOV_ID_IN_QUEUE_LINES = True, flipped after this
# Mac confirmed it runs the tolerant readers).
# WO-248: the feed lane used to append every probe straight to the
# tracked DEFAULT_SIDECAR_PATH (app/platforms/queue_probe.py), live,
# while the drip ran for hours between the one daily `git pull` +
# `advance` + PR. Meanwhile `main` kept growing the same tracked file
# through merged sweeps elsewhere, so every pull on the drip Mac
# conflicted on it -- confirmed, append-only so nothing was ever lost,
# but the operator had to hand-resolve a union every single day. Rows
# now land here instead (gitignored, local to this Mac) and `advance`
# folds them into the tracked file once, right before the commit --
# see fold_probe_sidecar() below.
LOCAL_PROBE_SIDECAR_PATH = (
    REPO_ROOT / "scripts" / "tier3_auto_transcription_queue_probe.local.csv"
)
DEFAULT_STATE_DIR = Path.home() / ".rtr" / "youtube_drip"
# WO-1990: the Vimeo and direct processes each keep their own state, lock and
# log, so none of them can hold up another or the YouTube gate.
DIRECT_STATE_DIR = Path.home() / ".rtr" / "direct_drip"
VIMEO_STATE_DIR = Path.home() / ".rtr" / "vimeo_drip"
# Queue lines the direct process could not add without touching YouTube. The
# YouTube drip's feed lane reads them, so they take a turn at the gate.
NEEDS_YOUTUBE_HANDOFF = DEFAULT_STATE_DIR / "needs_youtube.txt"
# Lanes that only exist in the YouTube process (feed is shared with Vimeo).
YOUTUBE_ONLY_LANES = ("captions", "audio", "leads")

# WO-1027 (2026-09-25): the `leads` lane. Ryan's hand-check spec for
# youtube_channel_leads.csv (Steps 2-4 in scripts/youtube_leads_fetch.py's
# docstring), run one row per tick like every other lane -- never a
# separate process, since that would add to the same one-connection
# YouTube budget without the tick loop's own accounting knowing about it.
# The input CSV, progress, results log and the local (gitignored,
# unfolded) queue-line buffer for a `pass` verdict all live next to the
# drip's own state files, not in the repo -- it's a data snapshot Ryan
# supplied directly, not something this checkout tracks.
LEADS_QUEUE_CSV = DEFAULT_STATE_DIR / "leads_queue.csv"
LEADS_PROGRESS_PATH = DEFAULT_STATE_DIR / "leads_progress.json"
LEADS_RESULTS_PATH = DEFAULT_STATE_DIR / "leads_results.jsonl"
# WO-2066: leads to read again, in the repo so the drip Mac gets it by its
# own hourly update. See leads_retry_rows().
LEADS_RETRY_CSV = Path(__file__).resolve().parent / "youtube_leads_retry.csv"
# WO-2085: title and channel lookups as turns of the YouTube gate. One video
# id or link per line in the queue; one CSV row per video in the results.
TITLES_QUEUE_PATH = DEFAULT_STATE_DIR / "titles_queue.txt"
TITLES_RESULTS_PATH = DEFAULT_STATE_DIR / "titles_results.csv"
TITLES_RESULT_COLUMNS = (
    "video_id",
    "title",
    "upload_date",
    "channel",
    "channel_url",
    "error",
    "checked_at",
)
LOCAL_LEADS_QUEUE_BUFFER = REPO_ROOT / "scripts" / "tier3_leads_new_lines.local.txt"
# WO-2063: Ryan counts a government whose newest meeting is older than this as
# uncovered.
LEADS_COVERED_DAYS = 730

# WO-1997: Vimeo videos whose every path robots.txt disallows. The drip
# appends to the local (gitignored) buffer while it runs and `advance` folds
# it into the tracked file -- the same never-rewrite-a-tracked-file-live rule
# as the leads buffer above. Both writes go through append_queue_line(), so
# gov_id and the other columns survive. Nothing consumes the file yet.
ROBOTS_DISALLOWED_QUEUE = REPO_ROOT / "scripts" / "vimeo_robots_disallowed_queue.txt"
LOCAL_ROBOTS_DISALLOWED_BUFFER = (
    REPO_ROOT / "scripts" / "vimeo_robots_disallowed_queue.local.txt"
)
# WO-1997: Whisper jobs a day for Vimeo videos behind the human check. Its
# own counter (`vimeo_audio_downloads`), never YouTube's `audio_downloads`.
# WO-2035 (Ryan, 2026-12-17): no daily cap any more. None means no cap;
# --vimeo-audio-per-day still sets one, so an existing command line keeps
# working. The limiter is the gap below.
VIMEO_AUDIO_DOWNLOADS_PER_DAY: Optional[int] = None
# WO-2035: at least this long between two Vimeo media download attempts,
# measured from the previous attempt's start whatever its outcome. Kept in
# state.json (`vimeo_audio_last_start_at`), so a restart keeps it. On
# 2026-12-17 the 6-a-day cap was spent between 00:12 and 00:44 and the lane
# then sat idle for 23 hours with 21 meetings queued.
VIMEO_AUDIO_MIN_GAP_SECONDS = 300.0
# WO-2035: a turn that makes more Vimeo requests waits longer. Each request
# the turn made (oEmbed, the plain player page, the headless render, a
# caption file; see vimeo.record_vimeo_requests()) pushes the next Vimeo
# turn of either Vimeo lane this far past the turn's start. 3 requests, the
# usual Whisper turn, come to the 5-minute gap. At midnight on 2026-12-17,
# 6 turns in 32 minutes (about 18 such requests) drew no refusal.
VIMEO_SECONDS_PER_REQUEST = 100.0
# WO-2045 (Ryan, 2026-12-19): a headless-browser challenge is a strike on
# that one video, not a Vimeo block. Of 52 Vimeo videos tried from the drip
# Mac between 2026-12-14 and 12-19, 31 got through every time, 18 were
# challenged on every try and 3 were mixed, all at the same pacing: the
# challenge follows the video (or its owner's privacy setting). WO-2035's
# "2 pages in a row = block" rule therefore slept the lane for good once the
# queue held mostly always-challenged videos.
#   - Each challenge records the day on the page (`vimeo_challenge_days`)
#     and defers its Whisper try at least VIMEO_RETRY_MIN_SECONDS. It is not
#     one of the page's VIMEO_AUDIO_MAX_STRIKES tries.
#   - Challenged on VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE different days: set
#     aside for good (vimeo_audio_done = VIMEO_SET_ASIDE_CHALLENGED).
#   - Still a Vimeo block: a challenge on a video the headless browser got
#     through before (`vimeo_headless_passed`, video ids), or challenges on
#     VIMEO_FRESH_CHALLENGES_FOR_BLOCK never-challenged videos in a row
#     within VIMEO_FRESH_CHALLENGE_WINDOW_SECONDS.
VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE = 3
VIMEO_SET_ASIDE_CHALLENGED = "challenged"
VIMEO_FRESH_CHALLENGES_FOR_BLOCK = 3
VIMEO_FRESH_CHALLENGE_WINDOW_SECONDS = 3600.0
_VIMEO_MEDIA_REFUSAL_RE = re.compile(r"(?:Server returned|HTTP error) (401|403|429)")
# WO-2035: a Vimeo Whisper job that fails for a reason that may pass (ffprobe
# could not read the media, a timeout, a raised job) is tried again, at most
# once a day, and recorded as failed after this many tries. Whisper finding
# no speech in any chunk ("no usable segments") is final at once: the audio
# is silent and will not change. The same 3 as YouTube's AUDIO_MAX_STRIKES.
VIMEO_AUDIO_MAX_STRIKES = 3
VIMEO_AUDIO_RETRY_SECONDS = 24 * 3600.0
VIMEO_AUDIO_SILENT_TEXT = "transcription produced no usable segments"
# WO-2035 (Ryan): "we only need one meeting per gov and only govs that
# aren't already in the archive with at least one meeting". Which
# governments already have a page with a good transcript, read from the
# Archive (GET /internal/export/pages?has_transcript=true, about 20 light
# requests) and trusted this long. A failed read is retried after
# VIMEO_COVERAGE_RETRY_SECONDS; meanwhile the last good read is used.
VIMEO_COVERAGE_CACHE_SECONDS = 12 * 3600.0
VIMEO_COVERAGE_RETRY_SECONDS = 900.0
# WO-2021: a Vimeo video the lane sets aside is not asked for again the same
# day: on 2026-12-14/15 the lane asked for the same challenged videos every
# 4-8 hours, and every ask was challenged again.
VIMEO_RETRY_MIN_SECONDS = 24 * 3600.0

SPACING_SECONDS = 180.0
SPACING_JITTER_SECONDS = 60.0
BLOCK_SLEEPS_SECONDS = (900, 1800, 3600, 7200, 14400)
IDLE_SLEEP_SECONDS = 900.0

# WO-1175: one bad item must never hold the whole drip. A lane that raises on
# (or is blocked by) the same item repeatedly gets that item pushed to the
# back: skipped for STRIKE_RETRY_BASE_SECONDS * 2^(strikes-threshold), capped,
# then tried again. The first failure is only logged -- a transient outage
# (the Archive answering 502) should not penalize a healthy item.
STRIKE_DEFER_AFTER_ERRORS = 2
STRIKE_DEFER_AFTER_BLOCKS = 3
STRIKE_RETRY_BASE_SECONDS = 4 * 3600.0
STRIKE_RETRY_MAX_SECONDS = 48 * 3600.0
# WO-2000: when a host refuses one file "for now" ([RETRY-LATER]), the direct
# lane skips every line on that host for this long, and goes on to other
# hosts. Asking Drive for the next file each turn is the hammering that keeps
# it refusing. A line refused this many times in a row is parked (kept in the
# queue for a human, never dropped): 4+8+16+32+48 hours is about five days.
DIRECT_HOST_BACKOFF_SECONDS = STRIKE_RETRY_BASE_SECONDS
DIRECT_RETRY_LATER_PARK_AFTER = 6
# WO-2032 (Ryan, 2026-12-16): adaptive pacing for a host that refuses files
# (today only Google Drive returns [RETRY-LATER]). One record per host in
# state.json's "direct_host_pacing" (see direct_pacing_after()):
#   backing off  each refusal in a row waits 12 h longer: 12, 24, 36 h ...
#                (capped at 7 days)
#   probing      after a download works, the gap halves: 12, 6, 3, 1.5 h ...
#   settled      a refusal while probing returns to the last gap that
#                worked, and the drip stays there (no re-probe). A refusal
#                while settled starts backing off again from 12 h.
# The floor is the drip's normal turn spacing: a host that keeps working
# down to it is settled there, which is no extra wait at all. The host hold
# itself stays in deferred_until["direct-host|<host>"] (WO-2000), so every
# reader of that key (the dashboard, drip_diagnose) is unchanged. Since the
# host now waits longer than a line's own retry (4 h doubling), a line
# refused DIRECT_RETRY_LATER_PARK_AFTER times is parked after about 7.5
# days (12+24+36+48+60 h) rather than five.
DIRECT_PACING_STEP_SECONDS = 12 * 3600.0
DIRECT_PACING_MAX_BACKOFF_SECONDS = 7 * 24 * 3600.0
DIRECT_PACING_FLOOR_SECONDS = SPACING_SECONDS
PACING_BACKING_OFF = "backing-off"
PACING_PROBING = "probing"
PACING_SETTLED = "settled"
_PACING_WORDS = {
    PACING_BACKING_OFF: "backing off",
    PACING_PROBING: "probing",
    PACING_SETTLED: "settled",
}
# WO-1188: one audio (Whisper) job may hold the tick this long, no longer.
# A 3-hour meeting takes about 1-2 hours on this Mac, so 4 hours is slack.
AUDIO_JOB_TIMEOUT_SECONDS = 4 * 3600.0
# WO-2061: a turn that runs this long without finishing is stuck. On
# 2026-12-28 the YouTube drip's turn after 01:45 never returned: the event
# loop sat idle in kqueue, awaiting something that never finished, and no
# line was logged for 6.4 hours until a person restarted it. No healthy
# turn comes near this: a lane's longest wait inside a turn is a download
# (minutes) or a lead's second-fetch gap (a few minutes). Whisper runs
# outside the turn.
TURN_STALL_LIMIT_SECONDS = 90 * 60.0
TURN_WATCHDOG_EVERY_SECONDS = 60.0
AUDIO_DOWNLOADS_PER_DAY = 3
# How long the audio lane trusts its last read of the request list.
AUDIO_REQUESTS_CACHE_SECONDS = 900.0
# WO-1168: how long the direct lane trusts its own cached backlog count
# before re-checking GET /internal/transcription-backlog (a full Archive
# scan -- not something to run every tick) -- decremented locally by one
# per [OK] feed in between real checks.
DIRECT_BACKLOG_CACHE_SECONDS = 1800.0
DEFAULT_DIRECT_LOW_WATER = 10
# A tick that raises (an Archive connection timeout, a DNS blip -- anything
# that is not a YouTube block, which the lanes return rather than raise) is
# logged and retried after this fixed pause. Not the block ladder: a flaky
# Archive is a different failure from a YouTube block and gets no escalation.
TRANSIENT_ERROR_SLEEP_SECONDS = 300.0

# WO-2005: an audio job that raised or timed out this many times is
# recorded in audio_done as "failed" and never tried again.
AUDIO_MAX_STRIKES = 3

# WO-2037: the audio_done value of a page dropped on purpose because its
# government already has a page with a good transcript (Ryan's coverage
# rule, WO-2035/WO-2036). Whisper never tried it. Like every audio_done
# value it keeps the page out of every requeue; the dashboard counts it
# apart from the pages Whisper tried (drip_dashboard_snapshot mirrors it).
AUDIO_DROPPED_COVERED = "dropped-covered"

# WO-2048 (Ryan, 2026-12-24): the resting lane. Archive pages the Render
# workers failed on and now rest after failed tries ("job_history" in
# GET /internal/transcription-backlog?include_resting=true) are transcribed
# by Whisper on this Mac, the path WO-2044's local runs proved (7 of 10
# ingested). It runs in the direct process (--lanes direct,resting). Pages
# another lane owns are left to it: YouTube (the audio lane requeues its
# resting pages on start, WO-2005), Vimeo (the Vimeo lanes) and Viebit
# (its media is CDN-gated for every plain client). Ryan's rule applies:
# one page per government, none for a government already covered.
RESTING_REFRESH_SECONDS = 6 * 3600
# WO-2048: with pages queued, the list is read again before a job when it is
# older than this, so a page the Render workers took up again (WO-2050's
# extra-try round works the same resting pages) is not also done here.
RESTING_RECHECK_BEFORE_JOB_SECONDS = 3600
RESTING_RETRY_READ_SECONDS = 15 * 60
RESTING_PER_DAY = 6
RESTING_MAX_STRIKES = 2
RESTING_OTHER_LANES = ("youtube", "vimeo", "viebit")

# WO-1992: skip reasons that mean the page was dropped before any download.
NO_DOWNLOAD_SKIP_PREFIXES = (
    "no usable audio/video source",
    "re-resolve failed",
    "unsupported platform",
)

# WO-2052: a resting job that ends on one of these skips never ran Whisper
# (no source, media ffprobe cannot read, a clip too short, silence), so it
# gives its daily slot back and logs "resting  SLOT-BACK <slug>". On
# 2026-12-24/25, 10 of the lane's first 12 jobs ended this way in about 3
# minutes each, and the cap of 6 then held the lane idle until midnight.
RESTING_NO_WHISPER_SKIP_PREFIXES = NO_DOWNLOAD_SKIP_PREFIXES + (
    "ffprobe couldn't read the media",
    "implausible duration",
    "the recording has no sound at the source",
)

# WO-1991: a YouTube-tool error, not a dead video (seen 2026-12-09/10 with
# yt-dlp 2026.8.19). Nothing that hits it is consumed; it is retried later.
RELOAD_ERROR_TEXT = "page needs to be reloaded"
RELOAD_RETRY_SECONDS = 4 * 3600.0
RELOAD_ALERT_AT = 5

_BLOCK_PATTERNS = (
    "ipblocked",
    "requestblocked",
    "too many requests",
    "sign in to confirm",
    "rate-limit/block signal",
    "youtube is currently blocking",
    " 429",
    "http error 429",
)
_YT_ID_RE = re.compile(
    r"(?:v=|/embed/|/live/|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)


# --- pure helpers (tested in tests/test_youtube_drip.py) ------------------


def is_block_text(text: str) -> bool:
    """True when a reused script's returned string or exception text carries
    a YouTube block signal rather than an ordinary per-video failure."""
    low = (text or "").lower()
    return any(p in low for p in _BLOCK_PATTERNS)


def next_block_sleep(level: int) -> int:
    return BLOCK_SLEEPS_SECONDS[min(level, len(BLOCK_SLEEPS_SECONDS) - 1)]


# Platforms whose meeting pages embed a YouTube video (CivicWeb and
# PrimeGov delegate to the YouTube adapter; BoardDocs -- WO-365 -- delegates
# to YouTube OR Vimeo, see each adapter's own docstring). Their queue lines
# belong to this lane too: the resolve is a YouTube metadata call from this
# machine's address, and the probe then dispatches on the resolved video's
# host (WO-205), so a line whose video turns out not to be YouTube (a
# BoardDocs tenant whose `bd.videoservice` is Vimeo, say) still ingests
# normally rather than erroring -- nothing here is YouTube-specific past
# this filter. Identity for a delegating platform's page comes from
# `source_url`/`origin_host` (the delegating platform's own tenant host,
# never overwritten by the direct-call delegation these three adapters use
# -- see boarddocs.py's/primegov.py's own docstrings) plus its
# `tenant_overrides.csv` pin, not from a bare `youtube:<id>` pin (WO-367).
YOUTUBE_DELEGATING_PLATFORMS = ("civicweb", "primegov", "boarddocs")


def direct_host_key(url: str) -> str:
    """WO-2000: the host the direct lane backs off from as one unit.
    Every Google Drive link shape is one host ("google-drive"): a share
    link on drive.google.com is fetched from drive.usercontent.google.com."""
    from urllib.parse import urlparse

    from app.platforms.direct_file import is_drive_file_url

    if is_drive_file_url(url):
        return "google-drive"
    return (urlparse(url).hostname or "").lower()


def _classify_queue_url(url: str) -> Tuple[bool, str]:
    """(keep?, reason) for one already-parsed queue URL -- "reason" is the
    detected platform when kept, or a short skip reason otherwise. The one
    place `youtube_queue_lines()` and `check_lines()` (WO-367's
    --check-lines) both dispatch on, so the filter a line actually gets fed
    through and the filter a dry run reports on can never drift apart.

    Claims a line for this drip Mac -- not only a YouTube video, but (WO-1147,
    2026-09-27) a real single-video Vimeo URL too, since Vimeo's own caption
    fetch now needs the same off-Render treatment as YouTube's (see this
    module's docstring). `parse_vimeo_video()` is reused directly (not a
    second regex) so a listing page (a showcase/channel with many meetings)
    is correctly rejected the same way YouTube's own 11-char-id check
    rejects a bare channel/playlist URL."""
    try:
        platform = detect_platform(url)
    except UnsupportedPlatformError:
        return False, "unsupported platform"
    if platform in YOUTUBE_DELEGATING_PLATFORMS:
        return True, platform
    if platform == "vimeo":
        from app.platforms.vimeo import parse_vimeo_video

        if parse_vimeo_video(url) is None:
            return False, "vimeo platform but not a real single-video URL"
        return True, platform
    if platform != "youtube":
        return False, f"platform={platform}, not a YouTube or Vimeo delegator"
    if not _YT_ID_RE.search(url):
        return False, "youtube platform but no 11-char video id in the URL"
    return True, platform


def youtube_queue_lines(lines: List[str]) -> List[Tuple[str, str, Optional[str]]]:
    """(raw line, url, source_url_override) for every queue line whose URL
    is a YouTube or Vimeo video, or a page on a platform that embeds one
    (WO-1147: the feed lane claims Vimeo lines too now). Uses the feed's
    own line parser so the tab field means the same thing here as there."""
    from scripts.feed_tier3_auto_transcription import _parse_queue_line

    out = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url, src, _gov_id = _parse_queue_line(line)
        keep, _ = _classify_queue_url(url)
        if keep:
            out.append((line, url, src))
    return out


def check_lines(lines: List[str]) -> List[Tuple[str, str, str]]:
    """(raw line, verdict, detail) for every non-comment, non-blank queue
    line -- "keep"/"skip" plus the platform (kept) or reason (skipped).
    Filters through the exact same `_classify_queue_url()` the feed lane
    uses, so this is a real dry run of `youtube_queue_lines()`, not a
    parallel guess -- the --check-lines CLI command below prints this."""
    from scripts.feed_tier3_auto_transcription import _parse_queue_line

    out = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url, _src, _gov_id = _parse_queue_line(line)
        keep, detail = _classify_queue_url(url)
        out.append((line, "keep" if keep else "skip", detail))
    return out


def slug_from_page_url(page_url: Optional[str]) -> Optional[str]:
    if not page_url:
        return None
    tail = page_url.rstrip("/").rsplit("/", 1)[-1]
    return tail or None


# WO-2075: how many fed_gov_ids to keep. A page the captions lane never
# picks (its captions came in at feed time) is never popped, so the oldest go.
FED_GOV_IDS_KEEP = 500


def remember_fed_gov_id(data: dict, slug: str, gov_id: str) -> None:
    """WO-2075: keep the gov_id the Archive gave a page the feed lane just
    made, for the captions lane to use if the transcription-backlog read
    does not list the page yet."""
    hints = data.setdefault("fed_gov_ids", {})
    hints.pop(slug, None)
    hints[slug] = gov_id
    for old in list(hints)[: max(0, len(hints) - FED_GOV_IDS_KEEP)]:
        del hints[old]


def pick_caption_page(
    pages: List[dict], done: Dict[str, str], prefer: List[str]
) -> Optional[dict]:
    """First page not already handled; pages the feed lane just created
    (prefer) go first so a fed page gets its captions within minutes."""
    pending = [p for p in pages if p.get("slug") and p["slug"] not in done]
    if not pending:
        return None
    for slug in prefer:
        for p in pending:
            if p["slug"] == slug:
                return p
    return pending[0]


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _span(seconds: float) -> str:
    """12 h, 1.5 h, 45 min: a pacing gap in plain words."""
    if seconds >= 3600:
        return f"{seconds / 3600:.4g} h"
    return f"{seconds / 60:.3g} min"


def direct_pacing_after(
    record: Optional[dict], outcome: str, now: float
) -> Optional[dict]:
    """WO-2032: a host's pacing record after one try on it, as a new dict.

    `outcome` is "refused" (the host refused the file: [RETRY-LATER]),
    "ok" (a download worked: [OK]) or "other" (any other result, such as an
    ffprobe error on one file: that says nothing about the host, so phase
    and gap stay as they were; only the time of the try is noted, since it
    was still a request to the host). A host with no record is not paced:
    only a refusal creates one.

    Record fields: phase, interval_seconds (the wait before the next try),
    refusals_in_row, good_interval_seconds (the shortest gap after which a
    download worked since the last back-off began: the host's rate limit;
    None before the first), worked_after_seconds (the gap before the latest
    download that worked), last_try_at (epoch)."""
    if record is None and outcome != "refused":
        return None
    rec = dict(record or {})
    phase = rec.get("phase")
    if outcome == "refused":
        good = rec.get("good_interval_seconds")
        if phase == PACING_PROBING and good:
            # The faster gap failed: go back to the last one that worked.
            rec.update(phase=PACING_SETTLED, interval_seconds=good, refusals_in_row=1)
        else:
            before = rec.get("refusals_in_row", 0) if phase == PACING_BACKING_OFF else 0
            n = before + 1
            rec.update(
                phase=PACING_BACKING_OFF,
                refusals_in_row=n,
                interval_seconds=min(
                    DIRECT_PACING_STEP_SECONDS * n, DIRECT_PACING_MAX_BACKOFF_SECONDS
                ),
                good_interval_seconds=None,
            )
    elif outcome == "ok":
        last = rec.get("last_try_at")
        tested = rec.get("interval_seconds") or DIRECT_PACING_STEP_SECONDS
        elapsed = now - last if last else tested
        good = rec.get("good_interval_seconds")
        good = min(good, elapsed) if good else elapsed
        rec.update(
            refusals_in_row=0, worked_after_seconds=elapsed, good_interval_seconds=good
        )
        # Backing off: probe at half the gap that just worked (Ryan's
        # "elapsed time"). Probing: half the gap just tested. Settled: stay.
        base = good if phase == PACING_BACKING_OFF else tested
        if phase == PACING_SETTLED:
            pass
        elif base <= DIRECT_PACING_FLOOR_SECONDS:
            rec.update(
                phase=PACING_SETTLED, interval_seconds=DIRECT_PACING_FLOOR_SECONDS
            )
        else:
            rec.update(
                phase=PACING_PROBING,
                interval_seconds=max(base / 2, DIRECT_PACING_FLOOR_SECONDS),
            )
    rec["last_try_at"] = now
    return rec


def direct_pacing_phrase(record: Optional[dict]) -> str:
    """WO-2032: "backing off, 24 h between tries" for the waiting line and
    the dashboard; "" for a host with no record."""
    if not record or not record.get("interval_seconds"):
        return ""
    word = _PACING_WORDS.get(record.get("phase"), str(record.get("phase")))
    return f"{word}, {_span(record['interval_seconds'])} between tries"


def migrate_direct_host_holds(data: dict, now: float) -> None:
    """WO-2032: a host hold written before pacing existed (in
    deferred_until["direct-host|<host>"]) gets a pacing record. The hold
    itself is left untouched, so it is honoured to the minute. It is read
    as the first 12 h step of the back-off: on the drip Mac the Google
    Drive hold (until 2026-12-16 20:52) was set 12 h before it ends. So
    when it ends the host gets one try; a refusal then waits 24 h, and a
    download that works is measured from 12 h before the hold's end and
    starts probing at 6 h. Holds already over are left alone: that host is
    not paced until it refuses again."""
    pacing = data.setdefault("direct_host_pacing", {})
    for key, until in (data.get("deferred_until") or {}).items():
        if not key.startswith("direct-host|"):
            continue
        host = key.split("|", 1)[1]
        if host in pacing or float(until or 0) <= now:
            continue
        pacing[host] = {
            "phase": PACING_BACKING_OFF,
            "interval_seconds": DIRECT_PACING_STEP_SECONDS,
            "refusals_in_row": 1,
            "good_interval_seconds": None,
            "worked_after_seconds": None,
            "last_try_at": float(until) - DIRECT_PACING_STEP_SECONDS,
        }


def vimeo_wait_note(wanted: List[dict], done: Dict[str, str], data: dict) -> str:
    """WO-2021: why the Vimeo caption lane has nothing to do, for the
    drip's one "waiting" line: how many wanted pages are not done yet, how
    many of those are set aside, and when the first one comes back."""
    pending = [p["slug"] for p in wanted if p.get("slug") and p["slug"] not in done]
    if not pending:
        return f"{len(wanted)} wanted, all done"
    now = time.time()
    until = data.get("deferred_until") or {}
    ends = [until[f"vimeo|{s}"] for s in pending if until.get(f"vimeo|{s}", 0.0) > now]
    note = f"{len(pending)} not done, {len(ends)} set aside after a try"
    if ends:
        note += f" (first back at {_clock(min(ends))})"
    return note


def direct_queue_summary(
    lines: List[str],
    *,
    fed,
    parked,
    deferred_until: Dict[str, float],
    now: float,
) -> dict:
    """WO-2023: what the direct lane sees in the tier-3 queue, by the same
    rules lane_direct() uses to pick a line. Each non-comment line falls in
    one bucket:
      done        fed or parked by this drip (Datafeed's advance drops the
                  fed ones later, so they still sit in the file)
      feed_lane   a YouTube/Vimeo line (or a page that embeds one): the
                  feed lane's work, never this lane's
      host_held   {host: lines} whose whole host is set aside (WO-2000)
      line_held   lines set aside one by one (their host is not)
      workable    lines it could try now
    host_until is {host: epoch} for each held host; line_back the first
    time a line held one by one comes back (None if there is none)."""
    from app.platforms.queue_probe import parse_queue_entry

    out: dict = {
        "lines": 0,
        "done": 0,
        "feed_lane": 0,
        "host_held": {},
        "host_until": {},
        "line_held": 0,
        "line_back": None,
        "workable": 0,
    }
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out["lines"] += 1
        url = parse_queue_entry(line).url
        if url in fed or url in parked:
            out["done"] += 1
            continue
        if _classify_queue_url(url)[0]:
            out["feed_lane"] += 1
            continue
        host = direct_host_key(url)
        host_until = float(deferred_until.get(f"direct-host|{host}", 0) or 0)
        line_until = float(deferred_until.get(f"direct|{url}", 0) or 0)
        if host_until > now:
            out["host_held"][host] = out["host_held"].get(host, 0) + 1
            out["host_until"][host] = host_until
        elif line_until > now:
            out["line_held"] += 1
            back = out["line_back"]
            out["line_back"] = line_until if back is None else min(back, line_until)
        else:
            out["workable"] += 1
    return out


def direct_wait_note(
    summary: dict, backoff_seconds: float, pacing: Optional[dict] = None
) -> str:
    """WO-2023: the direct lane's part of the drip's one "waiting" line
    (WO-2021), from direct_queue_summary(). Before this the direct drip
    logged "no lane said why" while every line it could take sat on
    Google Drive, set aside for four hours. WO-2032: `pacing` is state's
    direct_host_pacing; a held host with a record says its phase and gap
    ("backing off, 24 h between tries") instead of the fixed 4 h."""
    pacing = pacing or {}
    held = sum(summary["host_held"].values()) + summary["line_held"]
    if not held and not summary["workable"]:
        return (
            f"nothing waiting: {summary['lines']} queue lines, "
            f"{summary['done']} already fed or parked, "
            f"{summary['feed_lane']} for the feed lane (YouTube or Vimeo)"
        )
    parts = []
    for host, n in sorted(summary["host_held"].items()):
        part = f"{n} on {host} until {_clock(summary['host_until'][host])}"
        phrase = direct_pacing_phrase(pacing.get(host))
        parts.append(f"{part} ({phrase})" if phrase else part)
    if summary["line_held"]:
        parts.append(
            f"{summary['line_held']} set aside one by one"
            f" (first back at {_clock(summary['line_back'])})"
        )
    note = f"{held} waiting, all set aside: " + ", ".join(parts)
    if any(h not in pacing for h in summary["host_held"]):
        note += (
            f" (a host waits {backoff_seconds / 3600:.0f} h after it refuses a file)"
        )
    if summary["workable"]:
        note += f"; {summary['workable']} it could try now"
    return note


def advance_queue_lines(lines: List[str], fed_urls: set) -> Tuple[List[str], int]:
    """Drop every queue line whose URL the drip has already fed. Returns
    (remaining lines, dropped count). Comments and blanks are preserved."""
    from scripts.feed_tier3_auto_transcription import _parse_queue_line

    kept, dropped = [], 0
    for raw in lines:
        line = raw.strip()
        if line and not line.startswith("#"):
            url, _, _gov_id = _parse_queue_line(line)
            if url in fed_urls:
                dropped += 1
                continue
        kept.append(raw)
    return kept, dropped


def fold_probe_sidecar(local_path: Path, tracked_path: Path) -> int:
    """Append every row in the drip's local probe buffer (`local_path`) to
    the tracked sidecar CSV (`tracked_path`) that isn't already there,
    keyed on the `url` column -- the same "already probed" dedup every
    other reader of this file already applies (e.g.
    wo150_finish_tier3.py's `_load_probed_urls()`), so a URL the tracked
    file already carries a row for is skipped rather than duplicated.
    Returns how many rows were actually appended. Does not touch
    `local_path` -- call `clear_local_probe_sidecar()` once this has run
    to empty the buffer for the next day."""
    if not local_path.exists():
        return 0
    with local_path.open(newline="") as f:
        rows = list(csv.reader(f))
    if len(rows) <= 1:
        return 0
    header, data_rows = rows[0], [r for r in rows[1:] if r]
    if not data_rows:
        return 0

    existing_urls = set()
    tracked_is_new = not tracked_path.exists()
    if not tracked_is_new:
        with tracked_path.open(newline="") as f:
            reader = csv.reader(f)
            next(reader, None)  # header
            existing_urls = {row[0] for row in reader if row}

    tracked_path.parent.mkdir(parents=True, exist_ok=True)
    appended = 0
    with tracked_path.open("a", newline="") as f:
        writer = csv.writer(f)
        if tracked_is_new:
            writer.writerow(header)
        for row in data_rows:
            if row[0] in existing_urls:
                continue
            writer.writerow(row)
            existing_urls.add(row[0])
            appended += 1
    return appended


def clear_local_probe_sidecar(local_path: Path) -> None:
    """Empty the drip's local probe buffer after fold_probe_sidecar() has
    copied its rows into the tracked file -- append_probe_row() recreates
    the header on the next write, same as a brand-new file, so removing
    it outright is enough."""
    local_path.unlink(missing_ok=True)


def audio_page_from_export_row(row: dict) -> Optional[dict]:
    """A transcribe_backlog_locally.process_one() page for an export row
    whose default transcript carries the captions-disabled marker."""
    if (row.get("video_format") or "") != "youtube":
        return None
    marked = False
    for v in row.get("versions") or []:
        if any(
            YOUTUBE_CAPTIONS_DISABLED_MARKER in str(w)
            for w in (v.get("transcript_warnings") or [])
        ):
            marked = True
    if not marked:
        return None
    return {
        "slug": row["slug"],
        "platform": row.get("platform") or "youtube",
        "external_id": row.get("external_id"),
        "source_url_normalized": row.get("source_url_normalized"),
        "video_url": row.get("video_url"),
        "video_format": "youtube",
    }


# WO-2005: why the captions lane did not get a transcript, read from its
# result detail, and whether the audio lane (Whisper) can fix it. Whisper
# can only help when the video plays but there are no usable captions. A
# dead video, or one that will not play yet, fails the download too.
# First match wins; the gone/unplayable rules come first on purpose.
# The detail strings are real (drip.log, 2026-09-11 to 2026-12-14); see
# tests/fixtures/youtube_drip/wo2005_caption_details.json.
CAPTION_REASON_RULES: Tuple[Tuple[str, str, bool], ...] = (
    # (text in the detail, reason, send to Whisper)
    ("video is unavailable", "video_gone", False),
    ("VideoUnavailable", "video_gone", False),
    # youtube-transcript-api only leaves this as a non-permanent "failed"
    # when the reason says a live event "will begin" (see
    # fetch_youtube_transcripts._classify_transcript_api_failure): there is
    # no recording yet, so there is nothing to download.
    ("VideoUnplayable", "video_unplayable", False),
    (YOUTUBE_CAPTIONS_DISABLED_MARKER, "captions_disabled", True),
    ("captions are disabled", "captions_disabled", True),
    # youtube-transcript-api's name for the same fact. Its detail never
    # said "captions are disabled", so before WO-2005 these never reached
    # the audio queue.
    ("TranscriptsDisabled", "captions_disabled", True),
    # A captions track exists, but not in English. Mostly Quebec meetings
    # with French tracks. Not Whisper's: audio downloads are the scarcest
    # budget, and since WO-2005 fetch_youtube_transcripts.pick_transcript()
    # takes a track in any language. These pages go back to the captions
    # lane once (reset_for_caption_retry()).
    ("NoTranscriptFound", "other_language_captions", False),
    ("transcript fetch returned no usable segments", "empty_captions", True),
    # WO-2029: the only tracks are in a language this government's
    # meetings are not held in (YouTube misheard English as Dutch, Spanish
    # or Thai). Same text as fetch_youtube_transcripts.
    # UNEXPECTED_LANGUAGE_DETAIL; a test pins the two together.
    (
        "not a language expected for this government",
        "unexpected_language_captions",
        True,
    ),
)


def classify_caption_detail(detail: str) -> Tuple[str, bool]:
    """(reason, send_to_whisper) for a captions-lane result detail. A
    detail no rule names (a timeout, an Archive error) is ("other",
    False): it is not a fact about the video, so it is not Whisper's."""
    for text, reason, to_audio in CAPTION_REASON_RULES:
        if text in (detail or ""):
            return reason, to_audio
    return "other", False


def audio_item_from_page(page: dict) -> dict:
    """The audio-queue entry for a YouTube page from the Archive."""
    item = {
        "slug": page["slug"],
        "platform": page.get("platform") or "youtube",
        "external_id": page.get("external_id"),
        "source_url_normalized": page.get("source_url_normalized"),
        "video_url": page.get("video_url"),
        "video_format": "youtube",
    }
    if page.get("gov_id"):
        item["gov_id"] = page["gov_id"]
    return item


_CAPTIONS_LOG_LINE = re.compile(
    r"captions (?:INGESTED|SKIPPED|FAILED)\s+(\S+) -- (.*)$"
)


def caption_details_from_logs(paths: List[Path]) -> Dict[str, str]:
    """WO-2005: the last captions-lane detail per slug, read from drip
    logs (oldest file first). Before WO-2005 the state file kept only the
    status, so the log is the only record of why a page was skipped."""
    out: Dict[str, str] = {}
    for path in paths:
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = _CAPTIONS_LOG_LINE.search(line.rstrip("\n"))
                    if m:
                        out[m.group(1)] = m.group(2).strip()
        except OSError:
            continue
    return out


def audio_known_slugs(data: dict) -> set:
    """Slugs the audio lane already has: queued, held behind another page
    of the same government (WO-2037), or in audio_done (tried by Whisper,
    or AUDIO_DROPPED_COVERED). No requeue adds one of these again."""
    have = {p.get("slug") for p in data.get("audio_queue") or []}
    have |= {p.get("slug") for p in data.get("audio_held") or []}
    have |= set(data.get("audio_done") or {})
    return have


def real_gov_id(gov: Optional[str]) -> Optional[str]:
    """`gov` when it names a government. A blank one or an
    `rtr:unknown:<host>` placeholder (COVERAGE_HANDOVER.md: "not
    governments") names none: such a page is never dropped as covered nor
    held as a duplicate, since nothing says which government it is."""
    gov = (gov or "").strip()
    return gov if gov and not gov.startswith("rtr:unknown:") else None


def apply_audio_coverage(
    data: dict, covered: Dict[str, List[str]], gov_of: Dict[str, str]
) -> dict:
    """WO-2037: Ryan's coverage rule for the YouTube audio lane, as
    WO-2035 applies it to the Vimeo Whisper lane: "we only need one meeting
    per gov and only govs that aren't already in the archive with at least
    one meeting". No request at all: `covered` and `gov_of` come from
    fetch_covered_gov_pages() (the Archive).

    The government of a page is the Archive's gov_id for its slug
    (`gov_of`), else the queue entry's own: on 2026-12-17 only 19 of 102
    queue entries carried one (WO-2036). A page with no real gov_id
    (real_gov_id()) is never dropped or held.

      - A queued or held page whose government has another page with a good
        transcript leaves the lane: audio_done[slug] = AUDIO_DROPPED_COVERED.
      - Only one page per government stays in audio_queue; the others wait
        in audio_held, in order, until that one ends.
      - A held page goes back to the end of the queue once no page of its
        government is queued.
      - A queue entry already in audio_done leaves the queue.

    Returns {"dropped": [(slug, gov, covering slug)], "held": [(slug,
    queued slug)], "released": [slug]} for the log."""
    done = data.setdefault("audio_done", {})
    out: dict = {"dropped": [], "held": [], "released": []}

    def gov_for(p: dict) -> Optional[str]:
        return real_gov_id(gov_of.get(p.get("slug")) or p.get("gov_id"))

    def covering(gov: str, slug: str) -> str:
        return next((s for s in covered.get(gov, []) if s != slug), "")

    seen: set = set()
    queued_govs: Dict[str, str] = {}
    keep_q: List[dict] = []
    newly_held: List[dict] = []
    for p in data.get("audio_queue") or []:
        slug = p.get("slug")
        if not slug or slug in done or slug in seen:
            continue
        seen.add(slug)
        gov = gov_for(p)
        by = covering(gov, slug) if gov else ""
        if by:
            done[slug] = AUDIO_DROPPED_COVERED
            out["dropped"].append((slug, gov, by))
        elif gov and gov in queued_govs:
            newly_held.append(p)
            out["held"].append((slug, queued_govs[gov]))
        else:
            if gov:
                queued_govs[gov] = slug
            keep_q.append(p)
    # Pages held before this pass waited longer, so they come first.
    held = [p for p in data.get("audio_held") or [] if p.get("slug") not in seen]
    held += newly_held
    keep_h: List[dict] = []
    seen_h: set = set()
    for p in held:
        slug = p.get("slug")
        if not slug or slug in done or slug in seen_h:
            continue
        seen_h.add(slug)
        gov = gov_for(p)
        by = covering(gov, slug) if gov else ""
        if by:
            done[slug] = AUDIO_DROPPED_COVERED
            out["dropped"].append((slug, gov, by))
        elif not gov or gov not in queued_govs:
            if gov:
                queued_govs[gov] = slug
            keep_q.append(p)
            out["released"].append(slug)
        else:
            keep_h.append(p)
    data["audio_queue"] = keep_q
    data["audio_held"] = keep_h
    return out


def requeue_stuck_for_audio(
    data: dict, pages: List[dict], details: Dict[str, str]
) -> List[Tuple[str, str]]:
    """WO-2005: put pages the captions lane already tried, and Whisper can
    fix, into the audio queue. No YouTube request: `pages` comes from the
    Archive, `details` from the state file and logs.

    A page is taken only when it is a YouTube page, its captions result
    was not "ingested", its reason sends it to Whisper, and it is in
    neither audio_queue nor audio_done (a page Whisper already tried is
    never queued again). Returns [(slug, reason)] for what was added."""
    done = data.get("captions_done") or {}
    have = audio_known_slugs(data)
    added: List[Tuple[str, str]] = []
    for page in pages:
        slug = page.get("slug")
        if not slug or slug in have or done.get(slug) in (None, "ingested"):
            continue
        # transcript-wanted lists only YouTube videos and sends no
        # video_format (its platform can be "escribe"); the backlog list
        # sends video_format, and only "youtube" is this lane's.
        if (page.get("video_format") or "youtube").lower() != "youtube":
            continue
        reason, to_audio = classify_caption_detail(details.get(slug, ""))
        if not to_audio:
            continue
        data.setdefault("audio_queue", []).append(audio_item_from_page(page))
        have.add(slug)
        added.append((slug, reason))
    return added


_INGESTED_LANGUAGE = re.compile(r"\(language=([^)\s]+)\)")


def requeue_misheard_for_audio(
    data: dict, pages: List[dict], details: Dict[str, str]
) -> List[Tuple[str, str]]:
    """WO-2029: queue for Whisper each page the captions lane saved in a
    language this government does not meet in, now that the Archive wants
    a transcript for it again (its saved version was marked garbled by
    hand). Before WO-2029 the lane took a track in any language, and on
    2026-12-14 it saved 7 English meetings as Dutch, Spanish or Thai.

    No YouTube request, and no second captions fetch: such a page stays
    "ingested" in captions_done, so the captions lane never picks it again.

    A page is taken only when it is in `pages` with a gov_id key (the
    transcription-backlog rows carry one), captions_done says "ingested",
    its detail names a language ("218 segments (language=nl) -> ..."),
    that language is neither English nor expected for the gov_id, and the
    page is in neither audio_queue nor audio_done. Queued at the front, as
    WO-2010's retries are: these pages show junk text to readers today."""
    from scripts import fetch_youtube_transcripts as fetch

    done = data.get("captions_done") or {}
    have = audio_known_slugs(data)
    added: List[Tuple[str, str]] = []
    front: List[dict] = []
    for page in pages:
        slug = page.get("slug")
        if not slug or slug in have or "gov_id" not in page:
            continue
        if done.get(slug) != "ingested":
            continue
        if (page.get("video_format") or "youtube").lower() != "youtube":
            continue
        m = _INGESTED_LANGUAGE.search(details.get(slug) or "")
        if not m:
            continue
        lang = fetch.base_language(m.group(1))
        if lang == fetch.TARGET_LANGUAGE or lang in fetch.expected_caption_languages(
            page.get("gov_id")
        ):
            continue
        front.append(audio_item_from_page(page))
        have.add(slug)
        added.append((slug, "unexpected_language_captions"))
    data["audio_queue"] = front + list(data.get("audio_queue") or [])
    return added


def reset_for_caption_retry(data: dict, details: Dict[str, str]) -> List[str]:
    """WO-2005: let the captions lane try again, once, each page it failed
    only because its captions track was not in English. Before WO-2005 the
    lane asked for English only; it now takes any language. Removing the
    page from captions_done puts it back on the lane's list; the slug is
    remembered in captions_language_retried so a page that fails again is
    not reset on every start. Returns the slugs reset."""
    done = data.get("captions_done") or {}
    retried = data.setdefault("captions_language_retried", [])
    seen = set(retried)
    reset: List[str] = []
    for slug, status in list(done.items()):
        if status == "ingested" or slug in seen:
            continue
        reason, _ = classify_caption_detail(details.get(slug, ""))
        if reason != "other_language_captions":
            continue
        del done[slug]
        retried.append(slug)
        seen.add(slug)
        reset.append(slug)
    return reset


_AUDIO_LOG_LINE = re.compile(r"audio\s+(?:INGESTED|SKIPPED|FAILED)\s+(\S+) -- (.*)$")


def audio_details_from_logs(paths: List[Path]) -> Dict[str, str]:
    """WO-2010: the last audio-lane detail per slug, read from drip logs
    (oldest file first). The state file keeps only the status of an audio
    job ("skipped"), so the log is the only record of why."""
    out: Dict[str, str] = {}
    for path in paths:
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = _AUDIO_LOG_LINE.search(line.rstrip("\n"))
                    if m:
                        out[m.group(1)] = m.group(2).strip()
        except OSError:
            continue
    return out


def reset_for_audio_retry(
    data: dict, pages: List[dict], details: Dict[str, str]
) -> List[str]:
    """WO-2010: give each YouTube page the audio lane skipped before any
    download (re-resolve failed, no usable audio/video source) one more
    Whisper try. Before WO-1992 (2026-12-11) that step failed for pages
    whose own source has no media; the lane now uses the page's stored
    YouTube video. audio_done marks such a page "tried", and nothing
    queues a tried page again.

    A page is reset only when it is in `pages` (the Archive still wants a
    transcript for it, and only YouTube pages are listed), audio_done says
    "skipped", its last audio detail starts with a NO_DOWNLOAD_SKIP_PREFIXES
    text, and it is not already in audio_prefix_retried. The slug is
    remembered there, so a page that fails the same way again is not reset
    on every start. A page Whisper really heard and got no segments from
    ("transcription produced no usable segments") is never reset. Returns
    the slugs, queued at the front of audio_queue."""
    done = data.get("audio_done") or {}
    retried = data.setdefault("audio_prefix_retried", [])
    seen = set(retried)
    have = {p.get("slug") for p in data.get("audio_queue") or []}
    have |= {p.get("slug") for p in data.get("audio_held") or []}
    by_slug = {p.get("slug"): p for p in pages if p.get("slug")}
    reset: List[str] = []
    front: List[dict] = []
    for slug in sorted(done):
        if done[slug] != "skipped" or slug in seen or slug not in by_slug:
            continue
        page = by_slug[slug]
        if (page.get("video_format") or "youtube").lower() != "youtube":
            continue
        if not (details.get(slug) or "").startswith(NO_DOWNLOAD_SKIP_PREFIXES):
            continue
        del done[slug]
        retried.append(slug)
        seen.add(slug)
        if slug not in have:
            front.append(audio_item_from_page(page))
            have.add(slug)
        reset.append(slug)
    # At the front: the queue holds dozens of pages, and these are
    # the ones a mistake kept out of the lane.
    data["audio_queue"] = front + list(data.get("audio_queue") or [])
    return reset


def pick_audio_page(
    requests: List[dict],
    queue: List[dict],
    *,
    today: dict,
    audio_per_day: int,
    request_slots: int,
    audio_done: dict,
    is_deferred: Callable[[str], bool],
    picked_today: Collection[str] = (),
) -> Tuple[Optional[dict], Optional[str]]:
    """WO-1969: which page the audio lane downloads next, and from where.

    Returns (page, "request") for a reader's request, (page, "backlog") for
    the captions-disabled backlog, or (None, None) for nothing today.

    Rules, in order:
      1. Never more than `audio_per_day` downloads a day, in total.
      2. A reader request goes first, while fewer than `request_slots` have
         been taken today (`today["audio_request_downloads"]`).
      3. Otherwise the backlog, as before. When there are no requests, the
         backlog may use every slot.
    A page already tried (in `audio_done`) or pushed back (`is_deferred`)
    is skipped in both lists (WO-2037: except a reader's request for a page
    dropped as AUDIO_DROPPED_COVERED), and so is a page already picked today
    (`picked_today`, keys "audio|slug"; WO-2026): one page never takes two
    of the day's slots.
    """
    if today.get("audio_downloads", 0) >= audio_per_day:
        return None, None
    if today.get("audio_request_downloads", 0) < request_slots:
        for p in requests:
            slug = p.get("slug")
            key = f"audio|{slug}"
            if (
                slug
                # WO-2037: a page dropped as covered is still taken when a
                # reader asks for it.
                and audio_done.get(slug) in (None, AUDIO_DROPPED_COVERED)
                and key not in picked_today
                and not is_deferred(key)
            ):
                return p, "request"
    for p in queue:
        key = f"audio|{p['slug']}"
        if key not in picked_today and not is_deferred(key):
            return p, "backlog"
    return None, None


# --- identity worklist (docs/YOUTUBE_DRIP_IDENTITY_REVIEW.md) ---------------

IDENTITY_EVIDENCE_TIERS = ("registry", "pinned", "manual_override")
FED_PAGES_COLUMNS = (
    "fed_at",
    "slug",
    "page_url",
    "queue_url",
    "source_url",
    "gov_id",
    "jurisdiction",
    "jurisdiction_confidence",
    "video_channel",
    "video_channel_id",
    "needs_review",
    "title",
    "looks_like_meeting",
)


def needs_identity_review(row: dict) -> bool:
    """True unless the Archive keyed the page with real evidence. Mirrors
    archive/db/crud._GOV_EVIDENCE_TIERS: anything else (unresolved, blank,
    a minted `rtr:` id, an inferred tier) is a row for the pin worklist."""
    gov_id = row.get("gov_id") or ""
    if not gov_id or gov_id.startswith("rtr:"):
        return True
    return (row.get("jurisdiction_confidence") or "") not in IDENTITY_EVIDENCE_TIERS


def fed_page_row(
    export_row: dict, *, queue_url: str, source_url: Optional[str], fed_at: str
) -> dict:
    return {
        "fed_at": fed_at,
        "slug": export_row.get("slug") or "",
        "page_url": f"/m/{export_row.get('slug')}" if export_row.get("slug") else "",
        "queue_url": queue_url,
        "source_url": source_url or "",
        "gov_id": export_row.get("gov_id") or "",
        "jurisdiction": export_row.get("jurisdiction") or "",
        "jurisdiction_confidence": export_row.get("jurisdiction_confidence") or "",
        "video_channel": export_row.get("video_channel") or "",
        "video_channel_id": export_row.get("video_channel_id") or "",
        "needs_review": "yes" if needs_identity_review(export_row) else "",
        "title": export_row.get("title") or "",
        "looks_like_meeting": "yes"
        if looks_like_meeting(export_row.get("title"))
        else "no",
    }


def append_fed_page_row(path: Path, row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FED_PAGES_COLUMNS, lineterminator="\n")
        if new:
            w.writeheader()
        w.writerow(row)


async def lookup_recent_page(
    session: aiohttp.ClientSession, slug: str
) -> Optional[dict]:
    """The export row for a page ingested moments ago (metadata only, no
    YouTube call). Returns None if the export does not list it yet."""
    from datetime import datetime, timedelta, timezone

    from scripts import fetch_youtube_transcripts as fetch

    since = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    async with session.get(
        f"{fetch._base_url()}/internal/export/pages",
        headers=fetch._headers(),
        params={"created_after": since, "limit": "200"},
        timeout=aiohttp.ClientTimeout(total=120),
    ) as r:
        if r.status != 200:
            return None
        data = await r.json()
    for row in data.get("pages", []):
        if row.get("slug") == slug:
            return row
    return None


# --- dead-video follow-up and off-mission flag ------------------------------

_CHANNEL_LINK_RE = re.compile(
    r"youtube\.com/(channel/UC[\w-]{22}|@[\w.-]+|c/[\w.-]+|user/[\w.-]+)"
)
_MEETING_WORDS_RE = re.compile(
    r"council|commission|committee|board|trustees|supervisors|selectmen|aldermen|"
    r"fiscal court|hearing|meeting|session|work ?session",
    re.I,
)
DEAD_VIDEOS_COLUMNS = (
    "recorded_at",
    "slug",
    "source_url",
    "video_url",
    "reason",
    "channel_url",
    "candidate_video_id",
    "candidate_title",
)
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be")


def find_channel_on_page(html: str) -> Optional[str]:
    """The first YouTube channel link on a government page (CivicWeb/eScribe
    footers carry one), as a full URL, or None."""
    m = _CHANNEL_LINK_RE.search(html or "")
    return f"https://www.youtube.com/{m.group(1)}" if m else None


def looks_like_meeting(title: Optional[str]) -> bool:
    return bool(_MEETING_WORDS_RE.search(title or ""))


def dead_video_rows(
    page: dict,
    reason: str,
    channel_url: Optional[str],
    candidates: List[Tuple[str, str]],
    recorded_at: str,
) -> List[dict]:
    base = {
        "recorded_at": recorded_at,
        "slug": page.get("slug") or "",
        "source_url": page.get("source_url_normalized") or "",
        "video_url": page.get("video_url") or "",
        "reason": reason[:160],
        "channel_url": channel_url or "",
    }
    if not candidates:
        return [{**base, "candidate_video_id": "", "candidate_title": ""}]
    return [
        {**base, "candidate_video_id": vid, "candidate_title": title}
        for vid, title in candidates
    ]


def _list_channel_streams(channel_url: str, n: int = 3) -> List[Tuple[str, str]]:
    """Newest streams on a channel via yt-dlp's flat listing -- ONE YouTube
    request. Flat listings carry no dates (CLAUDE.md), so titles are what
    a reviewer picks from."""
    import subprocess

    yt = Path(sys.executable).parent / "yt-dlp"
    out = subprocess.run(
        [
            str(yt) if yt.exists() else "yt-dlp",
            "--flat-playlist",
            "--playlist-end",
            str(n),
            "--no-warnings",
            "--print",
            "%(id)s|%(title).90s",
            channel_url.rstrip("/") + "/streams",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    rows = []
    for line in out.stdout.splitlines():
        if "|" in line:
            vid, title = line.split("|", 1)
            rows.append((vid.strip(), title.strip()))
    return rows


def append_rows(path: Path, columns: Tuple[str, ...], rows: List[dict]) -> None:
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, lineterminator="\n")
        if new:
            w.writeheader()
        w.writerows(rows)


# --- state ------------------------------------------------------------------


def _empty_state() -> dict:
    return {
        "captions_done": {},
        "fed": {},
        "prefer": [],
        "audio_queue": [],
        # WO-2037: pages waiting behind a queued page of the same government
        # (one queued page per government; see apply_audio_coverage()).
        "audio_held": [],
        "audio_done": {},
        # WO-2005: the captions lane's last result detail per slug (the
        # reason a page was skipped or failed; captions_done keeps only
        # the status).
        "captions_detail": {},
        # WO-2005: pages given back to the captions lane once because their
        # only captions were not in English (never reset twice).
        "captions_language_retried": [],
        "blocked_until": 0.0,
        "block_level": 0,
        "audio_blocked_until": 0.0,
        "audio_block_level": 0,
        # WO-2087: when the last YouTube audio download started.
        "audio_last_download_at": 0.0,
        # WO-1147: Vimeo's own lane bookkeeping, deliberately kept separate
        # from the YouTube-family dicts/counters above -- Vimeo pages are a
        # disjoint set of slugs (video_format differs) and its block ladder
        # is an independent, unrelated signal from YouTube's own.
        "vimeo_done": {},
        "vimeo_blocked_until": 0.0,
        "vimeo_block_level": 0,
        # WO-1997: gated Vimeo videos waiting for Whisper, and their results.
        "vimeo_audio_queue": [],
        "vimeo_audio_done": {},
        # WO-2035: when the last Vimeo media download attempt started (the
        # 5-minute gap is measured from it); pages held back because another
        # page of the same government is queued; pages dropped because the
        # Archive already covers their government ({slug: reason}).
        "vimeo_audio_last_start_at": 0.0,
        # WO-2035: the one Vimeo gate both Vimeo lanes wait on (see
        # VIMEO_SECONDS_PER_REQUEST).
        "vimeo_next_turn_at": 0.0,
        # WO-2045: {slug: [days the headless browser was challenged on it]},
        # the video ids the headless browser got through, and the times of
        # the latest challenges in a row on never-challenged videos.
        "vimeo_challenge_days": {},
        "vimeo_headless_passed": [],
        "vimeo_fresh_challenges": [],
        "vimeo_audio_held": [],
        "vimeo_audio_dropped": {},
        # WO-2026: audio-lane keys ("audio|slug", "vimeo-audio|slug") picked
        # today, so one page never takes two of the day's slots. Emptied at
        # rollover.
        "audio_picked_today": [],
        # WO-1168: the direct lane's own bookkeeping. `direct_parked`
        # holds urls a [NO-OWNER]/route_kept_line() result kept in the
        # queue -- skipped by the lane but never dropped by `advance`
        # (unlike the shared `fed` dict above, which both lane_feed and
        # lane_direct use for a terminal OK/SKIP/FAIL). The backlog count
        # is cached (see DIRECT_BACKLOG_CACHE_SECONDS) rather than
        # re-checked every tick.
        "direct_parked": [],
        # WO-2048: the resting lane's queue, its results ({slug: status})
        # and when the Archive was last read for it.
        "resting_queue": [],
        "resting_done": {},
        "resting_checked_at": 0.0,
        "direct_backlog_count": 0,
        "direct_backlog_checked_at": 0.0,
        # WO-1175: per-item failure bookkeeping, keyed "lane|item".
        "strikes": {},
        "deferred_until": {},
        # WO-2075: {slug: gov_id} the Archive gave a page when the feed lane
        # made it (the same value fed_pages.csv records), and {slug: time}
        # of a captions page's first "not in the backlog yet" deferral.
        "fed_gov_ids": {},
        "captions_gov_wait": {},
        # WO-2032: {host: pacing record}, see direct_pacing_after().
        "direct_host_pacing": {},
        "day": "",
        "today": {},
        "blocks_total": 0,
    }


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = _empty_state()
        if path.exists():
            self.data.update(json.loads(path.read_text()))
        migrate_direct_host_holds(self.data, time.time())

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.replace(tmp, self.path)

    def bump(self, key: str, n: int = 1) -> None:
        self.data["today"][key] = self.data["today"].get(key, 0) + n

    def is_deferred(self, key: str) -> bool:
        return self.data.setdefault("deferred_until", {}).get(key, 0.0) > time.time()

    def clear_strikes(self, key: str) -> None:
        self.data.setdefault("strikes", {}).pop(key, None)
        self.data.setdefault("deferred_until", {}).pop(key, None)

    def add_strike(self, key: str, defer_after: int) -> Tuple[int, Optional[float]]:
        """Counts a failure. Returns (strikes, retry_at or None): retry_at is
        set once the item has failed `defer_after` times, and doubles per
        further strike up to STRIKE_RETRY_MAX_SECONDS."""
        strikes = self.data.setdefault("strikes", {})
        strikes[key] = strikes.get(key, 0) + 1
        n = strikes[key]
        if n < defer_after:
            return n, None
        delay = min(
            STRIKE_RETRY_BASE_SECONDS * (2 ** (n - defer_after)),
            STRIKE_RETRY_MAX_SECONDS,
        )
        retry_at = time.time() + delay
        self.data.setdefault("deferred_until", {})[key] = retry_at
        return n, retry_at

    def rollover(self, status_csv: Path, today: Optional[str] = None) -> None:
        today = today or date.today().isoformat()
        if self.data["day"] == today:
            return
        if self.data["day"]:
            counts = self.data["today"]
            new = not status_csv.exists()
            with status_csv.open("a", newline="") as f:
                w = csv.writer(f, lineterminator="\n")
                if new:
                    w.writerow(
                        [
                            "day",
                            "captions_ingested",
                            "captions_marked",
                            "captions_failed",
                            "fed_ok",
                            "fed_skipped",
                            "audio_done",
                            "audio_failed",
                            "blocks",
                            "vimeo_ingested",
                            "vimeo_marked",
                            "vimeo_failed",
                            "vimeo_blocks",
                        ]
                    )
                w.writerow(
                    [self.data["day"]]
                    + [
                        counts.get(k, 0)
                        for k in (
                            "captions_ingested",
                            "captions_marked",
                            "captions_failed",
                            "fed_ok",
                            "fed_skipped",
                            "audio_done",
                            "audio_failed",
                            "blocks",
                            "vimeo_ingested",
                            "vimeo_marked",
                            "vimeo_failed",
                            "vimeo_blocks",
                        )
                    ]
                )
        self.data["day"] = today
        self.data["today"] = {}
        self.data["audio_picked_today"] = []


def is_reload_error(text: str) -> bool:
    return RELOAD_ERROR_TEXT in (text or "").lower()


# --- the drip ---------------------------------------------------------------


def title_day(title: Optional[str]) -> Optional[str]:
    """The meeting date a title states, as YYYY-MM-DD. A title that gives
    only a year ("5 mai 2020") counts as that year's last day."""
    from app.platforms.youtube import _parse_meeting_date_from_title

    day = _parse_meeting_date_from_title(title)
    if day:
        return day
    # WO-2066: "12.14.26", "09 09 26" and "20211018", which that parser
    # leaves alone.
    for pattern, order in (
        (r"(?<!\d)(\d{1,2})([. ])(\d{1,2})\2(\d{2})(?!\d)", (4, 1, 3)),
        (r"(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)", (1, 2, 3)),
    ):
        m = re.search(pattern, title or "")
        if m:
            year, month, dom = (int(m.group(i)) for i in order)
            try:
                found = date(year % 100 + 2000, month, dom)
            except ValueError:
                continue
            if found.year <= date.today().year + 1:
                return found.isoformat()
    years = re.findall(r"(?<!\d)(20\d\d)(?!\d)", title or "")
    return f"{max(years)}-12-31" if years else None


class LeadsIndex:
    """WO-2063: what the leads lane needs to know about the Archive: the
    newest meeting date per government, and which governments each YouTube
    channel is filed under. Built from GET /internal/export/pages rows; no
    YouTube request."""

    def __init__(self) -> None:
        self.read_at = time.time()
        self.newest: Dict[str, str] = {}
        self.owners: Dict[str, set] = {}
        self.undated: Dict[str, set] = {}  # video key -> its governments

    @staticmethod
    def gov_key(gov_id: Optional[str]) -> Optional[str]:
        """The id the Archive files this government under: a consolidated
        city-county has two Census ids and one hub."""
        from app.utils.gov_registry.registry import consolidated

        gov = real_gov_id(gov_id)
        return consolidated().get(gov, gov) if gov else None

    def note_page(self, row: dict) -> None:
        gov = self.gov_key(row.get("gov_id"))
        if gov is None:
            return
        day = str(row.get("date") or "")[:10]
        try:
            date.fromisoformat(day)
        except ValueError:
            day = ""
        # "" marks a page with no readable date: a page, but not proof of a
        # meeting in the last 2 years.
        self.newest[gov] = max(self.newest.get(gov, ""), day)
        if not day and row.get("video_url"):
            from app.platforms.queue_probe import _dedupe_key

            self.undated.setdefault(_dedupe_key(row["video_url"]), set()).add(gov)
        channel_id = (row.get("video_channel_id") or "").strip()
        handle = (row.get("video_channel") or "").strip().lower()
        for key in (channel_id, handle if handle.startswith("@") else ""):
            if key:
                self.owners.setdefault(key, set()).add(gov)

    def date_from_title(self, video_url: Optional[str], title: Optional[str]) -> None:
        """Dates an undated page from its video's own title. On 2026-12-28,
        213 passed governments had one page with neither a date nor a title;
        the drip's results log still has the title it picked."""
        from app.platforms.queue_probe import _dedupe_key

        govs = self.undated.get(_dedupe_key(video_url or ""))
        day = title_day(title) if govs else None
        for gov in govs or ():
            self.newest[gov] = max(self.newest[gov], day or "")

    def covered(self, gov_id: Optional[str]) -> bool:
        day = self.newest.get(self.gov_key(gov_id) or "")
        if not day:
            return False
        return (date.today() - date.fromisoformat(day)).days <= LEADS_COVERED_DAYS

    def other_owners(
        self, gov_id: Optional[str], channel_id: Optional[str], handle: Optional[str]
    ) -> set:
        found = self.owners.get((channel_id or "").strip(), set()) | self.owners.get(
            (handle or "").strip().lower(), set()
        )
        return found - {self.gov_key(gov_id)}


async def fetch_leads_index(
    session: aiohttp.ClientSession, *, page_size: int = 500
) -> LeadsIndex:
    """Walks every Archive page once (light rows). Raises on any failure."""
    from scripts import fetch_youtube_transcripts as fetch

    index = LeadsIndex()
    after = 0
    while True:
        async with session.get(
            f"{fetch._base_url()}/internal/export/pages",
            params={"after_id": after, "limit": page_size},
            headers=fetch._headers(),
            timeout=aiohttp.ClientTimeout(total=120),
        ) as r:
            r.raise_for_status()
            body = await r.json()
        for p in body.get("pages") or []:
            index.note_page(p)
        after = body.get("next_after_id")
        if not after:
            return index


def worth_another_try(fed_result: Optional[str]) -> bool:
    """WO-2066: a video the drip handled but the site never judged. Before
    WO-1176 a line was refused as [NO-OWNER] when the feeder did not know its
    government; a lead always names one now. "ingest failed (5xx)" means the
    site was down. "unknown gov_id" (WO-2068) means the registry had no such
    government yet."""
    r = fed_result or ""
    return r.startswith("[NO-OWNER]") or bool(
        re.match(
            r"\[FAIL\].*\(ingest failed \((5\d\d\)|400\).*unknown gov_id)", r, re.S
        )
    )


_REDIRECT_TAIL_RE = re.compile(r"&(?:sa|ust|usg|source)=.*$")


def clean_lead_url(url: str) -> str:
    """WO-2087: a lead copied out of a Google redirect link keeps its tail
    ("/videos&sa=D&source=docs&ust=...&usg=..."). With no "?" before it,
    the tail is part of the path, YouTube refuses the address, and the drip
    read that as a block 12 times (Woodland JUSD, 2026-12-17 to 12-29)."""
    if "?" in url:
        return url
    return _REDIRECT_TAIL_RE.sub("", url)


def titles_todo(queue_lines: List[str], done_ids: Collection[str]) -> List[str]:
    """WO-2085: video ids in the titles queue not looked up yet, in file
    order, each once. A line may be a bare id or any YouTube link."""
    out: List[str] = []
    for line in queue_lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _YT_ID_RE.search(line)
        vid = m.group(1) if m else line
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) and vid not in done_ids:
            if vid not in out:
                out.append(vid)
    return out


def audio_spread_wait(last_at: float, now: float, audio_per_day: int) -> float:
    """WO-2087: seconds until the next audio download may start. The day's
    downloads are spread over the day, one every 24 h / audio_per_day.
    Every real YouTube block from 2026-12-13 to 12-29 came between 00:40
    and 02:30, while this lane made the whole day's downloads back to back
    after its count reset at midnight."""
    if audio_per_day <= 0 or not last_at:
        return 0.0
    gap = 86400.0 / audio_per_day
    return max(0.0, last_at + gap - now)


def leads_retry_rows(rows: List[dict]) -> List[dict]:
    """WO-2066: scripts/youtube_leads_retry.csv as leads. Each line names a
    lead (`gov_id`, `lead_url`) and the address to read this time
    (`read_url`, often the same channel's Live tab). The rest of the lead
    (source, kind) comes from the queue file. A lead no longer in that file
    was taken out on purpose, so its retry is left out too."""
    import csv

    if not LEADS_RETRY_CSV.exists():
        return []
    leads = {((r.get("gov_id") or "").strip(), r["channel_url"]): r for r in rows}
    out = []
    with LEADS_RETRY_CSV.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(line for line in f if not line.startswith("#")):
            lead = leads.get((r["gov_id"], r["lead_url"]))
            if lead is not None:
                key = f"{r['gov_id']}|{r['read_url']}"
                out.append({**lead, "channel_url": r["read_url"], "retry_key": key})
    return out


def waiting_lead_picks(fed: Collection[str]) -> Tuple[set, set]:
    """WO-2063: (governments, video keys) of YouTube lines still waiting in
    the leads buffer or the queue. A line the feed lane already handled
    (`fed`) stays in the queue file until `advance`, and is not waiting."""
    from app.platforms.queue_probe import _dedupe_key, parse_queue_entry

    govs: set = set()
    videos: set = set()
    for path in (LOCAL_LEADS_QUEUE_BUFFER, QUEUE_FILE):
        if not path.exists():
            continue
        for line, url, _src in youtube_queue_lines(path.read_text().splitlines()):
            if url in fed or _classify_queue_url(url)[1] == "vimeo":
                continue
            videos.add(_dedupe_key(url))
            gov = LeadsIndex.gov_key(parse_queue_entry(line).gov_id)
            if gov:
                govs.add(gov)
    return govs, videos


class Drip:
    def __init__(
        self,
        state: State,
        *,
        dry_run: bool,
        lanes: Tuple[str, ...],
        audio_per_day: int,
        spacing: float,
        model_size: Optional[str],
        cpu_threads: Optional[int],
        direct_low_water: int = DEFAULT_DIRECT_LOW_WATER,
        jitter: float = SPACING_JITTER_SECONDS,
        vimeo_audio_per_day: Optional[int] = VIMEO_AUDIO_DOWNLOADS_PER_DAY,
        vimeo_audio_gap: float = VIMEO_AUDIO_MIN_GAP_SECONDS,
        audio_spread: bool = False,
        resting_per_day: int = RESTING_PER_DAY,
    ):
        self.state = state
        # WO-2048: the resting lane's daily cap of Whisper jobs.
        self.resting_per_day = resting_per_day
        self.vimeo_audio_per_day = vimeo_audio_per_day
        # WO-2035: the Vimeo Whisper lane's limiter (see the constant).
        self.vimeo_audio_gap = vimeo_audio_gap
        # WO-2087: spread the day's audio downloads (on from the command
        # line; off by default so a test can run several jobs in a row).
        self.audio_spread = audio_spread
        # WO-2035: {gov_id: [slugs of pages with a good transcript]} and when
        # it was read; vimeo_coverage_path (set by run()) keeps it across a
        # restart, so a restart does not walk the Archive again.
        self._vimeo_coverage: Optional[Tuple[float, Dict[str, List[str]]]] = None
        self._vimeo_coverage_failed_at = 0.0
        self.vimeo_coverage_path: Optional[Path] = None
        # WO-2037: the same coverage read for the YouTube audio lane, plus
        # {slug: Archive gov_id}: (read_at, covered, gov_of). Kept across a
        # restart in audio_coverage_path (set by run()).
        self._audio_coverage: Optional[
            Tuple[float, Dict[str, List[str]], Dict[str, str]]
        ] = None
        self._audio_coverage_failed_at = 0.0
        self.audio_coverage_path: Optional[Path] = None
        # WO-2063: see LeadsIndex. In memory only; read again after a restart.
        self._leads_index: Optional[LeadsIndex] = None
        self._leads_index_failed_at = 0.0
        self._vimeo_tidied = False
        # WO-2035: times a lane said it could work again (the Vimeo gap), so
        # an idle tick sleeps until then rather than the full 15 minutes.
        self._wake_at: List[float] = []
        # WO-2035: set by sleep() when a Vimeo Whisper job ended before the
        # turn was due; that tick runs only the Vimeo Whisper lane.
        self._turn_due_at: Optional[float] = None
        # WO-2035: a Vimeo refusal block is not the item's fault (no strike).
        self._block_is_not_the_items = False
        self.jitter = jitter
        # WO-1990: one audio job at a time, running in the background after
        # its YouTube download. (page, source) of the running job.
        self._audio_task: Optional[asyncio.Task] = None
        # WO-2061: when the running turn started (None between turns)
        self._turn_started_at: Optional[float] = None
        self._audio_job: Optional[Tuple[dict, str]] = None
        self.dry_run = dry_run
        self.lanes = lanes
        self.audio_per_day = audio_per_day
        self.spacing = spacing
        self.model_size = model_size
        self.cpu_threads = cpu_threads
        self.direct_low_water = direct_low_water
        self.fed_pages_csv: Optional[Path] = None
        self.dead_videos_csv: Optional[Path] = None
        self.consecutive_errors = 0
        self._engine = None
        self.alerts_path: Optional[Path] = None
        self.current_item: Optional[str] = None
        # WO-2021: lanes with no work say why here; tick() logs one
        # "waiting" line when the reasons change.
        self._wait_notes: Dict[str, str] = {}
        self._last_wait_line: Optional[str] = None
        self.audio_job_timeout = AUDIO_JOB_TIMEOUT_SECONDS
        # WO-2091 (Ryan, 2026-12-31): "reader requests ahead of our backlog".
        # Requests (WO-1969) may take every one of the day's downloads; it
        # was one. The day's total is unchanged.
        self.audio_request_slots = self.audio_per_day
        self._audio_requests_cache: Optional[Tuple[float, List[dict]]] = None
        # WO-2091: the same for Vimeo meetings, and the slugs in it.
        self._vimeo_requests_cache: Optional[Tuple[float, List[dict]]] = None
        self._vimeo_requested: set = set()
        # WO-2047: set when new code waits for a restart. No new Whisper job
        # starts, so the running one ends and the drip reaches a safe point.
        self.hold_new_jobs = False

    def safe_to_restart(self) -> bool:
        """WO-2047: no Whisper job running or waiting to be recorded, and no
        early-woken Vimeo turn half done. Downloads and ingests happen inside
        a tick, so between ticks none is running."""
        return self._audio_task is None and self._turn_due_at is None

    def _holding_for_restart(self, lane: str) -> bool:
        if not self.hold_new_jobs:
            return False
        self._wait_notes[lane] = (
            "no new Whisper job until the drip restarts on new code (WO-2047)"
        )
        return True

    # -- the YouTube gate (WO-1990)
    def _gate_wait_seconds(self) -> float:
        """How long to wait after a turn: one gap per YouTube fetch."""
        return self.spacing + random.uniform(0, self.jitter)

    def _gate_sleep(self) -> None:
        """Blocking wait for the next YouTube turn, for code that runs in a
        thread (a lead's second fetch)."""
        wait = self._gate_wait_seconds()
        logger.info("gate     waiting %.0fs before this lead's second fetch", wait)
        time.sleep(wait)

    # -- block bookkeeping
    def _block(
        self, key: str, level_key: str, detail: str, *, counter_key: str = "blocks"
    ) -> float:
        """`counter_key` (WO-1147, 2026-09-27): which `daily_status.csv`
        counter this block bumps, via `self.state.bump()`. Defaults to the
        shared `"blocks"` counter every YouTube-family lane
        (captions/feed/audio/leads) already used before this parameter
        existed -- unchanged for them. `lane_vimeo` passes
        `counter_key="vimeo_blocks"` instead, so a Vimeo challenge (a
        different, unrelated signal from a YouTube block) gets its own
        column rather than conflating into a count that, before this WO,
        only ever meant "a YouTube-family block happened"."""
        d = self.state.data
        sleep = next_block_sleep(d[level_key])
        d[level_key] += 1
        d[key] = time.time() + sleep
        d["blocks_total"] += 1
        self.state.bump(counter_key)
        logger.warning(
            "BLOCK (%s): sleeping %d min -- %s", key, sleep // 60, detail[:200]
        )
        return float(sleep)

    # -- WO-1175: loud failures and "push the bad one to the back"
    def _alert(self, message: str) -> None:
        """A failure a person should see: ERROR-level banner in the log and
        stdout, one line appended to alerts.log, and a macOS notification
        (best effort -- never allowed to raise)."""
        logger.error("!!! DRIP ALERT: %s", message)
        if self.alerts_path is not None:
            try:
                with self.alerts_path.open("a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
            except OSError:
                pass
        if sys.platform == "darwin" and not self.dry_run:
            try:
                import subprocess

                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        "display notification "
                        + json.dumps(message[:180])
                        + ' with title "youtube_drip alert"',
                    ],
                    timeout=5,
                    capture_output=True,
                )
            except Exception:
                pass

    def _item_failed(self, what: str, detail: str, defer_after: int) -> None:
        """Counts a failure against whatever item the lane was working on.
        Once it has failed `defer_after` times it is deferred (back of the
        queue, retried later with growing delay) and an alert is raised."""
        item = self.current_item
        if not item:
            self._alert(f"{what} with no identifiable item: {detail[:200]}")
            return
        n, retry_at = self.state.add_strike(item, defer_after)
        if retry_at is None:
            logger.error(
                "item failure %d/%d (%s) %s: %s",
                n,
                defer_after,
                what,
                item,
                detail[:200],
            )
            return
        hours = (retry_at - time.time()) / 3600.0
        self._alert(
            f"{item} failed {n}x ({what}); pushed to the back, retry in {hours:.0f}h: "
            f"{detail[:160]}"
        )

    def _ensure_log_handlers(self) -> None:
        if _DRIP_FILE_HANDLER is None:
            return
        root = logging.getLogger()
        if _DRIP_FILE_HANDLER not in root.handlers:
            root.addHandler(_DRIP_FILE_HANDLER)
            self._alert(
                "a library removed the drip.log handler (logging.basicConfig force=True "
                "on import); put it back"
            )

    # -- lanes: each returns (did_touch_youtube, sleep_override or None)
    async def lane_captions(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        from scripts import fetch_youtube_transcripts as fetch

        wanted = await fetch._get_wanted(session)
        pages = [
            p for p in wanted if not self.state.is_deferred(f"captions|{p.get('slug')}")
        ]
        # WO-2075: a page whose gov_id the Archive's backlog read does not
        # list yet is held for a later turn (no strike, no captions_done, no
        # "skipped"); the lane moves on to the next page this turn.
        hints = self.state.data.setdefault("fed_gov_ids", {})
        waits = self.state.data.setdefault("captions_gov_wait", {})
        wanted_slugs = {p.get("slug") for p in wanted}
        for gone in [s for s in waits if s not in wanted_slugs]:
            del waits[gone]
        held: set = set()
        while True:
            page = pick_caption_page(
                [p for p in pages if p.get("slug") not in held],
                self.state.data["captions_done"],
                self.state.data["prefer"],
            )
            if page is None:
                return False, None
            slug = page["slug"]
            page = dict(page)
            if hints.get(slug):
                page["fed_gov_id"] = hints[slug]
            if waits.get(slug):
                page["gov_id_wait_since"] = waits[slug]
            self.current_item = f"captions|{slug}"
            try:
                result = await fetch.process_one(session, page, dry_run=self.dry_run)
            except Exception as e:  # a block is raised, not returned, by process_one
                if fetch._is_rate_limit_signal(e) or is_block_text(str(e)):
                    return True, self._block(
                        "blocked_until", "block_level", f"{slug}: {e}"
                    )
                result = {
                    "slug": slug,
                    "status": "failed",
                    "detail": f"{type(e).__name__}: {e}",
                }
            if result["status"] != "deferred":
                break
            held.add(slug)
            if slug not in waits:
                logger.info(
                    "captions DEFERRED %s -- %s", slug, str(result.get("detail"))[:140]
                )
            waits[slug] = result.get("wait_since") or waits.get(slug) or time.time()
        waits.pop(slug, None)
        hints.pop(slug, None)
        status, detail = (
            result["status"],
            " ".join(str(result.get("detail") or "").split()),
        )
        if status == "ingested":
            self.state.bump("captions_ingested")
        elif status == "skipped":
            self.state.bump("captions_marked")
            if "video is unavailable" in detail:
                await self._dead_video_followup(session, page, detail)
        else:
            self.state.bump("captions_failed")
        self.state.data["captions_done"][slug] = status
        # WO-2005: keep the reason, so a later start can still tell why.
        self.state.data.setdefault("captions_detail", {})[slug] = detail[:300]
        if status != "ingested" and "audio" in self.lanes:
            # WO-2005: every reason Whisper can fix, not only "captions
            # are disabled" (see CAPTION_REASON_RULES).
            if requeue_stuck_for_audio(self.state.data, [page], {slug: detail}):
                # WO-2037: a covered government's page leaves at once. An
                # unreadable list keeps it queued; the pick checks again.
                await self._audio_apply_coverage(session)
        if slug in self.state.data["prefer"]:
            self.state.data["prefer"].remove(slug)
        self.state.data["block_level"] = 0
        logger.info("captions %-8s %s -- %s", status.upper(), slug, detail[:140])
        return True, None

    async def lane_vimeo(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """WO-1147 (2026-09-27): the Vimeo sibling of lane_captions() above
        -- same shape, its own queue (GET /internal/transcript-wanted
        ?platform=vimeo), its own `done` dict (`vimeo_done`, never shared
        with `captions_done` -- see _empty_state()'s own comment), and its
        own independent block ladder (`vimeo_blocked_until`/
        `vimeo_block_level`, bumping a Vimeo-only `vimeo_blocks` counter,
        never the shared `blocks` counter the YouTube-family lanes use --
        nothing else in this repo reads `daily_status.csv` programmatically
        as of this WO, so a clean separate column was preferred over
        conflating Vimeo blocks into a count that today only ever means a
        YouTube-family block).

        Reuses `self.state.data["prefer"]` (the same list the feed lane
        populates for a freshly-fed YouTube page) rather than a separate
        Vimeo-only prefer list -- `pick_caption_page()` is generic over any
        list of pages with a "slug" key and a `done` dict, so a freshly-fed
        Vimeo page jumping this lane's own queue quickly is exactly the
        same win the feed lane already gets for YouTube, at zero extra
        bookkeeping cost."""
        from app.platforms.vimeo import record_vimeo_requests
        from scripts import fetch_vimeo_transcripts as vimeo_fetch

        # WO-2035: one Vimeo gate for both Vimeo lanes, and a Vimeo block
        # (vimeo_blocked_until) holds this lane too, also across a restart.
        d = self.state.data
        now = time.time()
        wait_until = max(
            float(d.get("vimeo_next_turn_at") or 0),
            float(d.get("vimeo_blocked_until") or 0),
        )
        if wait_until > now:
            self._wait_notes["vimeo"] = (
                f"next Vimeo turn allowed at {_clock(wait_until)}"
                + (
                    " (Vimeo refused a request)"
                    if float(d.get("vimeo_blocked_until") or 0) > now
                    else ""
                )
            )
            self._wake_at.append(wait_until)
            return False, None
        wanted = await vimeo_fetch._get_wanted(session)
        pages = [
            p for p in wanted if not self.state.is_deferred(f"vimeo|{p.get('slug')}")
        ]
        requested = [p["slug"] for p in await self._vimeo_requests(session)]
        page = pick_caption_page(
            pages,
            self.state.data["vimeo_done"],
            requested + self.state.data["prefer"],
        )
        if page is None:
            self._wait_notes["vimeo"] = vimeo_wait_note(
                wanted, self.state.data["vimeo_done"], self.state.data
            )
            return False, None
        slug = page["slug"]
        if self._real_gov_id(page) in self._depth_gov_ids():
            # WO-2089 (Ryan, 2026-12-30): "assume the vimeo page will human
            # check and skip straight to vimeo audio". No Vimeo request is
            # made here, so the Vimeo gate is not used.
            return True, await self._vimeo_depth_to_audio(session, page)
        self.current_item = f"vimeo|{slug}"
        self._vimeo_turn_started(now)
        with record_vimeo_requests() as requests:
            try:
                result = await vimeo_fetch.process_one(
                    session, page, dry_run=self.dry_run
                )
            except Exception as e:
                result = {
                    "slug": slug,
                    "status": "failed",
                    "detail": f"{type(e).__name__}: {e}",
                }
        self._vimeo_turn_counted(now, requests)
        status, detail = (
            result["status"],
            " ".join(str(result.get("detail") or "").split()),
        )
        challenged = False
        if status != "blocked":
            # WO-2035/WO-2045: a 429, or a challenge on a video the headless
            # browser got through before, is Vimeo refusing, not this page:
            # the page is left as it was, to be tried after the back-off. A
            # challenge on any other video is a strike on that video only.
            block, challenged = self._vimeo_refusal(page, requests, [])
            if block:
                self.current_item = None
                self._block_is_not_the_items = True
                return True, self._block(
                    "vimeo_blocked_until",
                    "vimeo_block_level",
                    f"{slug}: {block}",
                    counter_key="vimeo_blocks",
                )
        # WO-2045: the day goes on the page, and its Whisper try waits a day.
        set_aside = challenged and self._vimeo_challenge_strike(slug)[1]
        if status == "blocked":
            # WO-1997: only a lane-wide signal (HTTP 429) reaches here now.
            return True, self._block(
                "vimeo_blocked_until",
                "vimeo_block_level",
                f"{slug}: {detail}",
                counter_key="vimeo_blocks",
            )
        if status == "robots_disallowed":
            self._file_robots_disallowed(page)
            self.state.bump("vimeo_robots_disallowed")
            label = "ROBOTS"
        elif status == "needs_audio":
            whisper_done = self.state.data.setdefault("vimeo_audio_done", {})
            self.state.bump("vimeo_gated")
            label = "GATED"
            if slug in whisper_done:
                # WO-2021: Whisper gets each gated video once. A second
                # check after a failed Whisper try ends the video here.
                detail = (
                    "already tried on the Vimeo Whisper path"
                    f" ({whisper_done[slug]}); not tried again -- {detail}"
                )
            elif set_aside:
                # WO-2045: challenged on enough different days already.
                self._vimeo_set_aside_challenged(slug)
                detail = (
                    "not sent to the Vimeo Whisper path (challenged on"
                    f" {VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE} different days; set"
                    f" aside for good) -- {detail}"
                )
            else:
                item = vimeo_audio_item(page)
                if result.get("gated_routes") == "both" or (
                    "human check on both" in detail
                ):
                    # WO-2021: no caption route is left. Since WO-2035 a
                    # failed Whisper try stays with the Whisper lane either
                    # way (see _reap_vimeo_audio); the flag is kept as a
                    # record.
                    item["whisper_only"] = True
                # WO-2035: not queued if the government is covered, and
                # held if another page of it is queued already.
                why = await self._vimeo_audio_admit(session, item)
                detail = (
                    f"not sent to the Vimeo Whisper path ({why}) -- {detail}"
                    if why
                    else f"sent to the Vimeo Whisper path -- {detail}"
                )
                if challenged:
                    detail += f" ({self._vimeo_challenge_note(slug)})"
        elif status == "retry_later":
            # WO-1997: no polite route today (since WO-2021 only robots.txt
            # allowing a page nothing reads yet). Not "done": deferred at
            # least a day (_vimeo_try_later), then tried again.
            self.state.bump("vimeo_failed")
            self._vimeo_try_later(slug)
            logger.info("vimeo    %-8s %s -- %s", "FAILED", slug, detail[:140])
            return True, None
        else:
            label = status.upper()
            self.state.bump(
                {"ingested": "vimeo_ingested", "skipped": "vimeo_marked"}.get(
                    status, "vimeo_failed"
                )
            )
        self.state.data["vimeo_done"][slug] = status
        if slug in self.state.data["prefer"]:
            self.state.data["prefer"].remove(slug)
        self.state.data["vimeo_block_level"] = 0
        logger.info("vimeo    %-8s %s -- %s", label, slug, detail[:140])
        return True, None

    async def _vimeo_depth_to_audio(
        self, session: aiohttp.ClientSession, page: dict
    ) -> None:
        """WO-2089: a depth government's page goes to the Vimeo Whisper
        queue without a caption read. Whisper still gets each page once."""
        d = self.state.data
        slug = page["slug"]
        whisper_done = d.setdefault("vimeo_audio_done", {})
        if slug in whisper_done:
            detail = f"already tried on the Vimeo Whisper path ({whisper_done[slug]})"
        else:
            item = vimeo_audio_item(page)
            item["whisper_only"] = True
            why = await self._vimeo_audio_admit(session, item)
            detail = (
                f"not sent to the Vimeo Whisper path ({why})"
                if why
                else "sent to the Vimeo Whisper path"
            )
        d["vimeo_done"][slug] = "needs_audio"
        if slug in d["prefer"]:
            d["prefer"].remove(slug)
        self.state.bump("vimeo_gated")
        logger.info(
            "vimeo    %-8s %s -- depth government, captions not tried; %s",
            "GATED",
            slug,
            detail,
        )
        return None

    def _vimeo_try_later(self, slug: str) -> None:
        """WO-1997's "skip this item, try later": defer `vimeo|slug` (4 h,
        doubling per repeat, capped at 48 h), and since WO-2021 never less
        than VIMEO_RETRY_MIN_SECONDS (a day): on 2026-12-14/15 the 4 h
        and 8 h retries asked Vimeo for the same challenged video three
        times in 13 hours. current_item is cleared so tick() does not wipe
        the deferral it just set."""
        key = f"vimeo|{slug}"
        _n, retry_at = self.state.add_strike(key, 1)
        floor = time.time() + VIMEO_RETRY_MIN_SECONDS
        if retry_at is None or retry_at < floor:
            self.state.data.setdefault("deferred_until", {})[key] = floor
        if self.current_item == f"vimeo|{slug}":
            self.current_item = None

    def _file_robots_disallowed(self, page: dict) -> None:
        """WO-1997: one line in the robots-disallowed buffer, through
        append_queue_line() so gov_id, title and date survive."""
        from app.platforms.queue_probe import append_queue_line

        video_url = page.get("video_url") or page.get("source_url_normalized") or ""
        source = page.get("source_url_normalized") or None
        append_queue_line(
            video_url,
            source if source and source != video_url else None,
            gov_id=page.get("gov_id") or "",
            title=page.get("title") or "",
            date=page.get("date") or "",
            queue_path=LOCAL_ROBOTS_DISALLOWED_BUFFER,
        )

    async def lane_vimeo_audio(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """WO-1997 (Ryan, 2026-12-14): Whisper for a Vimeo video behind the
        human check that had no captions. The headless browser that Vimeo
        chose to serve reads the player's own HLS manifest
        (vimeo.capture_media_url()), and scripts/transcribe_backlog_locally
        .process_one() transcribes it, the same path the YouTube audio lane
        uses. Whisper runs in the background as for YouTube; one job at a
        time.

        WO-2035 (Ryan, 2026-12-17): "remove the cap and just make the rate
        limit one attempt every 5 minutes". A download starts at least
        `vimeo_audio_gap` seconds after the previous one started, whatever
        that one's outcome; there is no daily cap unless
        --vimeo-audio-per-day sets one. A Vimeo refusal (the vimeo lane's
        block ladder) pauses this lane too. Before a pick, a page whose
        government already has a page with a good transcript is dropped,
        and only one page per government stays queued
        (_vimeo_audio_apply_coverage)."""
        d = self.state.data
        queue = d.setdefault("vimeo_audio_queue", [])
        now = time.time()
        if self._audio_task is None and self._holding_for_restart("vimeo-audio"):
            return False, None
        if self._audio_task is not None:
            self._wait_notes["vimeo-audio"] = (
                f"{len(queue)} queued, a Whisper job is running"
            )
            return False, None
        if float(d.get("vimeo_blocked_until") or 0) > now:
            self._wait_notes["vimeo-audio"] = (
                f"{len(queue)} queued, Vimeo refused a request; paused until"
                f" {_clock(d['vimeo_blocked_until'])}"
            )
            return False, None
        cap = self.vimeo_audio_per_day
        if cap is not None and d["today"].get("vimeo_audio_downloads", 0) >= cap:
            self._wait_notes["vimeo-audio"] = (
                f"{len(queue)} queued, daily cap of {cap} used (resets at midnight)"
            )
            return False, None
        requests = await self._vimeo_requests(session)
        if requests:
            self._queue_vimeo_requests(requests)
            queue = d["vimeo_audio_queue"]
        next_at = float(d.get("vimeo_next_turn_at") or 0)
        if queue and next_at > now:
            self._wait_notes["vimeo-audio"] = (
                f"{len(queue)} queued, next Vimeo turn allowed at"
                f" {_clock(next_at)} (at least {_span(self.vimeo_audio_gap)}"
                " apart, longer after a turn with more requests)"
            )
            self._wake_at.append(next_at)
            return False, None
        if queue or d.get("vimeo_audio_held"):
            if not await self._vimeo_audio_apply_coverage(session):
                self._wait_notes["vimeo-audio"] = (
                    f"{len(queue)} queued, the Archive's coverage list could"
                    " not be read (tried again in 15 min)"
                )
                return False, None
            queue = d["vimeo_audio_queue"]  # apply_coverage rebuilt it
        picked = d.setdefault("audio_picked_today", [])
        whisper_done = d.setdefault("vimeo_audio_done", {})
        page = next(
            (
                p
                for p in queue
                if p.get("slug") not in whisper_done
                and f"vimeo-audio|{p.get('slug')}" not in picked
                and not self.state.is_deferred(f"vimeo-audio|{p.get('slug')}")
            ),
            None,
        )
        if page is None:
            self._wait_notes["vimeo-audio"] = (
                f"{len(queue)} queued, all set aside" if queue else "queue empty"
            )
            return False, None
        from app.platforms.vimeo import capture_media_url, record_vimeo_requests
        from scripts import transcribe_backlog_locally as tbl

        self.current_item = f"vimeo-audio|{page['slug']}"
        self.state.bump("vimeo_audio_downloads")
        picked.append(self.current_item)
        d["vimeo_audio_last_start_at"] = now
        self._vimeo_turn_started(now)
        tries = d.get("strikes", {}).get(self.current_item, 0)
        logger.info(
            "vimeo-audio START    %s -- try %d of %d",
            page["slug"],
            tries + 1,
            VIMEO_AUDIO_MAX_STRIKES,
        )

        started = now

        async def job():
            # WO-2035: the job returns (result or None on timeout or the
            # exception it raised, the Vimeo requests it made, the media
            # refusals ffprobe/ffmpeg logged), so _reap_vimeo_audio can tell
            # a Vimeo refusal from a fault of the page.
            refused: List[str] = []
            handler = _VimeoMediaRefusals(refused)
            root = logging.getLogger()
            root.addHandler(handler)
            try:
                with capture_media_url(), record_vimeo_requests() as requests:
                    try:
                        out: object = await asyncio.wait_for(
                            tbl.process_one(
                                session,
                                self._get_engine(),
                                page,
                                dry_run=self.dry_run,
                                chunk_seconds_override=None,
                                promote=True,
                            ),
                            timeout=self.audio_job_timeout,
                        )
                    except asyncio.TimeoutError:
                        out = None
                    except Exception as e:
                        out = e
                    return _VimeoJobOutcome(out, list(requests), refused, started)
            finally:
                root.removeHandler(handler)

        self._audio_task = asyncio.create_task(job())
        self._audio_job = (page, "vimeo")
        # WO-2026: tick() clears the strikes of the item a lane touched.
        # The job has not ended yet, so there is nothing to clear.
        self.current_item = None
        # Nothing here waits for the download: the next turn is the next
        # Vimeo item, and tick() records the job once it finishes.
        return True, None

    def _reap_vimeo_audio(self, task: "asyncio.Task", page: dict) -> Optional[float]:
        """Records a finished Vimeo Whisper job (WO-1997).

        WO-2035: the page stays with the Whisper lane until its result is
        final, and is never handed back to the caption lane (before, a
        failed page was, and a WO-1997 build queued it for Whisper again
        4 hours later). Final: ingested; silent audio (Whisper found no
        speech in any chunk, VIMEO_AUDIO_SILENT_TEXT); or a third failure
        of any other kind (VIMEO_AUDIO_MAX_STRIKES). Before that, a failure
        is a strike and the page is set aside for a day.

        A Vimeo refusal is never the page's fault and never a strike: a
        401/403/429 on the media download, or a headless challenge on a
        video the headless browser got through before (_vimeo_refusal),
        backs the whole Vimeo process off on the Vimeo block ladder (the
        returned sleep). On 2026-12-17 04:14 and 04:20 both were recorded
        as final ffprobe failures of two pages.

        WO-2045: any other headless challenge is a strike on this video
        only, not one of its tries: the page waits at least a day, and is
        set aside for good once challenged on
        VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE different days. The lane goes on
        to the next page after the usual gap."""
        d = self.state.data
        slug = page["slug"]
        key = f"vimeo-audio|{slug}"
        if task.cancelled():
            return None
        exc = task.exception()
        outcome = task.result() if exc is None else None
        if isinstance(outcome, _VimeoJobOutcome):
            result, requests, refused = (
                outcome.result,
                outcome.requests,
                outcome.refused,
            )
            self._vimeo_turn_counted(outcome.started, requests)
        else:  # a test's job, or a job that broke outside process_one()
            result, requests, refused = (exc if exc is not None else outcome), [], []
        if isinstance(result, BaseException):
            status, detail = "failed", f"{type(result).__name__}: {result}"
        elif result is None:
            hours = self.audio_job_timeout / 3600
            status, detail = "failed", f"timed out after {hours:.0f}h"
        else:
            status = result["status"]
            detail = " ".join(str(result.get("detail") or "").split())
        block, challenged = self._vimeo_refusal(
            page, requests, refused if status != "ingested" else []
        )
        if status != "ingested":
            if block:
                self.state.bump("vimeo_audio_refused")
                logger.info(
                    "vimeo-audio REFUSED  %s -- %s; not counted against the page",
                    slug,
                    block,
                )
                return self._block(
                    "vimeo_blocked_until",
                    "vimeo_block_level",
                    f"{slug}: {block}",
                    counter_key="vimeo_blocks",
                )
            if challenged:
                # WO-2045: a strike on this video only, never one of its
                # VIMEO_AUDIO_MAX_STRIKES tries; the lane goes on to the next
                # page after the usual gap.
                self.state.bump("vimeo_audio_challenged")
                n, gone = self._vimeo_challenge_strike(slug)
                days = d["vimeo_challenge_days"][slug]
                if gone:
                    self._vimeo_set_aside_challenged(slug)
                    logger.info(
                        "vimeo-audio SET-ASIDE %s -- Vimeo challenged the headless"
                        " browser on this video on %d different days (%s); set"
                        " aside for good",
                        slug,
                        n,
                        ", ".join(days),
                    )
                    return None
                logger.info(
                    "vimeo-audio CHALLENGED %s -- Vimeo challenged the headless"
                    " browser on this video (%s); not counted against its %d tries",
                    slug,
                    self._vimeo_challenge_note(slug),
                    VIMEO_AUDIO_MAX_STRIKES,
                )
                return None
        final = None
        if status == "ingested":
            final = "ingested"
            self.state.bump("vimeo_audio_ingested")
            self.state.clear_strikes(key)
            # WO-2035: its government is covered now; other pages of it
            # still held or queued are dropped at the next pick.
            if self._vimeo_coverage is not None and page.get("gov_id"):
                self._vimeo_coverage[1].setdefault(page["gov_id"], []).append(slug)
        elif detail.startswith(VIMEO_AUDIO_SILENT_TEXT):
            final = "silent"
            detail += " (silent audio: not tried again)"
        elif detail.startswith("[dry-run]"):
            final = status
        else:
            n, _retry = self.state.add_strike(key, VIMEO_AUDIO_MAX_STRIKES + 1)
            if n >= VIMEO_AUDIO_MAX_STRIKES:
                final = "failed"
                detail += f" (try {n} of {n}: recorded as failed, not tried again)"
            else:
                retry_at = time.time() + VIMEO_AUDIO_RETRY_SECONDS
                d.setdefault("deferred_until", {})[key] = retry_at
                detail += (
                    f" (try {n} of {VIMEO_AUDIO_MAX_STRIKES}; next try after"
                    f" {_clock(retry_at)})"
                )
        if final is not None:
            d["vimeo_audio_queue"] = [
                p for p in d.get("vimeo_audio_queue", []) if p.get("slug") != slug
            ]
            d.setdefault("vimeo_audio_done", {})[slug] = final
            # The caption lane already tried it (needs_audio); it must not
            # pick it up again from /internal/transcript-wanted.
            d["vimeo_done"].setdefault(slug, "needs_audio")
            if final != "ingested":
                self.state.bump("vimeo_audio_failed")
        else:
            self.state.bump("vimeo_audio_failed")
        logger.info(
            "vimeo-audio %-8s %s -- %s",
            "INGESTED" if status == "ingested" else "FAILED",
            slug,
            detail[:200],
        )
        return None

    # -- WO-2035: one Vimeo gate, and Vimeo's refusals read as blocks
    def _vimeo_turn_started(self, now: float) -> None:
        """A Vimeo turn starts: the next one (either Vimeo lane) waits at
        least vimeo_audio_gap from now."""
        d = self.state.data
        d["vimeo_next_turn_at"] = max(
            float(d.get("vimeo_next_turn_at") or 0), now + self.vimeo_audio_gap
        )

    def _vimeo_turn_counted(self, started: float, requests: list) -> None:
        """The turn that started at `started` made `requests`: the next
        Vimeo turn waits VIMEO_SECONDS_PER_REQUEST per request from that
        start, if that is later than the gap."""
        d = self.state.data
        self.state.bump("vimeo_requests", len(requests))
        d["vimeo_next_turn_at"] = max(
            float(d.get("vimeo_next_turn_at") or 0),
            started + len(requests) * VIMEO_SECONDS_PER_REQUEST,
        )

    def _vimeo_refusal(
        self, page: dict, requests: list, refused: List[str]
    ) -> Tuple[str, bool]:
        """(block, challenged) for one turn on `page`.

        `block` is the Vimeo block signal, or "": a 401/403/429 on the media
        download (`refused`, from ffprobe/ffmpeg's own log lines), an HTTP
        429 on any Vimeo request, a headless challenge on a video the
        headless browser got through before, or (WO-2045)
        VIMEO_FRESH_CHALLENGES_FOR_BLOCK challenges in a row, within
        VIMEO_FRESH_CHALLENGE_WINDOW_SECONDS, on videos never challenged
        before. A plain-fetch 401 alone is not one: Vimeo answers that on
        nearly every page, also when the headless render then works
        (00:12-00:44 on 2026-12-17).

        `challenged` (no block): the headless browser was challenged on this
        video, a strike on this video only (_vimeo_challenge_strike).
        Records the video id when the headless render worked."""
        d = self.state.data
        vid = _vimeo_video_key(page)
        passed = d.setdefault("vimeo_headless_passed", [])
        fresh = d.setdefault("vimeo_fresh_challenges", [])
        was_passed = vid in passed
        if ("player-headless", "ok") in requests:
            if not was_passed:
                passed.append(vid)
            fresh.clear()
        if refused:
            return f"Vimeo refused the media download (HTTP {refused[0]})", False
        if any(r == 429 for _route, r in requests):
            return "Vimeo answered HTTP 429 (too many requests)", False
        if ("player-headless", "challenge") not in requests:
            return "", False
        if was_passed:
            fresh.clear()
            return (
                f"Vimeo challenged the headless browser on video {vid}, which it"
                " let through before",
                False,
            )
        if page.get("slug") in d.setdefault("vimeo_challenge_days", {}):
            # Challenged before: says nothing new about Vimeo as a whole.
            fresh.clear()
            return "", True
        now = time.time()
        fresh[:] = [
            t for t in fresh if now - float(t) < VIMEO_FRESH_CHALLENGE_WINDOW_SECONDS
        ] + [now]
        if len(fresh) >= VIMEO_FRESH_CHALLENGES_FOR_BLOCK:
            n = len(fresh)
            fresh.clear()
            return (
                f"Vimeo challenged the headless browser on {n} videos in a row"
                " that it had never challenged before, within an hour",
                False,
            )
        return "", True

    def _vimeo_challenge_strike(self, slug: str) -> Tuple[int, bool]:
        """WO-2045: records today as a day the headless browser was
        challenged on `slug`, and defers its Whisper try at least
        VIMEO_RETRY_MIN_SECONDS. Returns (different days so far, whether
        that reaches VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE)."""
        d = self.state.data
        days = d.setdefault("vimeo_challenge_days", {}).setdefault(slug, [])
        today = date.today().isoformat()
        if today not in days:
            days.append(today)
        key = f"vimeo-audio|{slug}"
        until = d.setdefault("deferred_until", {})
        until[key] = max(
            float(until.get(key) or 0), time.time() + VIMEO_RETRY_MIN_SECONDS
        )
        return len(days), len(days) >= VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE

    def _vimeo_challenge_note(self, slug: str) -> str:
        """ "challenged on 1 of 3 days; next try after <time>"."""
        d = self.state.data
        n = len(d.get("vimeo_challenge_days", {}).get(slug) or [])
        retry_at = float(d.get("deferred_until", {}).get(f"vimeo-audio|{slug}") or 0)
        return (
            f"challenged on {n} of {VIMEO_CHALLENGE_DAYS_FOR_SET_ASIDE} days;"
            f" next try after {_clock(retry_at)}"
        )

    def _vimeo_set_aside_challenged(self, slug: str) -> None:
        """WO-2045: the page leaves the Whisper queue for good, the same way
        a final Whisper result does (_reap_vimeo_audio)."""
        d = self.state.data
        d["vimeo_audio_queue"] = [
            p for p in d.get("vimeo_audio_queue", []) if p.get("slug") != slug
        ]
        d.setdefault("vimeo_audio_done", {})[slug] = VIMEO_SET_ASIDE_CHALLENGED
        d["vimeo_done"].setdefault(slug, "needs_audio")
        self.state.clear_strikes(f"vimeo-audio|{slug}")
        self.state.bump("vimeo_audio_set_aside")

    # -- WO-2035: one Whisper page per government, none for a covered one
    async def _vimeo_coverage_map(
        self, session: aiohttp.ClientSession
    ) -> Optional[Dict[str, List[str]]]:
        """{gov_id: [slugs of its pages with a good transcript]}, from
        fetch_covered_gov_pages(), cached VIMEO_COVERAGE_CACHE_SECONDS in
        memory and in vimeo_coverage_path. None only when it has never been
        read and the Archive does not answer now."""
        now = time.time()
        if self._vimeo_coverage is None and self.vimeo_coverage_path is not None:
            try:
                raw = json.loads(self.vimeo_coverage_path.read_text())
                self._vimeo_coverage = (float(raw["read_at"]), raw["govs"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        cached = self._vimeo_coverage
        if cached is not None and now - cached[0] < VIMEO_COVERAGE_CACHE_SECONDS:
            return cached[1]
        if now - self._vimeo_coverage_failed_at < VIMEO_COVERAGE_RETRY_SECONDS:
            return cached[1] if cached else None
        try:
            govs = await fetch_covered_gov_pages(session)
        except Exception as e:
            self._vimeo_coverage_failed_at = now
            logger.warning(
                "vimeo-audio could not read the Archive's coverage list (%s: %s)%s",
                type(e).__name__,
                str(e)[:160],
                "; using the last one" if cached else "",
            )
            return cached[1] if cached else None
        self._vimeo_coverage = (now, govs)
        logger.info(
            "vimeo-audio coverage: %d governments have a page with a good transcript",
            len(govs),
        )
        if self.vimeo_coverage_path is not None:
            try:
                self.vimeo_coverage_path.write_text(
                    json.dumps({"read_at": now, "govs": govs})
                )
            except OSError:
                pass
        return govs

    @staticmethod
    def _real_gov_id(item: dict) -> Optional[str]:
        """The page's gov_id when it names a government (real_gov_id())."""
        return real_gov_id(item.get("gov_id"))

    # -- WO-2037: the same rule for the YouTube audio lane
    async def _audio_coverage_index(
        self, session: aiohttp.ClientSession
    ) -> Optional[Tuple[Dict[str, List[str]], Dict[str, str]]]:
        """(covered, gov_of) from fetch_covered_gov_pages(gov_of=...), the
        Archive only (no YouTube request). Cached as the Vimeo list is
        (VIMEO_COVERAGE_CACHE_SECONDS, in memory and in audio_coverage_path;
        a failed read is retried after VIMEO_COVERAGE_RETRY_SECONDS). None
        only when it has never been read and the Archive does not answer."""
        now = time.time()
        if self._audio_coverage is None and self.audio_coverage_path is not None:
            try:
                raw = json.loads(self.audio_coverage_path.read_text())
                self._audio_coverage = (
                    float(raw["read_at"]),
                    raw["govs"],
                    raw["gov_of"],
                )
            except (OSError, ValueError, KeyError, TypeError):
                pass
        cached = self._audio_coverage
        if cached is not None and now - cached[0] < VIMEO_COVERAGE_CACHE_SECONDS:
            return cached[1], cached[2]
        if now - self._audio_coverage_failed_at < VIMEO_COVERAGE_RETRY_SECONDS:
            return (cached[1], cached[2]) if cached else None
        gov_of: Dict[str, str] = {}
        try:
            govs = await fetch_covered_gov_pages(session, gov_of=gov_of)
        except Exception as e:
            self._audio_coverage_failed_at = now
            logger.warning(
                "audio could not read the Archive's coverage list (%s: %s)%s",
                type(e).__name__,
                str(e)[:160],
                "; using the last one" if cached else "",
            )
            return (cached[1], cached[2]) if cached else None
        self._audio_coverage = (now, govs, gov_of)
        logger.info(
            "audio coverage: %d governments have a page with a good transcript"
            " (%d pages with a gov_id read)",
            len(govs),
            len(gov_of),
        )
        if self.audio_coverage_path is not None:
            try:
                self.audio_coverage_path.write_text(
                    json.dumps({"read_at": now, "govs": govs, "gov_of": gov_of})
                )
            except OSError:
                pass
        return govs, gov_of

    async def _audio_apply_coverage(self, session: aiohttp.ClientSession) -> bool:
        """WO-2037: apply_audio_coverage() to the YouTube audio queue, with
        the Archive's coverage list. Runs at the captions lane's hand-off,
        after the start-up requeue, and before each pick. False when the
        list cannot be read at all: the backlog then waits rather than
        spend a download on a government that may be covered."""
        d = self.state.data
        if not d.get("audio_queue") and not d.get("audio_held"):
            return True
        index = await self._audio_coverage_index(session)
        if index is None:
            return False
        out = apply_audio_coverage(d, *index)
        for slug, gov, by in out["dropped"]:
            self.state.bump("audio_dropped_covered")
            logger.info(
                "audio DROPPED  %s -- its government (%s) is covered by /m/%s",
                slug,
                gov,
                by,
            )
        for slug, other in out["held"]:
            logger.info(
                "audio HELD     %s -- /m/%s of the same government is queued",
                slug,
                other,
            )
        for slug in out["released"]:
            logger.info(
                "audio QUEUED   %s -- no other page of its government is queued now",
                slug,
            )
        return True

    def _covered_by(self, coverage: Dict[str, List[str]], gov: str, slug: str) -> str:
        # WO-2089: a depth government is never "covered"; its pages are
        # still queued one at a time (the held rule below is unchanged).
        if gov in self._depth_gov_ids() or slug in self._vimeo_requested:
            return ""
        return next((s for s in coverage.get(gov, []) if s != slug), "")

    def _depth_gov_ids(self) -> set:
        """WO-2089 (Ryan, 2026-12-30): governments the Vimeo lanes take in
        depth, read from DEPTH_GOV_IDS_FILENAME in this drip's state
        directory on every call (no restart needed to change it)."""
        return load_depth_gov_ids(self.state.path.parent / DEPTH_GOV_IDS_FILENAME)

    async def _vimeo_audio_admit(
        self, session: aiohttp.ClientSession, item: dict
    ) -> str:
        """Puts a gated page into the Whisper queue, or says why not: its
        government is covered (dropped), or another page of it is queued
        (held until that one ends). "" when queued. A coverage list that
        cannot be read queues it; the pick checks again."""
        d = self.state.data
        queue = d.setdefault("vimeo_audio_queue", [])
        held = d.setdefault("vimeo_audio_held", [])
        slug = item["slug"]
        if any(p.get("slug") == slug for p in queue + held):
            return ""
        gov = self._real_gov_id(item)
        if gov is not None:
            coverage = await self._vimeo_coverage_map(session)
            by = self._covered_by(coverage or {}, gov, slug)
            if by:
                d.setdefault("vimeo_audio_dropped", {})[slug] = f"covered by {by}"
                self.state.bump("vimeo_audio_dropped")
                return f"its government is covered by /m/{by}"
            other = next(
                (p["slug"] for p in queue if self._real_gov_id(p) == gov), None
            )
            if other and slug not in self._vimeo_requested:
                held.append(item)
                return f"held: /m/{other} of the same government is queued"
        queue.append(item)
        return ""

    async def _vimeo_audio_apply_coverage(self, session: aiohttp.ClientSession) -> bool:
        """Before a pick: drops queued or held pages whose government is now
        covered, keeps one queued page per government (the rest held), and
        queues a held page once its government has none queued. Also drops
        queue entries Whisper already finished. False when the coverage
        list cannot be read at all: the lane then waits rather than spend a
        download on a government that may be covered."""
        coverage = await self._vimeo_coverage_map(session)
        if coverage is None:
            return False
        d = self.state.data
        done = d.setdefault("vimeo_audio_done", {})
        dropped = d.setdefault("vimeo_audio_dropped", {})
        queued_govs: Dict[str, str] = {}
        keep_q: List[dict] = []
        held = list(d.get("vimeo_audio_held") or [])
        for p in d.get("vimeo_audio_queue") or []:
            slug = p.get("slug")
            if slug in done or any(q.get("slug") == slug for q in keep_q):
                continue
            gov = self._real_gov_id(p)
            by = self._covered_by(coverage, gov, slug) if gov else ""
            if by:
                dropped[slug] = f"covered by {by}"
                self.state.bump("vimeo_audio_dropped")
                logger.info(
                    "vimeo-audio DROPPED  %s -- its government (%s) is covered by /m/%s",
                    slug,
                    gov,
                    by,
                )
            elif gov and gov in queued_govs and slug not in self._vimeo_requested:
                held.append(p)
                logger.info(
                    "vimeo-audio HELD     %s -- /m/%s of the same government is queued",
                    slug,
                    queued_govs[gov],
                )
            else:
                if gov:
                    queued_govs[gov] = slug
                keep_q.append(p)
        keep_h: List[dict] = []
        for p in held:
            slug = p.get("slug")
            if slug in done or any(q.get("slug") == slug for q in keep_q + keep_h):
                continue
            gov = self._real_gov_id(p)
            by = self._covered_by(coverage, gov, slug) if gov else ""
            if by:
                dropped[slug] = f"covered by {by}"
                self.state.bump("vimeo_audio_dropped")
                logger.info(
                    "vimeo-audio DROPPED  %s -- its government (%s) is covered by /m/%s",
                    slug,
                    gov,
                    by,
                )
            elif gov and gov not in queued_govs:
                queued_govs[gov] = slug
                keep_q.append(p)
                logger.info(
                    "vimeo-audio QUEUED   %s -- no other page of its government is queued now",
                    slug,
                )
            else:
                keep_h.append(p)
        d["vimeo_audio_queue"] = keep_q
        d["vimeo_audio_held"] = keep_h
        return True

    def _tidy_vimeo_audio_state(self) -> None:
        """WO-2035, once per start: a page Whisper already finished leaves
        the Whisper queue, and is marked done for the caption lane, so
        neither the queue nor the /internal/transcript-wanted list can send
        it to Whisper again. Up to WO-2026 a failed page went back to the
        caption lane, and a build without WO-2021's check queued it again
        (Hamburg MI, 2026-12-14 15:26 -> 19:30)."""
        d = self.state.data
        # WO-2045: the WO-2035 challenge streak is not used any more.
        d.pop("vimeo_headless_challenge_streak", None)
        done = d.setdefault("vimeo_audio_done", {})
        queue = d.setdefault("vimeo_audio_queue", [])
        stale = [p for p in queue if p.get("slug") in done]
        d["vimeo_audio_queue"] = [p for p in queue if p.get("slug") not in done]
        marked = 0
        for slug in done:
            if slug not in d["vimeo_done"]:
                d["vimeo_done"][slug] = "needs_audio"
                marked += 1
            # the caption lane's own set-aside no longer matters
            self.state.clear_strikes(f"vimeo|{slug}")
        logger.info(
            "vimeo-audio start: %d queue entr%s Whisper already finished removed;"
            " %d finished page(s) marked done for the caption lane",
            len(stale),
            "y" if len(stale) == 1 else "ies",
            marked,
        )

    def _retry_later(self, key: str, detail: str) -> None:
        """WO-1991: set one item aside for a few hours without consuming it."""
        self.state.data.setdefault("deferred_until", {})[key] = (
            time.time() + RELOAD_RETRY_SECONDS
        )
        # tick() clears the deferral of an item it counts as handled.
        self.current_item = None
        self.state.bump("youtube_reload_errors")
        logger.warning("retry later %s -- %s", key, detail[:160])
        if self.state.data["today"]["youtube_reload_errors"] == RELOAD_ALERT_AT:
            self._alert(
                f"{RELOAD_ALERT_AT} YouTube '{RELOAD_ERROR_TEXT}' errors today; "
                "check for a yt-dlp update"
            )

    async def _record_add(
        self,
        session: aiohttp.ClientSession,
        url: str,
        src: Optional[str],
        result: str,
    ) -> None:
        """Bookkeeping for one finished add (added, or refused for good)."""
        self.state.data["fed"][url] = result[:200]
        if not result.startswith("[OK]"):
            self.state.bump("fed_skipped")
            if "reject-dead" in result:
                await self._dead_video_followup(
                    session,
                    {"slug": "", "source_url_normalized": src or url, "video_url": url},
                    result,
                )
            return
        self.state.bump("fed_ok")
        slug = slug_from_page_url(result.split("->", 1)[-1].strip())
        if slug and slug not in self.state.data["prefer"]:
            self.state.data["prefer"].append(slug)
        if slug and (self.fed_pages_csv is not None or self._leads_index is not None):
            try:
                export_row = await lookup_recent_page(session, slug) or {"slug": slug}
            except (
                Exception
            ) as e:  # identity lookup is bookkeeping, never a reason to stop
                logger.warning("identity lookup failed for %s: %s", slug, e)
                export_row = {"slug": slug}
            if self._leads_index is not None:
                if export_row.get("gov_id"):
                    self._leads_index.note_page(export_row)
                else:
                    # Added, but its page could not be read back: read the
                    # whole list again before the next lead (WO-2063).
                    self._leads_index = None
            if export_row.get("gov_id"):
                remember_fed_gov_id(self.state.data, slug, export_row["gov_id"])
            if self.fed_pages_csv is None:
                return
            row = fed_page_row(
                export_row,
                queue_url=url,
                source_url=src,
                fed_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            append_fed_page_row(self.fed_pages_csv, row)
            if row["needs_review"]:
                self.state.bump("fed_needs_review")

    async def _read_leads_index(
        self, session: aiohttp.ClientSession
    ) -> Optional[LeadsIndex]:
        """WO-2063: the Archive list, at most VIMEO_COVERAGE_CACHE_SECONDS
        old. None when it was never read and the Archive does not answer."""
        now = time.time()
        cached = self._leads_index
        if cached is not None and now - cached.read_at < VIMEO_COVERAGE_CACHE_SECONDS:
            return cached
        if now - self._leads_index_failed_at < VIMEO_COVERAGE_RETRY_SECONDS:
            return cached
        try:
            self._leads_index = await fetch_leads_index(session)
        except Exception as e:
            self._leads_index_failed_at = now
            logger.warning(
                "leads    could not read the Archive's page list (%s: %s)%s",
                type(e).__name__,
                str(e)[:160],
                "; using the last one" if cached else "; this lane waits",
            )
            return cached
        if LEADS_RESULTS_PATH.exists():
            for line in LEADS_RESULTS_PATH.read_text(encoding="utf-8").splitlines():
                try:
                    pick = json.loads(line)
                except ValueError:
                    continue  # a line cut short by a stop
                self._leads_index.date_from_title(
                    pick.get("picked_video_url"), pick.get("picked_title")
                )
        logger.info(
            "leads    Archive list read: %d governments, %d YouTube channels",
            len(self._leads_index.newest),
            len(self._leads_index.owners),
        )
        return self._leads_index

    async def _add_lead(
        self, session: aiohttp.ClientSession, url: str, gid: str
    ) -> Tuple[str, Optional[float]]:
        """WO-1991 (Ryan, 2026-12-10): a lead's meeting becomes a page on the
        next YouTube turn instead of waiting on the list. Anything that does
        not finish goes to the local buffer, which `advance` folds into the
        queue for the feed lane. Returns (what happened, a sleep on a YouTube
        block or None). WO-2063: what happened is the add's own result line,
        or "not a single video", "already tried", "already waiting" or
        "waiting in the queue"; only the Archive says a page exists."""
        from app.platforms.queue_probe import _dedupe_key, append_queue_line
        from scripts import feed_tier3_auto_transcription as feed
        from scripts.youtube_leads_fetch import single_video_id

        if single_video_id(url) is None:
            return "not a single video", None
        fed = self.state.data["fed"]
        key = _dedupe_key(url)
        tried = [u for u in fed if u == url or _dedupe_key(u) == key]
        if any(not worth_another_try(fed[u]) for u in tried):
            return "already tried", None
        for u in tried:  # else the feed lane would never take it again
            del fed[u]
        if key in waiting_lead_picks(fed)[1]:
            return "already waiting", None
        override = None
        # Without a gov_id the add could only answer NO-OWNER.
        if gid and not self.dry_run:
            wait = self._gate_wait_seconds()
            logger.info("gate     waiting %.0fs before adding this lead", wait)
            await asyncio.sleep(wait)
            try:
                result = await feed._push_if_has_video(
                    session,
                    url,
                    None,
                    gid,
                    probe_sidecar_path=LOCAL_PROBE_SIDECAR_PATH,
                )
            except Exception as e:  # the line must not be lost
                result = f"[FAIL] {type(e).__name__}: {e}"
            logger.info("leads    add %s", result[:180])
            if is_block_text(result):
                override = self._block("blocked_until", "block_level", result)
            elif result.startswith("[OK]") or (
                result.startswith("[SKIP]") and not is_reload_error(result)
            ):
                await self._record_add(session, url, None, result)
                return result[:200], None
        append_queue_line(url, gov_id=gid, queue_path=LOCAL_LEADS_QUEUE_BUFFER)
        return "waiting in the queue", override

    async def lane_feed(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        from scripts import feed_tier3_auto_transcription as feed

        if not QUEUE_FILE.exists():
            return False, None
        fed = self.state.data["fed"]
        # WO-1990: in the Vimeo process (vimeo[,feed]) this lane feeds only
        # Vimeo lines; in the YouTube process it leaves Vimeo lines alone.
        vimeo_only = "vimeo" in self.lanes and not any(
            lane in self.lanes for lane in YOUTUBE_ONLY_LANES
        )
        candidates = youtube_queue_lines(QUEUE_FILE.read_text().splitlines())
        if not vimeo_only:
            seen = {c[1] for c in candidates}
            candidates += [h for h in needs_youtube_lines() if h[1] not in seen]
        todo = [
            t
            for t in candidates
            if t[1] not in fed
            and not self.state.is_deferred(f"feed|{t[1]}")
            and (
                _classify_queue_url(t[1])[1] == "vimeo"
                if vimeo_only
                # WO-1961: with the vimeo lane off, nothing can read a fed
                # Vimeo page's captions, so leave its queue line alone.
                else ("vimeo" in self.lanes or _classify_queue_url(t[1])[1] != "vimeo")
            )
        ]
        if not todo:
            return False, None
        line, url, src = todo[0]
        self.current_item = f"feed|{url}"
        if self.dry_run:
            result = f"[DRY-RUN] would feed {url}"
        else:
            entry = feed.parse_queue_entry(line)
            result = await feed._push_if_has_video(
                session,
                url,
                src,
                entry.gov_id,
                probe_sidecar_path=LOCAL_PROBE_SIDECAR_PATH,
                queue_title=entry.title,
                queue_date=entry.date,
                queue_meeting_body=entry.meeting_body,
            )
        if is_block_text(result):
            return True, self._block("blocked_until", "block_level", result)
        if is_reload_error(result):
            self._retry_later(f"feed|{url}", result)
            return True, None
        await self._record_add(session, url, src, result)
        self.state.data["block_level"] = 0
        logger.info("feed     %s", result[:180])
        return True, None

    async def _direct_backlog_count(self, session: aiohttp.ClientSession) -> int:
        """Cached (DIRECT_BACKLOG_CACHE_SECONDS) count of non-YouTube,
        non-Vimeo pages waiting for a transcript, from GET
        /internal/transcription-backlog -- a full Archive scan
        (list_transcription_backlog_candidates(), see archive/db/crud.py),
        so not something to run on every tick. worker/main.py's
        maybe_generate_batch_auto_jobs() only skips a candidate outright
        when `video_format == "youtube"` -- Vimeo isn't excluded there
        today -- but a Vimeo page's captions can't be fetched from Render
        either (CLAUDE.md: Vimeo is tier 2, same as YouTube, since
        2026-09-26), so it's excluded from this count too rather than
        counted as ready work the cloud worker can't actually finish."""
        from scripts import fetch_youtube_transcripts as fetch

        d = self.state.data
        now = time.time()
        if d.get("direct_backlog_checked_at", 0) + DIRECT_BACKLOG_CACHE_SECONDS > now:
            return d["direct_backlog_count"]
        async with session.get(
            f"{fetch._base_url()}/internal/transcription-backlog",
            headers=fetch._headers(),
            timeout=aiohttp.ClientTimeout(total=120),
        ) as r:
            r.raise_for_status()
            data = await r.json()
        count = sum(
            1
            for p in data.get("pages", [])
            if (p.get("platform") or "") not in ("youtube", "vimeo")
        )
        d["direct_backlog_count"] = count
        d["direct_backlog_checked_at"] = now
        return count

    async def lane_direct(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """WO-1168 (2026-09-29): feeds the tier-3 queue's non-YouTube,
        non-Vimeo lines straight to the Archive from this Mac -- see this
        module's own docstring for why (the GitHub feed can't reach most
        of them). Demand-gated by `_direct_backlog_count()`: returns
        (False, None) -- "not touched" -- whenever the cloud workers
        already have `direct_low_water` or more non-YouTube, non-Vimeo
        pages waiting, so other lanes get a turn and the tick idles as
        normal rather than this lane always winning the race."""
        from scripts import feed_tier3_auto_transcription as feed

        if not QUEUE_FILE.exists():
            self._wait_notes["direct"] = f"no queue file at {QUEUE_FILE.name}"
            return False, None

        render_count = await self._direct_backlog_count(session)
        if render_count >= self.direct_low_water:
            # WO-2023: say so in the drip's "waiting" line (WO-2021)
            checked = self.state.data.get("direct_backlog_checked_at") or 0.0
            self._wait_notes["direct"] = (
                f"Render has {render_count} non-YouTube, non-Vimeo pages to do"
                f" (this lane waits at {self.direct_low_water} or more;"
                f" count read {_clock(checked)})"
            )
            return False, None

        fed = self.state.data["fed"]
        parked = self.state.data["direct_parked"]
        todo = None
        queue_lines = QUEUE_FILE.read_text().splitlines()
        for raw in queue_lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            entry = feed.parse_queue_entry(line)
            url, src, gov_id = entry.url, entry.source_url, entry.gov_id
            if url in fed or url in parked or self.state.is_deferred(f"direct|{url}"):
                continue
            if self.state.is_deferred(f"direct-host|{direct_host_key(url)}"):
                continue  # WO-2000: this host refused a file recently
            keep, _ = _classify_queue_url(url)
            if keep:
                continue  # youtube/vimeo/delegating -- lane_feed's job, not this one
            todo = (url, src, gov_id, entry, line)
            break
        if todo is None:
            summary = direct_queue_summary(
                queue_lines,
                fed=fed,
                parked=set(parked),
                deferred_until=self.state.data.get("deferred_until") or {},
                now=time.time(),
            )
            self._wait_notes["direct"] = direct_wait_note(
                summary,
                DIRECT_HOST_BACKOFF_SECONDS,
                self.state.data.get("direct_host_pacing") or {},
            )
            return False, None

        url, src, gov_id, entry, raw_line = todo
        self.current_item = f"direct|{url}"
        refused_before = len(youtube_fetch_guard.REFUSED)
        if self.dry_run:
            result = f"[DRY-RUN] would feed {url}"
        else:
            result = await feed._push_if_has_video(
                session,
                url,
                src,
                gov_id,
                probe_sidecar_path=LOCAL_PROBE_SIDECAR_PATH,
                queue_title=entry.title,
                queue_date=entry.date,
                queue_meeting_body=entry.meeting_body,
            )
        if feed.needed_youtube(
            result, refused_before, len(youtube_fetch_guard.REFUSED)
        ):
            # WO-1990: this process makes no YouTube request. The line embeds
            # YouTube indirectly, so the YouTube drip's feed lane takes it.
            append_needs_youtube_line(raw_line)
            parked.append(url)
            self.state.bump("direct_handed_to_youtube")
            logger.info("direct   HANDED TO THE YOUTUBE DRIP   %s", url)
            return True, None
        if is_block_text(result):
            return True, self._block("blocked_until", "block_level", result)

        if result.startswith("[RETRY-LATER]"):
            # WO-1993: the host refused for now (Google Drive serving a page
            # instead of a file it serves at other times). Not dead, so not
            # `fed` (advance would drop it) and not parked (never retried):
            # pushed back STRIKE_RETRY_BASE_SECONDS, doubling per repeat.
            n, retry_at = self.state.add_strike(f"direct|{url}", defer_after=1)
            # WO-2000: the whole host waits too, so the next turn goes to
            # another host instead of the next file on this one. WO-2032:
            # for as long as its pacing record says (12, 24, 36 h ...).
            host = direct_host_key(url)
            rec = self._pace_direct_host(url, "refused")
            host_until = self.state.data["deferred_until"][f"direct-host|{host}"]
            # WO-2000: tick() clears the strikes of an item it counts as
            # handled. Before this line it cleared the deferral just set, so
            # the same Drive file was asked for again every turn (3 days,
            # ~1,050 turns, 0 uploads) and the 170 lines on other hosts
            # below it were never reached. _retry_later() does the same.
            self.current_item = None
            self.state.bump("direct_retry_later")
            if n >= DIRECT_RETRY_LATER_PARK_AFTER:
                parked.append(url)
                self.state.clear_strikes(f"direct|{url}")
                self.state.bump("direct_parked")
                logger.info(
                    "direct   PARKED after %d refusals in a row   %s   %s",
                    n,
                    url,
                    result[:180],
                )
                return True, None
            logger.info(
                "direct   RETRY LATER (%s; host %s until %s, %s)   %s   %s",
                time.strftime("%Y-%m-%d %H:%M", time.localtime(retry_at or 0)),
                host,
                time.strftime("%Y-%m-%d %H:%M", time.localtime(host_until)),
                direct_pacing_phrase(rec),
                url,
                result[:180],
            )
            return True, None

        # A [NO-OWNER] line or one route_kept_line() would keep (a
        # YouTube-bot-wall or GitHub-unreachable result) is a real,
        # fixable gap, not a dead line -- park it (skip, don't drop) the
        # same way main() in feed_tier3_auto_transcription.py keeps these
        # in its own queue rotation instead of dropping them.
        # WO-2032: a host that is paced waits its gap after every try. Only
        # an [OK] moves the pacing on; any other result (an ffprobe error, a
        # short clip) leaves phase and gap as they were.
        self._pace_direct_host(url, "ok" if result.startswith("[OK]") else "other")
        if result.startswith("[NO-OWNER]") or feed.route_kept_line(result) is not None:
            parked.append(url)
            self.state.bump("direct_parked")
            logger.info("direct   PARKED   %s", result[:180])
        else:
            fed[url] = result[:200]
            if result.startswith("[OK]"):
                self.state.bump("direct_ok")
                self.state.data["direct_backlog_count"] = max(
                    0, self.state.data.get("direct_backlog_count", 0) - 1
                )
            else:
                self.state.bump("direct_skipped")
            logger.info("direct   %s", result[:180])
        self.state.data["block_level"] = 0
        return True, None

    def _pace_direct_host(self, url: str, outcome: str) -> Optional[dict]:
        """WO-2032: update the host's pacing record after one try and, when
        the host is paced, hold it for the record's gap. Returns the record
        (None for a host that has never refused)."""
        host = direct_host_key(url)
        pacing = self.state.data.setdefault("direct_host_pacing", {})
        old = pacing.get(host)
        now = time.time()
        rec = direct_pacing_after(old, outcome, now)
        if rec is None:
            return None
        pacing[host] = rec
        self.state.data.setdefault("deferred_until", {})[f"direct-host|{host}"] = (
            now + rec["interval_seconds"]
        )
        if outcome == "ok":
            logger.info(
                "direct   %s served a file %s after the try before; now %s",
                host,
                _span(rec["worked_after_seconds"]),
                direct_pacing_phrase(rec),
            )
        elif old and old.get("phase") != rec.get("phase"):
            logger.info("direct   %s pacing: %s", host, direct_pacing_phrase(rec))
        return rec

    async def _dead_video_followup(
        self, session: aiohttp.ClientSession, page: dict, reason: str
    ) -> bool:
        """Record a dead video and, when the government's own page links a
        YouTube channel, that channel's newest streams -- a worklist for a
        human to pick a live meeting from (docs/YOUTUBE_DRIP_IDENTITY_REVIEW.md).
        Returns True when a YouTube request was made."""
        if self.dead_videos_csv is None:
            return False
        source = page.get("source_url_normalized") or ""
        channel_url, candidates, touched = None, [], False
        if source and not any(h in source for h in _YOUTUBE_HOSTS):
            try:
                async with session.get(
                    source,
                    timeout=aiohttp.ClientTimeout(total=30),
                    headers={"User-Agent": "Mozilla/5.0"},
                ) as r:
                    channel_url = find_channel_on_page(await r.text(errors="replace"))
            except Exception as e:
                logger.info("dead-video follow-up: could not read %s (%s)", source, e)
        if channel_url and not self.dry_run:
            touched = True
            # WO-1990: a second YouTube fetch in one turn waits for its own gap.
            await asyncio.sleep(self._gate_wait_seconds())
            try:
                candidates = await asyncio.to_thread(_list_channel_streams, channel_url)
            except Exception as e:
                logger.info(
                    "dead-video follow-up: channel listing failed for %s (%s)",
                    channel_url,
                    e,
                )
        rows = dead_video_rows(
            page, reason, channel_url, candidates, time.strftime("%Y-%m-%dT%H:%M:%S")
        )
        append_rows(self.dead_videos_csv, DEAD_VIDEOS_COLUMNS, rows)
        self.state.bump("dead_videos")
        logger.info(
            "dead     %s -- channel %s, %d candidate(s) recorded",
            page.get("slug") or page.get("video_url"),
            channel_url or "not found",
            len(candidates),
        )
        return touched

    def _get_engine(self):
        if self._engine is None:
            from scripts import transcribe_backlog_locally as tbl
            from worker.transcription_engine import FasterWhisperEngine

            size = self.model_size or tbl._pick_default_model_size()
            threads = (
                self.cpu_threads
                if self.cpu_threads is not None
                else tbl._pick_default_cpu_threads()
            )
            logger.info("loading faster-whisper %s (%s CPU threads)", size, threads)
            self._engine = FasterWhisperEngine(model_size=size, cpu_threads=threads)
        return self._engine

    async def _resting_refresh(self, session: aiohttp.ClientSession) -> bool:
        """WO-2048: rebuild the resting queue from the Archive every
        RESTING_REFRESH_SECONDS (RESTING_RECHECK_BEFORE_JOB_SECONDS when
        pages are queued; it is called only before a job could start): the
        resting backlog rows and the coverage list. A page that stopped resting leaves the queue (the Render
        workers may take it again). False when the Archive could not be
        read; it is read again RESTING_RETRY_READ_SECONDS later."""
        from scripts import fetch_youtube_transcripts as fetch

        d = self.state.data
        now = time.time()
        age = now - float(d.get("resting_checked_at") or 0)
        due = RESTING_REFRESH_SECONDS
        if d.get("resting_queue") and not d.get("resting_read_failed"):
            due = RESTING_RECHECK_BEFORE_JOB_SECONDS
        if age < due:
            return not d.get("resting_read_failed")
        try:
            async with session.get(
                f"{fetch._base_url()}/internal/transcription-backlog",
                headers=fetch._headers(),
                params={"include_resting": "true", "limit": "2000"},
                timeout=aiohttp.ClientTimeout(total=300),
            ) as r:
                r.raise_for_status()
                pages = (await r.json()).get("pages") or []
            covered = await fetch_covered_gov_pages(session)
        except Exception as e:
            d["resting_checked_at"] = (
                now - RESTING_REFRESH_SECONDS + RESTING_RETRY_READ_SECONDS
            )
            d["resting_read_failed"] = True
            logger.warning("resting  could not read the Archive: %s", e)
            return False
        d["resting_read_failed"] = False
        queue, counts = resting_lane_picks(pages, covered, d["resting_done"])
        d["resting_queue"] = queue
        d["resting_checked_at"] = now
        left_out = ", ".join(f"{n} {why}" for why, n in sorted(counts.items()))
        logger.info(
            "resting  queue rebuilt: %d page(s) to try; left out: %s",
            len(queue),
            left_out or "none",
        )
        return True

    async def lane_resting(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """WO-2048 (Ryan, 2026-12-24): Whisper on this Mac for an Archive
        page resting after failed Render jobs, one job at a time, at most
        `resting_per_day` a day. Each page is tried once; a job that raises
        or times out is tried RESTING_MAX_STRIKES times in all."""
        d = self.state.data
        d.setdefault("resting_queue", [])
        d.setdefault("resting_done", {})
        if self._audio_task is not None:
            self._wait_notes["resting"] = (
                f"{len(d['resting_queue'])} queued, a Whisper job is running"
            )
            return False, None
        if self._holding_for_restart("resting"):
            return False, None
        cap = self.resting_per_day
        if d["today"].get("resting_downloads", 0) >= cap:
            self._wait_notes["resting"] = (
                f"{len(d['resting_queue'])} queued, daily cap of {cap} used"
                " (resets at midnight)"
            )
            return False, None
        if not await self._resting_refresh(session):
            self._wait_notes["resting"] = (
                "the Archive's resting list could not be read (tried again in 15 min)"
            )
            return False, None
        picked = d.setdefault("audio_picked_today", [])
        page = next(
            (
                p
                for p in d["resting_queue"]
                if p["slug"] not in d["resting_done"]
                and f"resting|{p['slug']}" not in picked
                and not self.state.is_deferred(f"resting|{p['slug']}")
            ),
            None,
        )
        if page is None:
            n = len(d["resting_queue"])
            self._wait_notes["resting"] = (
                f"{n} queued, all set aside" if n else "queue empty"
            )
            return False, None
        from scripts import transcribe_backlog_locally as tbl

        key = f"resting|{page['slug']}"
        self.state.bump("resting_downloads")
        picked.append(key)
        tries = d.get("strikes", {}).get(key, 0)
        logger.info(
            "resting  START    %s (%s) -- try %d of %d",
            page["slug"],
            page.get("gov_id"),
            tries + 1,
            RESTING_MAX_STRIKES,
        )

        async def job():
            try:
                return await asyncio.wait_for(
                    tbl.process_one(
                        session,
                        self._get_engine(),
                        page,
                        dry_run=self.dry_run,
                        chunk_seconds_override=None,
                        promote=True,
                    ),
                    timeout=self.audio_job_timeout,
                )
            except asyncio.TimeoutError:
                return None

        self._audio_task = asyncio.create_task(job())
        self._audio_job = (page, "resting")
        self.current_item = None
        return True, None

    def _reap_resting(self, task: "asyncio.Task", page: dict) -> Optional[float]:
        """WO-2048: record a finished resting-lane job."""
        d = self.state.data
        slug = page["slug"]
        key = f"resting|{slug}"
        self.current_item = key
        if task.cancelled():
            return None
        exc = task.exception()
        result = None if exc is not None else task.result()
        if exc is not None or result is None:
            what = "resting job raised" if exc is not None else "resting job timed out"
            detail = (
                f"{type(exc).__name__}: {exc}"
                if exc is not None
                else f"over {self.audio_job_timeout / 3600:.0f}h"
            )
            self._item_failed(what, detail, RESTING_MAX_STRIKES + 1)
            if d.get("strikes", {}).get(key, 0) >= RESTING_MAX_STRIKES:
                d["resting_done"][slug] = "failed"
                self.state.clear_strikes(key)
                self.state.bump("resting_failed")
                logger.info("resting  FAILED   %s   %s", slug, detail[:180])
            return None
        status = result["status"]
        detail = " ".join(str(result.get("detail") or "").split())
        d["resting_done"][slug] = status
        d["resting_queue"] = [p for p in d["resting_queue"] if p["slug"] != slug]
        self.state.clear_strikes(key)
        self.state.bump(f"resting_{status}")
        logger.info("resting  %-8s %s   %s", status.upper(), slug, detail[:180])
        if status == "skipped" and detail.startswith(RESTING_NO_WHISPER_SKIP_PREFIXES):
            self.state.bump("resting_downloads", -1)
            logger.info("resting  SLOT-BACK %s   Whisper did not run", slug)
        return None

    async def lane_audio(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """The YouTube turn is the audio download. Whisper then runs in the
        background (WO-1990), so the other lanes keep their turns while it
        works. One audio job at a time."""
        from scripts import transcribe_backlog_locally as tbl

        d = self.state.data
        if self._audio_task is not None:
            return False, None  # Whisper is still busy with the last one
        if self._holding_for_restart("audio"):
            return False, None
        if d["today"].get("audio_downloads", 0) >= self.audio_per_day:
            return False, None
        if d["audio_blocked_until"] > time.time():
            return False, None
        spread = (
            audio_spread_wait(
                float(d.get("audio_last_download_at") or 0),
                time.time(),
                self.audio_per_day,
            )
            if self.audio_spread
            else 0.0
        )
        if spread > 0:
            self._wait_notes["audio"] = (
                f"next download at {_clock(time.time() + spread)}"
                " (the day's downloads are spread out, WO-2087)"
            )
            self._wake_at.append(time.time() + spread)
            return False, None
        requests: List[dict] = []
        if d["today"].get("audio_request_downloads", 0) < self.audio_request_slots:
            requests = await self._audio_requests(session)
        # WO-2037: no download for a government the Archive already covers,
        # and one queued page per government. A reader's request is not
        # checked: a reader asked for that meeting.
        backlog_ok = await self._audio_apply_coverage(session)
        if not backlog_ok:
            self._wait_notes["audio"] = (
                f"{len(d['audio_queue'])} queued, the Archive's coverage list"
                " could not be read (tried again in 15 min)"
            )
        page, source = pick_audio_page(
            requests,
            d["audio_queue"] if backlog_ok else [],
            today=d["today"],
            audio_per_day=self.audio_per_day,
            request_slots=self.audio_request_slots,
            audio_done=d["audio_done"],
            is_deferred=self.state.is_deferred,
            picked_today=d.setdefault("audio_picked_today", []),
        )
        if page is None:
            return False, None
        self.current_item = f"audio|{page['slug']}"
        self.state.bump("audio_downloads")
        d["audio_last_download_at"] = time.time()
        d["audio_picked_today"].append(self.current_item)
        if source == "request":
            self.state.bump("audio_request_downloads")
            # Read the list fresh next time: this one is being worked now.
            self._audio_requests_cache = None

        downloaded = asyncio.Event()

        async def job():
            try:
                return await asyncio.wait_for(
                    tbl.process_one(
                        session,
                        self._get_engine(),
                        page,
                        dry_run=self.dry_run,
                        chunk_seconds_override=None,
                        promote=True,
                        on_youtube_downloaded=downloaded.set,
                        allow_youtube_fallback=True,
                    ),
                    timeout=self.audio_job_timeout,
                )
            except asyncio.TimeoutError:
                # The Whisper thread itself cannot be killed from here and
                # may finish in the background; _reap_audio() strikes the
                # page and pushes it back.
                return None
            finally:
                downloaded.set()

        self._audio_task = asyncio.create_task(job())
        self._audio_job = (page, source)
        waiter = asyncio.ensure_future(downloaded.wait())
        await asyncio.wait(
            {self._audio_task, waiter}, return_when=asyncio.FIRST_COMPLETED
        )
        waiter.cancel()
        # A job that ended before or at the download (a block, a dead video)
        # is recorded now; otherwise Whisper carries on and tick() records it.
        override = self._reap_audio()
        if override is None:
            # WO-2026: tick() clears the strikes of the item a lane touched.
            # Before this line that wiped the strike a raised job had just
            # earned (here, or at the start of the tick that re-picked it),
            # so `item failure 1/2` repeated and AUDIO_MAX_STRIKES was never
            # reached. Strikes now clear only when a job ends with a result
            # (_reap_audio). A block keeps current_item: tick() strikes it.
            self.current_item = None
        return True, override

    def _give_up_audio_if_struck_out(self, page: dict) -> None:
        """WO-2005: an audio job that keeps raising or timing out is
        recorded as failed after AUDIO_MAX_STRIKES tries, so it never
        loops (each retry would cost a download slot)."""
        key = f"audio|{page['slug']}"
        if self.state.data.get("strikes", {}).get(key, 0) < AUDIO_MAX_STRIKES:
            return
        d = self.state.data
        d["audio_queue"] = [p for p in d["audio_queue"] if p["slug"] != page["slug"]]
        d["audio_done"][page["slug"]] = "failed"
        self._alert(
            f"{key} failed {AUDIO_MAX_STRIKES}x; recorded as failed, not retried"
        )

    def _reap_audio(self) -> Optional[float]:
        """Records a finished background audio job. Returns a sleep when the
        job ended on a YouTube block signal (the whole drip pauses, as
        before), else None. Does nothing while the job is still running."""
        task = self._audio_task
        if task is None or not task.done():
            return None
        page, source = self._audio_job
        self._audio_task = None
        self._audio_job = None
        if source == "vimeo":
            return self._reap_vimeo_audio(task, page)
        if source == "resting":
            return self._reap_resting(task, page)
        d = self.state.data
        self.current_item = f"audio|{page['slug']}"
        if task.cancelled():
            return None
        exc = task.exception()
        if exc is not None:
            logger.error(
                "audio job for %s raised %s: %s", page["slug"], type(exc).__name__, exc
            )
            self._item_failed(
                "audio job raised",
                f"{type(exc).__name__}: {exc}",
                STRIKE_DEFER_AFTER_ERRORS,
            )
            self._give_up_audio_if_struck_out(page)
            return None
        result = task.result()
        if result is None:
            self._item_failed(
                "audio job timed out", f"over {self.audio_job_timeout / 3600:.0f}h", 1
            )
            self._give_up_audio_if_struck_out(page)
            return None
        status, detail = (
            result["status"],
            " ".join(str(result.get("detail") or "").split()),
        )
        if status != "ingested" and is_block_text(detail):
            return self._block(
                "audio_blocked_until", "audio_block_level", f"{page['slug']}: {detail}"
            )
        # A reader request may also sit in the backlog queue; drop it there
        # too so it is not downloaded twice.
        d["audio_queue"] = [p for p in d["audio_queue"] if p["slug"] != page["slug"]]
        d["audio_held"] = [
            p for p in d.get("audio_held") or [] if p.get("slug") != page["slug"]
        ]
        d["audio_done"][page["slug"]] = status
        if status == "ingested" and self._audio_coverage is not None:
            # WO-2037: its government is covered now; its other pages still
            # held or queued are dropped at the next pick.
            gov = real_gov_id(
                self._audio_coverage[2].get(page["slug"]) or page.get("gov_id")
            )
            if gov:
                self._audio_coverage[1].setdefault(gov, []).append(page["slug"])
        d["audio_block_level"] = 0
        self.state.clear_strikes(f"audio|{page['slug']}")
        if status == "skipped" and detail.startswith(NO_DOWNLOAD_SKIP_PREFIXES):
            # WO-1992: the page was dropped before any YouTube request, so
            # it must not use up one of the day's download slots.
            self.state.bump("audio_downloads", -1)
            if source == "request":
                self.state.bump("audio_request_downloads", -1)
        self.state.bump("audio_done" if status == "ingested" else "audio_failed")
        logger.info(
            "audio%s %-8s %s -- %s",
            "-req" if source == "request" else "   ",
            status.upper(),
            page["slug"],
            detail[:140],
        )
        return None

    async def drain(self) -> None:
        """Waits for a running audio job and records it (a one-shot run)."""
        task = self._audio_task
        if task is not None:
            await asyncio.wait({task})
            self._reap_audio()
            self.state.save()

    async def _audio_requests(self, session: aiohttp.ClientSession) -> List[dict]:
        """WO-1969: readers' open requests (GET /internal/youtube-audio-
        requests), cached AUDIO_REQUESTS_CACHE_SECONDS. Any failure (the
        Archive not yet deployed with the route, a timeout) is logged and
        read as "no requests", so the backlog lane carries on as before."""
        now = time.time()
        cached = self._audio_requests_cache
        if cached is not None and now - cached[0] < AUDIO_REQUESTS_CACHE_SECONDS:
            return cached[1]
        pages = await self._read_requests(session, "youtube")
        self._audio_requests_cache = (now, pages)
        return pages

    async def _vimeo_requests(self, session: aiohttp.ClientSession) -> List[dict]:
        """WO-2091: _audio_requests() for Vimeo meetings. A reader asked for
        these, so they go before both Vimeo lanes' own pages, and the
        "government already covered" and "one page per government" rules do
        not apply to them (_vimeo_requested)."""
        now = time.time()
        cached = self._vimeo_requests_cache
        if cached is not None and now - cached[0] < AUDIO_REQUESTS_CACHE_SECONDS:
            return cached[1]
        # An Archive without kind=vimeo answers with the YouTube list.
        pages = [
            p
            for p in await self._read_requests(session, "vimeo")
            if p.get("video_format") == "vimeo" and p.get("slug")
        ]
        self._vimeo_requests_cache = (now, pages)
        self._vimeo_requested = {p["slug"] for p in pages}
        return pages

    def _queue_vimeo_requests(self, requests: List[dict]) -> None:
        """Puts a requested page whose captions were already tried at the
        front of the Vimeo Whisper queue, also when it was held or dropped
        for its government. Whisper still gets each page once."""
        d = self.state.data
        queue = d.setdefault("vimeo_audio_queue", [])
        held = d.setdefault("vimeo_audio_held", [])
        whisper_done = d.setdefault("vimeo_audio_done", {})
        front: List[dict] = []
        for p in requests:
            slug = p["slug"]
            tried = d["vimeo_done"].get(slug)
            if slug in whisper_done or tried in ("ingested", "robots_disallowed"):
                continue
            queued = next((q for q in queue + held if q.get("slug") == slug), None)
            if queued is None:
                if not (tried or p.get("captions_tried")):
                    continue  # the caption lane takes it first
                queued = vimeo_audio_item(p)
                logger.info("vimeo-audio QUEUED   %s -- a reader asked for it", slug)
            front.append(queued)
        moved = {p["slug"] for p in front}
        d["vimeo_audio_queue"] = front + [
            p for p in queue if p.get("slug") not in moved
        ]
        d["vimeo_audio_held"] = [p for p in held if p.get("slug") not in moved]
        for slug in moved:
            (d.get("vimeo_audio_dropped") or {}).pop(slug, None)

    async def _read_requests(
        self, session: aiohttp.ClientSession, kind: str
    ) -> List[dict]:
        pages: List[dict] = []
        try:
            from scripts import fetch_youtube_transcripts as fetch

            async with session.get(
                f"{fetch._base_url()}/internal/youtube-audio-requests",
                params={"kind": kind},
                headers=fetch._headers(),
                timeout=aiohttp.ClientTimeout(total=60),
            ) as r:
                r.raise_for_status()
                pages = (await r.json()).get("pages") or []
        except Exception as e:
            logger.warning("%s requests: could not read the list: %s", kind, e)
        return pages

    def _retry_skips(self) -> Callable[[str, str], bool]:
        """WO-2066: the videos a retry passes over: a title dated over 2
        years ago, or a video already tried (unless worth_another_try())."""
        from app.platforms.queue_probe import _dedupe_key

        tried = {
            _dedupe_key(u)
            for u, result in self.state.data["fed"].items()
            if not worth_another_try(result)
        }

        def skip(video_id: str, title: str) -> bool:
            day = title_day(title)
            if day and (date.today() - date.fromisoformat(day)).days > (
                LEADS_COVERED_DAYS
            ):
                return True
            return _dedupe_key(f"https://www.youtube.com/watch?v={video_id}") in tried

        return skip

    async def lane_titles(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """WO-2085: one title and channel lookup per gate turn. Metadata
        only: no captions, no page, nothing queued. A block signature is a
        block like any other lane's, and the video stays in the queue."""
        import csv

        from scripts.youtube_leads_fetch import watch_url, yt_dump

        if not TITLES_QUEUE_PATH.exists():
            return False, None
        done: set = set()
        if TITLES_RESULTS_PATH.exists():
            with TITLES_RESULTS_PATH.open(newline="", encoding="utf-8") as f:
                done = {r["video_id"] for r in csv.DictReader(f)}
        todo = titles_todo(TITLES_QUEUE_PATH.read_text().splitlines(), done)
        if not todo:
            return False, None
        vid = todo[0]
        self.current_item = f"titles|{vid}"
        if self.dry_run:
            logger.info("titles   [DRY] %s", vid)
            return True, None
        data, err = await asyncio.to_thread(yt_dump, watch_url(vid), 1)
        if err == "BLOCK":
            return True, self._block(
                "blocked_until", "block_level", f"titles lane: {vid}"
            )
        row = {k: "" for k in TITLES_RESULT_COLUMNS}
        row["video_id"] = vid
        row["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        if err:
            row["error"] = err[:300]
        else:
            day = str(data.get("upload_date") or "")
            row.update(
                title=data.get("title") or "",
                upload_date=(
                    f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 else day
                ),
                channel=data.get("channel") or data.get("uploader") or "",
                channel_url=data.get("channel_url") or data.get("uploader_url") or "",
            )
        new = not TITLES_RESULTS_PATH.exists()
        with TITLES_RESULTS_PATH.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, TITLES_RESULT_COLUMNS)
            if new:
                w.writeheader()
            w.writerow(row)
        logger.info(
            "titles   %s -- %s (%d left)",
            vid,
            (row["title"] or row["error"])[:120],
            len(todo) - 1,
        )
        return True, None

    async def lane_leads(
        self, session: aiohttp.ClientSession
    ) -> Tuple[bool, Optional[float]]:
        """WO-1027: one row of youtube_channel_leads.csv per tick, Ryan's
        2026-09-25 hand-check spec (scripts/youtube_leads_fetch.py). A pass
        is added as a page on the next turn (_add_lead()).

        WO-2063: "passed" is read from the Archive, never from the verdict.
        A government is skipped while it has a page with a meeting under 2
        years old, or while one of its picks waits in the leads buffer or the
        queue. A refused, failed, misfiled or old pick leaves it open, so its
        next lead is tried. `passed_govs` in leads_progress.json is rewritten
        from the Archive every turn, so wrong entries reopen by themselves.

        WO-2066: once no new lead is left, the lines of
        scripts/youtube_leads_retry.csv get one turn each, under the same
        rules (`done_retries` in leads_progress.json). A retry passes over
        meetings over 2 years old and videos already tried."""
        import csv
        import json

        from scripts.youtube_leads_fetch import process_row

        if not LEADS_QUEUE_CSV.exists():
            return False, None

        progress = {"done_urls": [], "passed_govs": []}
        if LEADS_PROGRESS_PATH.exists():
            progress = json.loads(LEADS_PROGRESS_PATH.read_text())
        done = set(progress["done_urls"])
        done_retries = set(progress.get("done_retries") or [])
        index = await self._read_leads_index(session)
        if index is None:
            self._wait_notes["leads"] = "the Archive's page list could not be read"
            return False, None
        waiting_govs, _ = waiting_lead_picks(self.state.data["fed"])

        with LEADS_QUEUE_CSV.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(line for line in f if not line.startswith("#")))

        row = next(
            (
                r
                for r in rows + leads_retry_rows(rows)
                if (
                    r["retry_key"] not in done_retries
                    if "retry_key" in r
                    else r["channel_url"] not in done
                )
                and not index.covered(r.get("gov_id"))
                and index.gov_key(r.get("gov_id")) not in waiting_govs
                and not self.state.is_deferred(f"leads|{r['channel_url']}")
            ),
            None,
        )
        if row is None:
            return False, None
        self.current_item = f"leads|{row['channel_url']}"

        retry_key = row.get("retry_key")
        extra = {"skip_video": self._retry_skips()} if retry_key else {}

        # WO-1990: in a thread, so Whisper and the other lanes' bookkeeping
        # are not frozen; a second YouTube fetch waits for its own gap.
        verdict = await asyncio.to_thread(
            process_row,
            {**row, "channel_url": clean_lead_url(row["channel_url"])},
            None if self.dry_run else self._gate_sleep,
            partial(index.other_owners, row.get("gov_id")),
            **extra,
        )

        if verdict.verdict == "needs-human" and "block signature" in verdict.reason:
            # A real block: don't consume this row (retry it next time),
            # and pause every lane the same way captions/audio already do.
            return True, self._block(
                "blocked_until", "block_level", f"leads lane: {verdict.reason}"
            )

        if verdict.verdict == "needs-human" and is_reload_error(verdict.reason):
            self._retry_later(f"leads|{row['channel_url']}", verdict.reason)
            return True, None

        override = None
        add_result = None
        if retry_key:
            done_retries.add(retry_key)
        else:
            done.add(row["channel_url"])
        if verdict.verdict == "pass" and verdict.picked_video_url:
            gid = (row.get("gov_id") or "").strip()
            # Before the progress write: a stop in the middle redoes the row.
            add_result, override = await self._add_lead(
                session, verdict.picked_video_url, gid
            )

            index.date_from_title(verdict.picked_video_url, verdict.picked_title)

        # The add may have dropped the list so that it is read again.
        index = self._leads_index or index
        passed_govs = {
            r["gov_id"] for r in rows if r.get("gov_id") and index.covered(r["gov_id"])
        }
        LEADS_PROGRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
        LEADS_PROGRESS_PATH.write_text(
            json.dumps(
                {
                    "done_urls": sorted(done),
                    "passed_govs": sorted(passed_govs),
                    "done_retries": sorted(done_retries),
                }
            )
        )
        with LEADS_RESULTS_PATH.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "channel_url": row["channel_url"],
                        "gov_id": row.get("gov_id"),
                        "government": row.get("government"),
                        "kind": row.get("kind"),
                        "verdict": verdict.verdict,
                        "reason": verdict.reason,
                        "picked_video_url": verdict.picked_video_url,
                        "picked_title": verdict.picked_title,
                        "identity_tier": verdict.identity_tier,
                        "add_result": add_result,
                        "retry": bool(retry_key),
                        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
                )
                + "\n"
            )

        logger.info(
            "leads    %-18s %s -- %s",
            verdict.verdict,
            row.get("government") or row.get("gov_id"),
            verdict.reason[:140],
        )
        return True, override

    async def tick(self, session: aiohttp.ClientSession, status_csv: Path) -> float:
        """One scheduling step. Returns how long to sleep before the next."""
        self.state.rollover(status_csv)
        self._ensure_log_handlers()
        reaping = self._audio_task is not None and self._audio_task.done()
        override = self._reap_audio()
        if reaping:
            # WO-2022: write the finished job down now. Before, the result
            # waited in memory for this tick's lanes to finish, and a
            # restart 23 s after a 2026-12-14 10:33 ingest lost it, so the
            # next start downloaded the same page again.
            self.state.save()
        if override is not None:
            return override
        if "vimeo" in self.lanes and not self._vimeo_tidied:
            self._vimeo_tidied = True
            self._tidy_vimeo_audio_state()
        now = time.time()
        if self.state.data["blocked_until"] > now:
            return self.state.data["blocked_until"] - now
        # WO-2035: sleep() woke this tick early because a Vimeo Whisper job
        # ended. Only the Vimeo Whisper lane runs (its own 5-minute gap paces
        # it); every other lane waits for the turn that was due.
        due, self._turn_due_at = self._turn_due_at, None
        if due is not None and due > now and "vimeo" in self.lanes:
            self._wake_at = []
            self._wait_notes = {}
            try:
                touched, _ = await self.lane_vimeo_audio(session)
            finally:
                self.state.save()
            wake = min(self._wake_at, default=due)
            if not touched and wake < due:
                self._turn_due_at = due
                return max(1.0, wake - now)
            return max(1.0, due - now)
        order: List[Callable] = []
        if "captions" in self.lanes:
            order.append(self.lane_captions)
        # WO-1147: right after captions, before feed -- an arbitrary but
        # reasonable choice (Vimeo shares no request budget with anything
        # else here, so its position doesn't affect pacing correctness);
        # placed here rather than last so it gets a turn before a
        # feed/audio lane with a lot of pending work would otherwise crowd
        # it out on every tick.
        if "vimeo" in self.lanes:
            order.append(self.lane_vimeo)
            # WO-1997: gated Vimeo videos' Whisper path, own daily budget.
            order.append(self.lane_vimeo_audio)
        if "feed" in self.lanes:
            order.append(self.lane_feed)
        # WO-1168: right after feed -- both work the same queue file, and
        # feed (YouTube/Vimeo-shaped lines) should get first look on a
        # tick where both have work, since only the drip Mac can claim
        # those at all.
        if "direct" in self.lanes:
            order.append(self.lane_direct)
        if "resting" in self.lanes:
            order.append(self.lane_resting)
        if "audio" in self.lanes:
            order.append(self.lane_audio)
        # WO-2085: title lookups take a gate turn before leads, which only
        # fill the turns left over. On whenever the YouTube process reads
        # leads, so no new start command is needed; idle while the queue
        # file is empty.
        if "titles" in self.lanes or "leads" in self.lanes:
            order.append(self.lane_titles)
        if "leads" in self.lanes:
            order.append(self.lane_leads)
        lane_error: Optional[Exception] = None
        self._wait_notes = {}
        self._wake_at = []
        try:
            for lane in order:
                self.current_item = None
                self._block_is_not_the_items = False
                try:
                    touched, override = await lane(session)
                except Exception as e:
                    # A failure before any item was picked (the Archive down,
                    # a bad token) is an outage, not a bad item: let safe_tick
                    # pause the whole drip as before. A failure ON an item must
                    # not starve the other lanes, nor retry that same item
                    # first forever (WO-1175).
                    if not self.current_item:
                        # WO-1990: one lane's trouble (say the Archive refusing
                        # one request) must not stop the others.
                        logger.warning(
                            "lane %s failed before picking an item (%s: %s); "
                            "the other lanes carry on",
                            lane.__name__,
                            type(e).__name__,
                            str(e)[:160],
                        )
                        lane_error = lane_error or e
                        continue
                    logger.exception("lane %s raised", lane.__name__)
                    self._item_failed(
                        f"{lane.__name__} {type(e).__name__}",
                        str(e),
                        STRIKE_DEFER_AFTER_ERRORS,
                    )
                    continue
                if override is not None:
                    if not self._block_is_not_the_items:
                        self._item_failed(
                            f"{lane.__name__} blocked",
                            "block signature",
                            STRIKE_DEFER_AFTER_BLOCKS,
                        )
                    return override
                if touched:
                    if self.current_item:
                        self.state.clear_strikes(self.current_item)
                    self._last_wait_line = None
                    return self._gate_wait_seconds()
            if lane_error is not None:
                # Nothing else had work: treat it as an outage and pause.
                raise lane_error
        finally:
            self.state.save()
        # WO-2035: wake when a lane said it can work again (the Vimeo gap),
        # if that is sooner than the usual idle check.
        sleep_for = IDLE_SLEEP_SECONDS
        if self._wake_at:
            sleep_for = min(sleep_for, max(1.0, min(self._wake_at) - time.time()))
        self._log_wait(sleep_for)
        return sleep_for

    async def sleep(self, seconds: float) -> None:
        """WO-2035: the run loop's wait between ticks. In the Vimeo process
        it ends early when the running Vimeo Whisper job finishes, so the
        next job can start once the 5-minute gap allows rather than at the
        next turn (up to 15 minutes later when the drip is idle); the tick
        that follows runs only the Vimeo Whisper lane (see tick())."""
        task = self._audio_task
        job = self._audio_job
        if (
            task is None
            or task.done()
            or job is None
            or job[1] != "vimeo"
            or "vimeo" not in self.lanes
        ):
            await asyncio.sleep(seconds)
            return
        due = time.time() + seconds
        await asyncio.wait({task}, timeout=seconds)
        if task.done() and time.time() < due - 1:
            self._turn_due_at = due

    def _log_wait(self, sleep_for: float) -> None:
        """WO-2021: one line when the drip starts waiting with no lane to
        run, saying what each lane waits on. Repeated idle ticks with the
        same reasons write nothing more, so a quiet hour in the log now
        has an explanation above it. Before WO-2021 the drip slept 15
        minutes at a time with no line at all (Vimeo, 2026-12-15 overnight:
        turns at 06:08, 06:57 and 08:01, nothing in between)."""
        reasons = "; ".join(
            f"{lane}: {note}" for lane, note in sorted(self._wait_notes.items())
        )
        line = f"waiting  no lane has work -- {reasons or 'no lane said why'}"
        if line == self._last_wait_line:
            return
        self._last_wait_line = line
        logger.info(
            "%s; checking again every %.0f min (next %s)",
            line,
            sleep_for / 60,
            _clock(time.time() + sleep_for),
        )

    def turn_is_stuck(self, now: float) -> bool:
        """WO-2061: a turn has run past TURN_STALL_LIMIT_SECONDS, and no
        Whisper job is running (the rule: never stop a drip mid-Whisper)."""
        started = self._turn_started_at
        if started is None or now - started < TURN_STALL_LIMIT_SECONDS:
            return False
        return self._audio_task is None or self._audio_task.done()

    def start_turn_watchdog(self, restart: Callable[[], None]) -> None:
        """WO-2061: a daemon thread that restarts the drip (os.execv, the
        self-update's own restart) when a turn is stuck. It must be a
        thread: a stuck turn holds the event loop's attention forever, so
        nothing on the loop can notice. State is saved every turn, so the
        restart starts from the last finished turn."""

        def watch() -> None:
            while True:
                time.sleep(TURN_WATCHDOG_EVERY_SECONDS)
                now = time.time()
                if not self.turn_is_stuck(now):
                    continue
                minutes = (now - (self._turn_started_at or now)) / 60
                self._alert(
                    f"a turn has run {minutes:.0f} min without finishing "
                    f"(item {self.current_item or 'none'}); restarting the "
                    "drip from its last saved state (WO-2061)"
                )
                restart()
                return

        threading.Thread(target=watch, name="turn-watchdog", daemon=True).start()

    async def safe_tick(
        self, session: aiohttp.ClientSession, status_csv: Path, reraise: bool = False
    ) -> float:
        """tick(), but an exception is a pause, not an exit.

        Confirmed live 2026-09-11: a ClientConnectorError from the captions
        lane's GET against the Archive (a timeout, cleared seconds later)
        escaped to asyncio.run() and ended a process built to run for days.
        Every lane already turns a YouTube block into a returned sleep; this
        catches whatever else a tick raises, logs the traceback and the run
        of consecutive failures, and returns TRANSIENT_ERROR_SLEEP_SECONDS.
        `reraise` (used by --once) lets a one-shot run fail loudly instead.
        """
        self._turn_started_at = time.time()
        try:
            sleep_for = await self.tick(session, status_csv)
        except Exception as e:
            if reraise:
                raise
            self.consecutive_errors += 1
            logger.exception(
                "tick failed (%d in a row): %s: %s -- retrying in %d min",
                self.consecutive_errors,
                type(e).__name__,
                str(e)[:200],
                int(TRANSIENT_ERROR_SLEEP_SECONDS // 60),
            )
            return TRANSIENT_ERROR_SLEEP_SECONDS
        finally:
            self._turn_started_at = None
        if self.consecutive_errors:
            logger.info("tick recovered after %d failure(s)", self.consecutive_errors)
            self.consecutive_errors = 0
        return sleep_for


# --- entry points -----------------------------------------------------------


def needs_youtube_lines() -> List[Tuple[str, str, Optional[str]]]:
    """(raw line, url, source_url) for each line the direct process handed
    over because adding it would touch YouTube."""
    from scripts.feed_tier3_auto_transcription import _parse_queue_line

    if not NEEDS_YOUTUBE_HANDOFF.exists():
        return []
    out = []
    for raw in NEEDS_YOUTUBE_HANDOFF.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            url, src, _gov_id = _parse_queue_line(line)
            out.append((line, url, src))
    return out


def append_needs_youtube_line(line: str) -> None:
    NEEDS_YOUTUBE_HANDOFF.parent.mkdir(parents=True, exist_ok=True)
    with NEEDS_YOUTUBE_HANDOFF.open("a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")


def process_kind(lanes: Tuple[str, ...]) -> str:
    """Which process these lanes make: "direct", "vimeo" or "youtube"."""
    if "direct" in lanes:
        return "direct"
    if "vimeo" in lanes:
        return "vimeo"
    return "youtube"


def check_lane_mix(lanes: Tuple[str, ...]) -> None:
    """WO-1990: only the YouTube process shares the YouTube gate. direct and
    vimeo each run alone (vimeo with its own feed lane), so a slow or failing
    one cannot hold up the gate."""
    s = set(lanes)
    if "resting" in s and "direct" not in s:
        raise SystemExit(
            "--lanes resting runs in the direct process (--lanes direct,resting)"
        )
    if "direct" in s and not s <= {"direct", "resting"}:
        raise SystemExit(
            "--lanes direct must run on its own (optionally with resting), "
            "as its own process (it does not use the YouTube gate)"
        )
    if "vimeo" in s and not s <= {"vimeo", "feed"}:
        raise SystemExit(
            "--lanes vimeo runs on its own (optionally with feed), as its own "
            "process, so it cannot hold up the YouTube gate"
        )


def default_state_dir(kind: str) -> Path:
    return {"direct": DIRECT_STATE_DIR, "vimeo": VIMEO_STATE_DIR}.get(
        kind, DEFAULT_STATE_DIR
    )


def seed_new_state(state: "State", kind: str) -> None:
    """First start of a direct or Vimeo process: carry over what the combined
    drip already did, so nothing is done twice."""
    src = DEFAULT_STATE_DIR / "state.json"
    if kind == "youtube" or state.path.exists() or not src.exists():
        return
    old = json.loads(src.read_text())
    if kind == "direct":
        state.data["fed"] = dict(old.get("fed", {}))
        state.data["direct_parked"] = list(old.get("direct_parked", []))
        state.data["direct_backlog_count"] = old.get("direct_backlog_count", 0)
        state.data["direct_backlog_checked_at"] = old.get(
            "direct_backlog_checked_at", 0.0
        )
    else:
        state.data["fed"] = {
            u: v for u, v in old.get("fed", {}).items() if "vimeo" in u
        }
        state.data["vimeo_done"] = dict(old.get("vimeo_done", {}))
    state.save()


def sibling_fed_urls() -> set:
    """Lines the direct and Vimeo processes already added, so `advance`
    drops them from the queue file too."""
    urls: set = set()
    for d in (DIRECT_STATE_DIR, VIMEO_STATE_DIR):
        p = d / "state.json"
        if p.exists():
            try:
                urls |= set(json.loads(p.read_text()).get("fed", {}))
            except (OSError, ValueError):
                pass
    return urls


async def seed_audio_from_site(session: aiohttp.ClientSession, state: State) -> int:
    """Queue every on-site YouTube page already carrying the captions-disabled
    marker, from GET /internal/export/pages (paged, no YouTube calls)."""
    from scripts import fetch_youtube_transcripts as fetch

    have = audio_known_slugs(state.data)
    added, after = 0, None
    while True:
        params = {"has_transcript": "false", "limit": "500"}
        if after:
            params["after_id"] = str(after)
        async with session.get(
            f"{fetch._base_url()}/internal/export/pages",
            headers=fetch._headers(),
            params=params,
            timeout=aiohttp.ClientTimeout(total=300),
        ) as r:
            r.raise_for_status()
            data = await r.json()
        for row in data.get("pages", []):
            page = audio_page_from_export_row(row)
            if page and page["slug"] not in have:
                state.data["audio_queue"].append(page)
                have.add(page["slug"])
                added += 1
        after = data.get("next_after_id")
        if not after or not data.get("pages"):
            break
    state.save()
    return added


async def requeue_stuck_audio_on_start(
    session: aiohttp.ClientSession, state: State, state_dir: Path
) -> List[Tuple[str, str]]:
    """WO-2005: on start, move pages the captions lane already tried, and
    Whisper can fix, into the audio queue (requeue_stuck_for_audio()), and
    give pages with only non-English captions back to the captions lane
    once (reset_for_caption_retry()). WO-2029: also queue pages saved
    with captions in a language the government does not meet in, once the
    Archive wants them again (requeue_misheard_for_audio()). Returns
    (added, reset). Reads the Archive's two YouTube lists and this drip's own logs; makes
    no YouTube request. Safe to run on every start: a page already queued
    or tried by Whisper is left alone."""
    from scripts import fetch_youtube_transcripts as fetch

    pages = list(await fetch._get_wanted(session))
    async with session.get(
        f"{fetch._base_url()}/internal/transcription-backlog",
        headers=fetch._headers(),
        params={"include_resting": "true"},
        timeout=aiohttp.ClientTimeout(total=300),
    ) as r:
        r.raise_for_status()
        pages += (await r.json()).get("pages") or []
    logs = sorted(state_dir.glob("stdout_*.log")) + [state_dir / "drip.log"]
    details = caption_details_from_logs(logs)
    details.update(state.data.get("captions_detail") or {})
    audio_reset = reset_for_audio_retry(
        state.data, pages, audio_details_from_logs(logs)
    )
    if audio_reset:
        logger.info(
            "gave %d page(s) skipped before any download one more audio try "
            "(WO-2010): %s",
            len(audio_reset),
            ", ".join(audio_reset),
        )
    added = requeue_stuck_for_audio(state.data, pages, details)
    added += requeue_misheard_for_audio(state.data, pages, details)
    retry = reset_for_caption_retry(state.data, details)
    state.save()
    return added, retry


class _VimeoJobOutcome:
    """WO-2035: what one Vimeo Whisper job returns: process_one()'s result
    (None on a timeout, the exception if it raised), the Vimeo requests it
    made (vimeo.record_vimeo_requests()), the media refusals logged during
    it, and when it started."""

    def __init__(self, result, requests: list, refused: List[str], started: float):
        self.result = result
        self.requests = requests
        self.refused = refused
        self.started = started


class _VimeoMediaRefusals(logging.Handler):
    """WO-2035: collects the HTTP status of each Vimeo media request that
    ffprobe or ffmpeg logged as refused ("Server returned 401 Unauthorized",
    the 2026-12-17 04:14 text, or "HTTP error 403"). Only lines naming a
    Vimeo URL count, so another host's refusal in the same process does
    not."""

    def __init__(self, out: List[str]):
        super().__init__(level=logging.DEBUG)
        self.out = out

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        if "vimeo" not in msg.lower():
            return
        m = _VIMEO_MEDIA_REFUSAL_RE.search(msg)
        if m:
            self.out.append(m.group(1))


def _vimeo_video_key(page: dict) -> str:
    """WO-2045: the Vimeo video id of a page (from its video_url, else its
    source URL), the key of `vimeo_headless_passed`. The slug when neither
    names a Vimeo video."""
    from app.platforms.vimeo import parse_vimeo_video

    for url in (page.get("video_url"), page.get("source_url_normalized")):
        parsed = parse_vimeo_video(url or "")
        if parsed:
            return parsed[0]
    return f"slug:{page.get('slug')}"


DEPTH_GOV_IDS_FILENAME = "depth_gov_ids.txt"


def load_depth_gov_ids(path: Path) -> set:
    """WO-2089: one gov_id per line; blank lines and '#' comments ignored.
    A missing or unreadable file means no depth governments."""
    try:
        text = path.read_text()
    except OSError:
        return set()
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(line)
    return out


def vimeo_audio_item(page: dict) -> dict:
    """The fields transcribe_backlog_locally.process_one() and its ingest
    need (WO-1997), gov_id included when the Archive sent one."""
    item = {
        "slug": page["slug"],
        "platform": page.get("platform") or "vimeo",
        "external_id": page.get("external_id"),
        "source_url_normalized": page.get("source_url_normalized"),
        "video_url": page.get("video_url"),
        "video_format": "vimeo",
    }
    if page.get("gov_id"):
        item["gov_id"] = page["gov_id"]
    return item


def resting_lane_picks(
    pages: List[dict],
    covered: Dict[str, List[str]],
    done: Dict[str, str],
) -> Tuple[List[dict], Dict[str, int]]:
    """WO-2048: (queue, counts) for the resting lane from the Archive's
    backlog rows. A page is queued when it rests after failed Render jobs
    (rule "job_history"; a "local_transcript" page was already tried on a
    Mac), no other lane owns its host (RESTING_OTHER_LANES), it has a real
    gov_id, that government is not covered, and no earlier page of the same
    government is queued. A page this lane already tried (`done`) is never
    queued again. counts says how many pages each reason left out."""
    from urllib.parse import urlparse

    queue: List[dict] = []
    counts: Dict[str, int] = {}
    govs: set = set()

    def skip(reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    for p in pages:
        resting = p.get("resting") or {}
        slug = p.get("slug")
        if not resting or not slug:
            continue
        if resting.get("rule") != "job_history":
            skip("already tried on a Mac")
            continue
        if slug in done:
            skip("tried by this lane")
            continue
        hosts = " ".join(
            (urlparse(u or "").hostname or "")
            for u in (p.get("video_url"), p.get("source_url_normalized"))
        ).lower()
        platform = str(p.get("platform") or "").lower()
        if any(w == platform or w in hosts for w in RESTING_OTHER_LANES):
            skip("another lane's host")
            continue
        gov = p.get("gov_id")
        if not gov or gov.startswith("rtr:unknown"):
            skip("no government")
            continue
        if gov in covered:
            skip("government covered")
            continue
        if gov in govs:
            skip("second page of a government")
            continue
        govs.add(gov)
        item = {
            k: p.get(k)
            for k in (
                "slug",
                "platform",
                "external_id",
                "source_url_normalized",
                "video_url",
                "video_format",
            )
        }
        item["gov_id"] = gov
        queue.append(item)
    return queue, counts


async def fetch_covered_gov_pages(
    session: aiohttp.ClientSession,
    *,
    page_size: int = 500,
    gov_of: Optional[Dict[str, str]] = None,
) -> Dict[str, List[str]]:
    """WO-2035: {gov_id: up to 2 slugs} for every government with at least
    one Archive page whose default transcript is good. "Good" is the
    Archive's own rule, reused, not a new one: the default version has
    content (GET /internal/export/pages?has_transcript=true, the same filter
    crud.list_pages_for_export() applies) and none of the not-good warning
    markers (crud._has_real_warning_free_transcript(), the check
    _has_good_transcript() and the Render workers' candidate search make).
    Two slugs per government are enough to say "covered by another page"
    for any one page. Light rows only (no segments); about 20 requests on
    2026-12-17. Raises on any failed request; the caller keeps its last
    read.

    WO-2037: with `gov_of` (a dict), it is also filled with {slug: gov_id}
    for every Archive page that has one: the pages walked above, then the
    pages with no transcript (has_transcript=false, a second walk). The
    YouTube audio lane needs it because its queue entries mostly carry no
    gov_id. "Covered" is decided from the first walk only, as before."""
    from archive.db.crud import _has_real_warning_free_transcript
    from scripts import fetch_youtube_transcripts as fetch

    govs: Dict[str, List[str]] = {}
    walks = ("true",) if gov_of is None else ("true", "false")
    for has_transcript in walks:
        after = 0
        while True:
            async with session.get(
                f"{fetch._base_url()}/internal/export/pages",
                params={
                    "after_id": after,
                    "limit": page_size,
                    "has_transcript": has_transcript,
                },
                headers=fetch._headers(),
                timeout=aiohttp.ClientTimeout(total=120),
            ) as r:
                r.raise_for_status()
                body = await r.json()
            for p in body.get("pages") or []:
                if gov_of is not None and p.get("gov_id") and p.get("slug"):
                    gov_of[p["slug"]] = p["gov_id"]
                if has_transcript == "true":
                    _note_covered(govs, p, _has_real_warning_free_transcript)
            after = body.get("next_after_id")
            if not after:
                break
    return govs


def _note_covered(govs: Dict[str, List[str]], p: dict, good_warnings) -> None:
    """fetch_covered_gov_pages()'s rule for one export row: its government
    is covered when its default version has segments and no not-good
    warning marker (`good_warnings` is crud._has_real_warning_free_transcript).
    Two slugs per government are kept."""
    gov = p.get("gov_id")
    default = next((v for v in p.get("versions") or [] if v.get("is_default")), None)
    if (
        not gov
        or default is None
        or not (default.get("segment_count") or 0)
        or not good_warnings(default.get("transcript_warnings"))
    ):
        return
    slugs = govs.setdefault(gov, [])
    if len(slugs) < 2:
        slugs.append(p["slug"])


def fold_queue_buffer(local_path: Path, tracked_path: Path) -> Optional[int]:
    """Moves a local queue-line buffer into its tracked file through
    append_queue_line() (deduped, every column kept), then deletes the
    buffer. None when there is no buffer."""
    from app.platforms.queue_probe import append_queue_line, parse_queue_entry

    if not local_path.exists():
        return None
    folded = 0
    for line in local_path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry = parse_queue_entry(line)
        if append_queue_line(
            entry.url,
            entry.source_url,
            gov_id=entry.gov_id or "",
            title=entry.title or "",
            date=entry.date or "",
            meeting_body=entry.meeting_body or "",
            queue_path=tracked_path,
        ):
            folded += 1
    local_path.unlink()
    return folded


async def advance(state: State) -> None:
    from scripts import fetch_youtube_transcripts as fetch

    lines = QUEUE_FILE.read_text().splitlines()
    kept, dropped = advance_queue_lines(
        lines, set(state.data["fed"]) | sibling_fed_urls()
    )
    QUEUE_FILE.write_text("\n".join(kept) + ("\n" if kept else ""))
    remaining = sum(
        1 for line in kept if line.strip() and not line.strip().startswith("#")
    )
    print(f"dropped {dropped} fed line(s); {remaining} remaining")

    folded = fold_probe_sidecar(LOCAL_PROBE_SIDECAR_PATH, DEFAULT_SIDECAR_PATH)
    clear_local_probe_sidecar(LOCAL_PROBE_SIDECAR_PATH)
    print(
        f"folded {folded} new probe row(s) from the local buffer into "
        f"{DEFAULT_SIDECAR_PATH.name}; local buffer cleared"
    )

    leads_folded = 0
    if LOCAL_LEADS_QUEUE_BUFFER.exists():
        from app.platforms.queue_probe import append_queue_line

        for line in LOCAL_LEADS_QUEUE_BUFFER.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            from app.platforms.queue_probe import parse_queue_entry

            entry = parse_queue_entry(line)
            if append_queue_line(
                entry.url,
                entry.source_url,
                gov_id=entry.gov_id or "",
                title=entry.title or "",
                date=entry.date or "",
                meeting_body=entry.meeting_body or "",
                queue_path=QUEUE_FILE,
            ):
                leads_folded += 1
        LOCAL_LEADS_QUEUE_BUFFER.unlink()
        print(
            f"folded {leads_folded} new leads-lane queue line(s) from the local "
            f"buffer into {QUEUE_FILE.name}; local buffer cleared"
        )

    robots_folded = fold_queue_buffer(
        LOCAL_ROBOTS_DISALLOWED_BUFFER, ROBOTS_DISALLOWED_QUEUE
    )
    if robots_folded is not None:
        print(
            f"folded {robots_folded} robots-disallowed Vimeo line(s) into "
            f"{ROBOTS_DISALLOWED_QUEUE.name}; local buffer cleared"
        )

    async with aiohttp.ClientSession() as session:
        try:
            async with session.post(
                f"{fetch._base_url()}/internal/tier3-queue-remaining",
                params={"remaining": remaining},
                headers=fetch._headers(),
                timeout=aiohttp.ClientTimeout(total=30),
            ) as r:
                print(f"reported remaining={remaining} to the Archive ({r.status})")
        except Exception as e:
            print(f"[WARN] could not report queue depth: {e}")


def _run_check_lines(args) -> None:
    """--check-lines / `check-lines <file>`: print keep/skip for every real
    line in a queue-shaped file with no network call and no lock -- a dry
    run of the feed lane's own filter (`youtube_queue_lines()`), for
    confirming a platform change (e.g. WO-367 adding "boarddocs" to
    YOUTUBE_DELEGATING_PLATFORMS) actually moves a real line from skip to
    keep before it ever reaches the drip Mac."""
    from app.platforms import register_all_finders

    register_all_finders()
    path = Path(args.check_lines_file or QUEUE_FILE)
    lines = path.read_text().splitlines()
    for line, verdict, detail in check_lines(lines):
        print(f"{verdict:4s} {detail:40s} {line}")


async def run(args) -> None:
    if args.command == "check-lines":
        _run_check_lines(args)
        return
    lanes = tuple(name.strip() for name in args.lanes.split(",") if name.strip())
    check_lane_mix(lanes)
    kind = process_kind(lanes)
    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir(kind)
    spacing = (
        args.spacing_seconds if args.spacing_seconds is not None else SPACING_SECONDS
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = open(state_dir / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(
            "another youtube_drip is already running on this machine -- one per address, see the runbook"
        )
    global _DRIP_FILE_HANDLER
    _DRIP_FILE_HANDLER = logging.FileHandler(state_dir / "drip.log")
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout), _DRIP_FILE_HANDLER],
    )
    state = State(state_dir / "state.json")
    seed_new_state(state, kind)
    status_csv = state_dir / "daily_status.csv"

    if args.command == "advance":
        await advance(state)
        return

    from app.platforms import register_all_finders

    register_all_finders()
    if kind != "youtube":
        # WO-1990: only the YouTube process may touch YouTube.
        youtube_fetch_guard.install()
    drip = Drip(
        state,
        dry_run=args.dry_run,
        lanes=lanes,
        audio_per_day=args.audio_per_day,
        audio_spread=not args.no_audio_spread,
        spacing=spacing,
        model_size=args.model_size,
        cpu_threads=args.cpu_threads,
        direct_low_water=args.direct_low_water,
        vimeo_audio_per_day=args.vimeo_audio_per_day,
        vimeo_audio_gap=args.vimeo_audio_gap_seconds,
        resting_per_day=args.resting_per_day,
    )
    drip.vimeo_coverage_path = state_dir / "vimeo_coverage.json"
    drip.audio_coverage_path = state_dir / "audio_coverage.json"
    drip.fed_pages_csv = state_dir / "fed_pages.csv"
    drip.dead_videos_csv = state_dir / "dead_videos.csv"
    drip.alerts_path = state_dir / "alerts.log"
    updater = make_self_updater(args, drip, state_dir)
    async with aiohttp.ClientSession() as session:
        if args.seed_audio_from_site:
            logger.info(
                "seeded %d captions-disabled page(s) into the audio queue",
                await seed_audio_from_site(session, state),
            )
        if "audio" in lanes and kind == "youtube":
            try:
                added, retry = await requeue_stuck_audio_on_start(
                    session, state, state_dir
                )
                logger.info(
                    "gave %d page(s) with only non-English captions back to "
                    "the captions lane (WO-2005)",
                    len(retry),
                )
                by_reason: Dict[str, int] = {}
                for _slug, reason in added:
                    by_reason[reason] = by_reason.get(reason, 0) + 1
                logger.info(
                    "queued %d already-tried page(s) for audio (WO-2005): %s",
                    len(added),
                    ", ".join(f"{k}={v}" for k, v in sorted(by_reason.items()))
                    or "none",
                )
                # WO-2037: drop what the requeue added for a covered
                # government, and keep one queued page per government.
                await drip._audio_apply_coverage(session)
                state.save()
            except Exception as e:  # the Archive may be slow; the drip still runs
                logger.warning(
                    "could not queue already-tried pages for audio: %s: %s",
                    type(e).__name__,
                    e,
                )
        logger.info(
            "drip start: lanes=%s spacing=%.0fs audio/day=%d dry_run=%s state=%s%s"
            " code=%s self-update=%s",
            ",".join(lanes),
            spacing,
            args.audio_per_day,
            args.dry_run,
            state_dir,
            (
                f" vimeo-audio gap={args.vimeo_audio_gap_seconds:.0f}s"
                f" cap={args.vimeo_audio_per_day or 'none'}"
            )
            if "vimeo" in lanes
            else "",
            updater.code_commit[:8] if updater else "?",
            "on" if updater else "off",
        )
        if not args.once and not args.dry_run:
            from scripts.drip_self_update import restart_process

            drip.start_turn_watchdog(restart_process)
        while True:
            sleep_for = await drip.safe_tick(session, status_csv, reraise=args.once)
            if args.once:
                await drip.drain()
                return
            await drip.sleep(sleep_for)
            if updater is not None:
                await between_turns(updater, drip)


def make_self_updater(args, drip: "Drip", state_dir: Path):
    """WO-2047: the self-update helper for a long-running drip, or None
    (--no-self-update, --once, --dry-run, or not run from a worktree root)."""
    if args.no_self_update or args.once or args.dry_run:
        return None
    if not drip_self_update.is_worktree_root(REPO_ROOT):
        logger.warning(
            "self-update off: %s is not the top of a git worktree", REPO_ROOT
        )
        return None
    try:
        return drip_self_update.SelfUpdater(
            REPO_ROOT,
            log=logger.info,
            alert=drip._alert,
            stamp_path=state_dir / "code.json",
        )
    except Exception as e:  # never stop the drip over this
        logger.warning("self-update off: %s: %s", type(e).__name__, e)
        return None


async def between_turns(updater, drip: "Drip") -> None:
    """WO-2047: after a turn's wait, before the next turn (the state was
    saved at the end of the tick). Fetch and update at most once an hour
    (one drip does it, under the shared lock); restart on new code only at
    a safe point. While a Whisper job runs, no new one starts, so the
    restart follows that job."""
    try:
        result = await asyncio.to_thread(updater.check)
    except Exception as e:
        logger.warning("self-update check failed: %s: %s", type(e).__name__, e)
        return
    if not result.restart:
        drip.hold_new_jobs = False
        return
    if not drip.safe_to_restart():
        if not drip.hold_new_jobs:
            logger.info(
                "self-update: new code at %s (%s); restarting after the running"
                " Whisper job, no new job starts meanwhile",
                result.head[:8],
                ", ".join(result.restart[:5]),
            )
        drip.hold_new_jobs = True
        return
    drip.state.save()
    updater.restart()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "advance", "check-lines"],
        help=(
            "run (default) = the drip; advance = drop fed lines from the queue "
            "file for a PR; check-lines = print keep/skip per line in "
            "--check-lines-file (default: the tier-3 queue file) with no "
            "network call, no lock -- a dry run of the feed lane's own filter"
        ),
    )
    p.add_argument(
        "--check-lines-file",
        default=None,
        help="check-lines only: path to a queue-shaped file (default: the tier-3 queue file)",
    )
    p.add_argument(
        "--state-dir",
        default=None,
        help=(
            "default: ~/.rtr/youtube_drip, or ~/.rtr/direct_drip / "
            "~/.rtr/vimeo_drip for a direct / vimeo process"
        ),
    )
    p.add_argument(
        "--lanes",
        default="captions,feed,audio",
        help=(
            "comma-separated subset of captions,feed,audio,leads,titles,vimeo,direct,"
            "resting -- vimeo (WO-1147), direct (WO-1168) and resting (WO-2048,"
            " with direct only) are opt-in and NOT in "
            "the default, since each is a new lane Ryan should add "
            "explicitly the first time it's wanted (e.g. "
            "--lanes captions,feed,audio,vimeo,direct)"
        ),
    )
    p.add_argument(
        "--spacing-seconds",
        type=float,
        default=None,
        help=(
            f"gap between turns (default {SPACING_SECONDS:.0f}s, "
            "the same for every process)"
        ),
    )
    p.add_argument("--audio-per-day", type=int, default=AUDIO_DOWNLOADS_PER_DAY)
    p.add_argument(
        "--no-audio-spread",
        action="store_true",
        help=(
            "WO-2087: let the audio lane make the day's downloads back to back"
            " instead of one every 24 h / --audio-per-day"
        ),
    )
    p.add_argument(
        "--resting-per-day",
        type=int,
        default=RESTING_PER_DAY,
        help=(
            "resting lane only (WO-2048): Whisper jobs a day for Archive pages"
            f" resting after failed Render jobs (default {RESTING_PER_DAY})"
        ),
    )
    p.add_argument(
        "--vimeo-audio-gap-seconds",
        type=float,
        default=VIMEO_AUDIO_MIN_GAP_SECONDS,
        help=(
            "vimeo lane only (WO-2035): at least this long between two Vimeo "
            "media download attempts, from the previous attempt's start "
            f"(default {VIMEO_AUDIO_MIN_GAP_SECONDS:.0f}s)"
        ),
    )
    p.add_argument(
        "--vimeo-audio-per-day",
        type=int,
        default=VIMEO_AUDIO_DOWNLOADS_PER_DAY,
        help=(
            "vimeo lane only (WO-1997): an optional daily cap on Vimeo Whisper "
            "jobs, separate from --audio-per-day. Default since WO-2035: no "
            "cap (the gap above is the limit)"
        ),
    )
    p.add_argument(
        "--direct-low-water",
        type=int,
        default=DEFAULT_DIRECT_LOW_WATER,
        help=(
            "direct lane only: feed while fewer than this many non-YouTube, "
            "non-Vimeo pages are waiting for a transcript "
            "(GET /internal/transcription-backlog)"
        ),
    )
    p.add_argument(
        "--model-size",
        default=None,
        help="Whisper model for the audio lane (default: sized from RAM)",
    )
    p.add_argument("--cpu-threads", type=int, default=None)
    p.add_argument(
        "--seed-audio-from-site",
        action="store_true",
        help="on start, queue every on-site page already marked captions-disabled",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--once", action="store_true", help="one scheduling step, then exit")
    p.add_argument(
        "--no-self-update",
        action="store_true",
        help=(
            "WO-2047: do not fetch origin/main, update this worktree or "
            "restart on new code (on by default for a long-running drip)"
        ),
    )
    return p


if __name__ == "__main__":
    asyncio.run(run(build_parser().parse_args()))

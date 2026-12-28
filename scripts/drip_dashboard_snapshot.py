#!/usr/bin/env python3
"""WO-1994 / WO-1999: read-only snapshot of the transcription lanes and their
queues, for the "Drip lanes and queues" dashboard (a claude.ai Data artifact).

WO-1999 words (Ryan's):
  - A LANE is a group of queues that share one bottleneck.
  - A meeting appears in exactly one queue, so in exactly one lane.
  - The dashboard's total of queued meetings equals the real number of
    distinct meetings in our queues (meta.json's "reconcile" proves it).

What it reads (never writes to any of these):
  - ~/.rtr/{youtube,vimeo,direct}_drip/drip.log and state.json
    (the three drip processes started from scripts/youtube_drip.py)
  - the tier-3 queue and the long-meetings file as they are on origin/main
  - ~/.rtr/youtube_drip/leads_queue.csv and leads_progress.json
  - the Archive's read-only GET /internal/transcription-queue-stats,
    GET /internal/transcription-backlog (?include_resting=true, WO-2001)
    and GET /internal/transcript-wanted (YouTube, and ?platform=vimeo),
    the lists the captions and Vimeo lanes really read (token from the
    drip worktree's .env; the token is never printed)
  - `ps`, for which drips run and with what --spacing-seconds

What it writes: four JSON files under --out (default ~/.rtr/dashboard/):
  lanes.json   one row per lane: bottleneck, capacity, work done, light
  hourly.json  one row per (hour, lane, step, outcome) for the last 24 hours
  queues.json  one row per queue: lane, unit, waiting now and 24 hours ago
  meta.json    when it ran, what it could not read, and the reconciliation
and appends one line per run to history.jsonl, which is where "24 hours
ago" comes from. When testing, always pass --out to a scratch folder.

WO-2004 (grading after a restart): when a drip restarted inside the 24
hours ("drip start" in its log), each of its lanes also carries the same
measures over the time since the restart (since_restart_*), and its light
is graded on those once the restart is MIN_RESTART_HOURS old; light_window
and light_reason say which. A block ends at the next restart. Capacities
come from the running process's own flags (--spacing-seconds,
--audio-per-day, --vimeo-audio-per-day), else the drip's constants. A
YouTube lead's second fetch is a turn, and a leads verdict is keyed by its
channel URL (from leads_results.jsonl), not its government.

WO-2025 (hours a lane could not work): a "vimeo GATED" turn (the video
handed to Whisper) is useful work, not a repeat. The drip's own "waiting"
lines (WO-2021) say when the Vimeo lanes had nothing they could do (every
item left set aside, until the drip's next check after it comes back);
those stretches are left out of the hours they are graded on. The two
YouTube audio lane is graded on downloads made against its daily cap: the
hours after the day's cap was used are left out, and a day whose cap was
used expects only the slots it had left. Each lane row lists the
stretches left out as "not_workable", which drip_diagnose.py reads.

WO-2035 (the Vimeo audio lane has no daily cap): its limit is a gap of at
least --vimeo-audio-gap-seconds (default 300) between Vimeo turns, and one
Whisper job at a time. It is graded on how much of the time it could work
was spent running a job or waiting out that gap after a start ("vimeo-audio
START" lines). Time it waited out a longer gap (a turn with many requests),
a Vimeo block, or an empty queue is left out.

WO-2047 (old code): a drip's lanes turn yellow when the drip worktree lacks
a commit of origin/main that is over BEHIND_LIMIT_HOURS (24) old, or when
the process runs older code than the worktree: new code has waited over
RESTART_PENDING_LIMIT_HOURS for its restart (from the drip's own code.json),
or, for a drip with no code.json, its process started before the
worktree's last change to code. `code_checks` on the lane row says which.

It makes no request to YouTube or Vimeo: it installs
scripts/youtube_fetch_guard before importing the drip's own line classifier.

Which queue a meeting is counted in (PRECEDENCE, first match wins). This is
the order a meeting really flows, read backwards: a meeting is counted at
the furthest step it has reached.
  1. YouTube audio queue (on this Mac): the drip will download its audio.
     Then the Vimeo audio queue and (WO-2048) the resting pages queued for
     Whisper on this Mac (the direct drip's resting_queue).
  2. An Archive page waiting for a transcript, by what can take it
     (video_format, the same field the lanes and the Render worker read):
     YouTube pages (never tried / stuck), Vimeo pages, then pages the
     Render workers can take, then pages resting after failed tries.
     A page only the transcript-wanted lists name (it rests, so the
     backlog list skips it) is still the YouTube or Vimeo lane's work.
  3. A tier-3 queue line (not yet a page), sorted by the lane that takes
     it, using youtube_drip's own _classify_queue_url().
  4. Long meetings set aside (no lane reads that file).
A tier-3 line whose video is already an Archive page in step 2 is that
page, not a second meeting; it is counted as a duplicate.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

HOME = Path.home()
STATE_ROOT = HOME / ".rtr"
DRIP_WORKTREE = Path(
    os.environ.get("RTR_DRIP_WORKTREE", HOME / "rtr-deeplink-drip-worktree")
)
# any checkout of this repo; only used for `git fetch` + reading origin/main
MAIN_REPO = Path(
    os.environ.get("RTR_DEEPLINK_REPO", Path(__file__).resolve().parents[1])
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
QUEUE_REL = "scripts/tier3_auto_transcription_queue.txt"
DEFERRED_REL = "scripts/tier3_long_meetings_deferred.txt"
# WO-1997 (PR #2256) adds this file of Vimeo videos robots.txt disallows.
ROBOTS_REL = "scripts/vimeo_robots_disallowed_queue.txt"

# scripts/youtube_drip.py: SPACING_SECONDS = 180, SPACING_JITTER_SECONDS = 60
# (gap = spacing + uniform(0, jitter), so 30 s on average), one fetch per
# turn; AUDIO_DOWNLOADS_PER_DAY = 3. Read from there when importable.
DEFAULT_SPACING = 180.0
DEFAULT_JITTER = 60.0
DEFAULT_AUDIO_PER_DAY = 3
DEFAULT_VIMEO_AUDIO_PER_DAY = None  # WO-2035: no cap; the gap is the limit
DEFAULT_VIMEO_AUDIO_GAP = 300.0
# WO-2048: youtube_drip.RESTING_PER_DAY, the resting lane's daily cap of
# Whisper jobs. A test keeps the two equal.
DEFAULT_RESTING_PER_DAY = 6

# WO-2001: the Render workers' capacity, in audio chunks a day. A MEASURED
# FLOOR, not a limit: the most chunks the two workers finished in one day
# in Ryan's "Transcription worker daily report" emails for 2026-12-01..14
# (197, 102, 88, 49, 71, 301, 338, 92, 90, 1012, 1788, 540, 319, 209; the
# 1788 is the 2026-12-11 report). "Active jobs 0" on almost every report:
# the workers were idle, so those days measure the work they were given,
# not what they can do. Raise it when a day beats it.
RENDER_CHUNKS_PER_DAY = 1788

LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] +(\S+) +(\S+)")
BLOCK_RE = re.compile(r"BLOCK \((\w+)\): sleeping (\d+) min")
# WO-2004: "drip start: lanes=..." is logged once per process start
RESTART_RE = re.compile(r"^\[[^\]]+\] +drip start: ")
# WO-2048: the lanes a drip started with, from that line
START_LANES_RE = re.compile(r"drip start: lanes=(\S+)")
# WO-1990/WO-2004: a lead's second fetch is a real YouTube request with its
# own paced turn, logged only as this gate line
SECOND_FETCH_RE = re.compile(r"gate +waiting \d+s before this lead's second fetch")
# WO-2004: a lane is graded on the time since its drip restarted once the
# restart is at least this many hours old
MIN_RESTART_HOURS = 2.0
TS_FMT = "%Y-%m-%d %H:%M:%S"
# WO-2025: the drip's one "waiting" line (WO-2021, youtube_drip._log_wait),
# "waiting  no lane has work -- vimeo: 2 not done, 2 set aside after a try
# (first back at 2026-12-16 10:17); vimeo-audio: 26 queued, daily cap of 6
# used (resets at midnight); checking again every 15 min (next ...)"
WAIT_RE = re.compile(
    r"waiting  no lane has work -- (.*?); checking again every"
    r" (\d+(?:\.\d+)?) min"
)
SET_ASIDE_RE = re.compile(
    r"^(\d+) not done, (\d+) set aside after a try"
    r" \(first back at (\d{4}-\d{2}-\d{2} \d{2}:\d{2})\)"
)
CAP_RE = re.compile(r"daily cap of (\d+) used")
# WO-2035: "vimeo-audio: 21 queued, next Vimeo turn allowed at 2026-12-17
# 04:13 (at least 5 min apart, ...)" and the vimeo lane's "next Vimeo turn
# allowed at ..."
GAP_RE = re.compile(r"next Vimeo turn allowed at (\d{4}-\d{2}-\d{2} \d{2}:\d{2})")
# WO-2025: youtube_drip.NO_DOWNLOAD_SKIP_PREFIXES (WO-1992): an audio skip
# with this detail was dropped before any download, so it used no daily
# slot. A test keeps the two equal.
NO_DOWNLOAD_SKIP_PREFIXES = (
    "no usable audio/video source",
    "re-resolve failed",
    "unsupported platform",
)

# WO-2037: youtube_drip.AUDIO_DROPPED_COVERED, the audio_done value of a
# page dropped on purpose because its government already has a page with a
# good transcript. Whisper never tried it, and it is not stuck: it is left
# out of every queue and counted apart (the stuck row's "dropped_covered").
# A test keeps the two equal.
AUDIO_DROPPED_COVERED = "dropped-covered"
# WO-2045: youtube_drip.VIMEO_SET_ASIDE_CHALLENGED, the vimeo_audio_done
# value of a page set aside after 3 days of headless challenges. A test
# keeps the two equal.
VIMEO_SET_ASIDE_CHALLENGED = "challenged"

# ---- lanes ----------------------------------------------------------------

LANE_YT = "YouTube"
LANE_AUDIO = "YouTube audio downloads"
LANE_VIMEO = "Vimeo"
# WO-1997: gated Vimeo videos sent to local Whisper. Its own bottleneck:
# since WO-2035 a gap between Vimeo turns and one Whisper job at a time.
LANE_VIMEO_AUDIO = "Vimeo audio downloads"
LANE_DIRECT = "Direct files"
# WO-2048: Archive pages resting after failed Render jobs, sent to local
# Whisper by the direct drip (--lanes direct,resting). Its bottleneck is a
# daily cap of Whisper jobs (--resting-per-day), one job at a time.
LANE_RESTING = "Resting pages (Whisper on this Mac)"
LANE_RENDER = "Render workers"
LANE_NONE = "No lane yet"
LANES = (
    LANE_YT,
    LANE_AUDIO,
    LANE_VIMEO,
    LANE_VIMEO_AUDIO,
    LANE_DIRECT,
    LANE_RESTING,
    LANE_RENDER,
    LANE_NONE,
)
# WO-2025: the lane word in a waiting line -> the dashboard lane whose idle
# hours it explains (the direct lane has its own reading, WO-2023)
WAIT_LANES = {
    "vimeo": LANE_VIMEO,
    "vimeo-audio": LANE_VIMEO_AUDIO,
    "resting": LANE_RESTING,  # WO-2048
}
# WO-2025: the lanes whose bottleneck is a daily download cap. WO-2035: the
# Vimeo audio lane left it (graded by gap_grade() instead). WO-2048: the
# resting lane's cap is of Whisper jobs, each one slot when it starts.
CAPPED_LANES = (LANE_AUDIO, LANE_RESTING)

# ---- queues: (name, lane, unit), in PRECEDENCE order ----------------------

Q_AUDIO = "YouTube audio queue (on this Mac)"
Q_VIMEO_AUDIO = "Vimeo audio queue (on this Mac)"
# WO-2048: the direct drip's resting_queue. Ahead of Q_RESTING, so a resting
# page the lane has queued is counted here only.
Q_RESTING_LOCAL = "Resting pages queued for Whisper (on this Mac)"
Q_YT_STUCK = "YouTube pages stuck (captions skipped or failed, in no queue)"
Q_YT_NEW = "YouTube pages not yet tried for captions"
Q_VIMEO_PAGES = "Vimeo pages waiting for captions"
Q_RENDER = "Archive pages the Render workers can take"
# WO-2001: pages the backlog list skips while they rest after failed tries
# (PR #2258's ?include_resting=true); only filled once that is deployed
Q_RESTING = "Archive pages resting after failed tries"
Q_T3_YT = "Tier-3 queue: YouTube"
Q_T3_VIMEO = "Tier-3 queue: Vimeo"
Q_T3_DRIVE = "Tier-3 queue: Google Drive"
Q_T3_OTHER = "Tier-3 queue: other direct files"
Q_T3_PARKED = "Tier-3 lines parked by the direct drip"
Q_DEFERRED = "Long meetings set aside"
Q_ROBOTS = "Vimeo videos robots.txt disallows"
Q_UNLISTED = "Archive pages without a transcript that no list offers"
Q_CHANNELS = "YouTube channels not yet checked"

QUEUES: tuple[tuple[str, str, str], ...] = (
    (Q_AUDIO, LANE_AUDIO, "meetings"),
    # WO-1997: ahead of "Vimeo pages waiting for captions", so a gated page
    # waiting for Whisper is counted here only.
    (Q_VIMEO_AUDIO, LANE_VIMEO_AUDIO, "meetings"),
    (Q_RESTING_LOCAL, LANE_RESTING, "meetings"),
    (Q_YT_STUCK, LANE_NONE, "meetings"),
    (Q_YT_NEW, LANE_YT, "meetings"),
    (Q_VIMEO_PAGES, LANE_VIMEO, "meetings"),
    (Q_RENDER, LANE_RENDER, "meetings"),
    (Q_RESTING, LANE_NONE, "meetings"),
    (Q_T3_YT, LANE_YT, "meetings"),
    (Q_T3_VIMEO, LANE_VIMEO, "meetings"),
    (Q_T3_DRIVE, LANE_DIRECT, "meetings"),
    (Q_T3_OTHER, LANE_DIRECT, "meetings"),
    (Q_T3_PARKED, LANE_NONE, "meetings"),
    (Q_DEFERRED, LANE_NONE, "meetings"),
    (Q_ROBOTS, LANE_VIMEO, "meetings"),
    # a count with no identities: the Archive's total minus every page we
    # can name (see residual_unlisted())
    (Q_UNLISTED, LANE_NONE, "meetings"),
    # channels are not meetings: kept in the lane, left out of the total
    (Q_CHANNELS, LANE_YT, "channels"),
)
PRECEDENCE = [q for q, _, unit in QUEUES if unit == "meetings" and q != Q_UNLISTED]
QUEUE_LANE = {q: lane for q, lane, _ in QUEUES}
QUEUE_UNIT = {q: unit for q, _, unit in QUEUES}

# ---- log parsing ------------------------------------------------------------

# (log folder, log key) -> (lane, step, outcome). Outcome is one of done,
# failed, skipped, needs_person, or "" (a turn that is no outcome, such as a
# retry-later). The key is the line's first two words after the time; for
# [OK]/[FAIL]/[SKIP]/[NO-OWNER] the bracket word is kept and the rest dropped.
OUTCOME_RULES: dict[tuple[str, str], tuple[str, str, str]] = {}


def _rules(folder: str, lane: str, step: str, words: dict[str, str]) -> None:
    for key, outcome in words.items():
        OUTCOME_RULES[(folder, key)] = (lane, step, outcome)


_rules(
    "youtube_drip",
    LANE_YT,
    "captions",
    {
        "captions INGESTED": "done",
        "captions MARKED": "done",
        "captions FAILED": "failed",
        "captions SKIPPED": "skipped",
    },
)
_rules(
    "youtube_drip",
    LANE_YT,
    "queue to pages",
    {
        "feed [OK]": "done",
        "feed [FAIL]": "failed",
        "feed [SKIP]": "skipped",
        "feed [NO-OWNER]": "skipped",
    },
)
_rules(
    "youtube_drip",
    LANE_YT,
    "channel leads",
    {
        "leads pass": "done",
        "leads needs-human": "needs_person",
        "leads off-mission": "skipped",
        "leads wrong-government": "skipped",
        "leads no-meetings-on-channel": "skipped",
        "leads add": "",
    },
)
_rules(
    "youtube_drip",
    LANE_AUDIO,
    "audio",
    {
        "audio INGESTED": "done",
        "audio-req INGESTED": "done",
        "audio FAILED": "failed",
        "audio-req FAILED": "failed",
        "audio SKIPPED": "skipped",
        "audio-req SKIPPED": "skipped",
    },
)
_rules(
    "vimeo_drip",
    LANE_VIMEO,
    "vimeo captions",
    {
        "vimeo INGESTED": "done",
        "vimeo MARKED": "skipped",
        "vimeo FAILED": "failed",
        "vimeo SKIPPED": "skipped",
        # WO-1997: a turn that handed the video on (to Whisper, or to the
        # robots-disallowed file). WO-2025: that hand-off is the lane's
        # useful work on the video (WO-2021: Whisper gets it once), so it
        # is a final outcome, not a repeat try, even for a video first
        # tried before a restart.
        "vimeo GATED": "handed",
        "vimeo ROBOTS": "skipped",
    },
)
_rules(
    "vimeo_drip",
    LANE_VIMEO_AUDIO,
    "vimeo audio",
    {
        "vimeo-audio INGESTED": "done",
        "vimeo-audio FAILED": "failed",
        # WO-2045: the headless browser was challenged on this one video. A
        # try, never a lane block (only a BLOCK line is one). After 3
        # different days the video is set aside for good: a final outcome.
        "vimeo-audio CHALLENGED": "",
        "vimeo-audio SET-ASIDE": "failed",
    },
)
_rules(
    "vimeo_drip",
    LANE_VIMEO,
    "queue to pages",
    {
        "feed [OK]": "done",
        "feed [FAIL]": "failed",
        "feed [SKIP]": "skipped",
        "feed [NO-OWNER]": "skipped",
    },
)
_rules(
    "direct_drip",
    LANE_DIRECT,
    "direct files",
    {
        "direct [OK]": "done",
        "direct [FAIL]": "failed",
        "direct [SKIP]": "skipped",
        "direct PARKED": "skipped",
        "direct RETRY": "",
        "direct HANDED": "",
    },
)
# WO-2048: one line per finished resting-lane job ("resting  %-8s %s   %s",
# youtube_drip._reap_resting). Its START line is the slot (download_event()),
# not a turn: a job is one unit of work, counted once.
_rules(
    "direct_drip",
    LANE_RESTING,
    "resting",
    {
        "resting INGESTED": "done",
        "resting SKIPPED": "skipped",
        "resting FAILED": "failed",
    },
)

# a block line is the turn that hit the block: folder -> {state key: lane}
BLOCK_LANE = {
    "youtube_drip": {"blocked_until": LANE_YT, "audio_blocked_until": LANE_AUDIO},
    "vimeo_drip": {"vimeo_blocked_until": LANE_VIMEO, "blocked_until": LANE_VIMEO},
    "direct_drip": {"blocked_until": LANE_DIRECT},
}
# WO-2004: a block that also pauses another lane of the same process. The
# Vimeo Whisper lane stops for the whole-process blocked_until (tick()), and
# since WO-2035 for a Vimeo block (vimeo_blocked_until) too.
BLOCK_ALSO = {
    ("vimeo_drip", "blocked_until"): LANE_VIMEO_AUDIO,
    ("vimeo_drip", "vimeo_blocked_until"): LANE_VIMEO_AUDIO,
    # WO-2048: a direct block pauses the whole direct process (tick()), so
    # the resting lane too
    ("direct_drip", "blocked_until"): LANE_RESTING,
}


_URL_RE = re.compile(r"https?://[^\s)'\"]+")


def turn_item(step: str, rest: str) -> str:
    """Which item a turn was spent on, from the log line after its first
    two words, so repeat tries on one item can be counted once.

    captions/audio/vimeo lines name the page slug first; leads verdict lines
    name the government before " -- "; feed/direct/add lines carry the URL;
    a block line names the slug before ":" (Vimeo) or nothing (YouTube
    leads). A line with no item is keyed by its own text, so the same
    message repeated counts once (the direct drip's pre-WO-2000 RETRY lines
    were cut off before the URL)."""
    rest = rest.strip()
    m = _URL_RE.search(rest)
    if step in ("queue to pages", "direct files") or rest.startswith("["):
        if m:
            return url_identity(m.group(0)) or m.group(0)
    if step == "channel leads":
        if m and rest.startswith("["):
            return url_identity(m.group(0)) or m.group(0)
        return "lead:" + rest.split(" -- ", 1)[0].strip()
    if step == "blocked":
        head = rest.split(" -- ", 1)[-1].split(":", 1)[0].strip()
        return ("page:" + head) if head and " " not in head else "text:" + rest[:120]
    if step == "retry":
        return rest.split(" -- ", 1)[0].strip()
    first = rest.split(" ", 1)[0] if rest else ""
    if first and "/" not in first:
        return "page:" + first
    return "text:" + rest[:120]


def load_lead_channels(path: Path) -> dict[tuple[str, str], str]:
    """WO-2004: leads_results.jsonl -> {(time, government): channel_url}.

    A leads verdict line names the government, not the channel, so two
    channels of one government read as one item. The drip writes one
    results row per verdict, with the verdict's own time as checked_at
    ("2026-12-14T10:52:34", the same second as the log line), so the pair
    (time, government) finds the channel the verdict was about."""
    out: dict[tuple[str, str], str] = {}
    if not path.exists():
        return out
    with path.open(errors="replace") as fh:
        for ln in fh:
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            at, gov = r.get("checked_at"), r.get("government")
            url = r.get("channel_url")
            if at and gov and url:
                out[(str(at).replace("T", " ")[:19], gov.strip())] = url
    return out


def parse_log(
    lines,
    folder: str,
    since: datetime,
    *,
    lead_channels: dict | None = None,
    keep_lines: bool = False,
) -> dict:
    """From one drip.log:
      turns     (time, lane, step, outcome, item) for every turn since
                `since` minus 24 hours (the earlier day is what "already
                tried" is judged against); with keep_lines, the raw line is
                a sixth element
      blocks    (start, end, lane) for every block that overlaps the window,
                each cut short at the next drip restart (a new process does
                not sleep out the old one's block)
      restarts  the time of every "drip start" line read
      downloads (time, lane, item) for every audio download that used one
                of the day's slots (WO-2025, see download_event())
      waits     parse_wait_line() of every "waiting" line (WO-2025)
      start_lanes (time, lane words) of every "drip start: lanes=" line
                (WO-2048)

    A turn is one paced request to the bottleneck host: an outcome line, a
    retry-later line, a BLOCK line (the request that was refused), or a
    lead's second fetch (WO-2004: its gate line, keyed to the verdict that
    follows it, so it is one more unit of work on that channel)."""
    turns: list[tuple] = []
    blocks: list[tuple[datetime, datetime, str]] = []
    restarts: list[datetime] = []
    downloads: list[tuple[datetime, str, str]] = []
    starts: list[tuple[datetime, str]] = []
    waits: list[dict] = []
    start_lanes: list[tuple[datetime, list[str]]] = []
    pending_fetch: list[int] = []  # second fetches waiting for their verdict
    lead_channels = lead_channels or {}
    prior_s = (since - timedelta(hours=24)).strftime(TS_FMT)
    earliest_block_s = (since - timedelta(hours=5)).strftime(TS_FMT)

    def add(t: tuple, line: str) -> None:
        turns.append((*t, line) if keep_lines else t)

    for line in lines:
        m = LINE_RE.match(line)
        if not m or m.group(1) < min(prior_s, earliest_block_s):
            continue
        ts = datetime.strptime(m.group(1), TS_FMT)
        rest = line[m.end() :]
        if RESTART_RE.match(line):
            restarts.append(ts)
            sl = START_LANES_RE.search(line)
            if sl:
                start_lanes.append((ts, sl.group(1).split(",")))
            continue
        b = BLOCK_RE.search(line[:80])
        if b and b.group(1) in BLOCK_LANE.get(folder, {}):
            lane = BLOCK_LANE[folder][b.group(1)]
            end = ts + timedelta(minutes=int(b.group(2)))
            if m.group(1) >= earliest_block_s:
                blocks.append((ts, end, lane))
                also = BLOCK_ALSO.get((folder, b.group(1)))
                if also:
                    blocks.append((ts, end, also))
            if m.group(1) >= prior_s:
                after = line[line.find(") ", 0, 80) + 2 :]
                add((ts, lane, "blocked", "", turn_item("blocked", after)), line)
                if lane == LANE_AUDIO:
                    # the download that hit the block kept its slot
                    downloads.append((ts, lane, turn_item("blocked", after)))
            continue
        if m.group(1) < prior_s:
            continue
        wait = parse_wait_line(line)
        if wait is not None:
            waits.append(wait)
            continue
        if (
            folder == "vimeo_drip"
            and m.group(2) == "vimeo-audio"
            and m.group(3) == "START"
        ):
            # WO-2035: when a Vimeo Whisper job (and its download) started
            starts.append((ts, "page:" + rest.strip().split(" ", 1)[0]))
            continue
        if (
            folder == "direct_drip"
            and m.group(2) == "resting"
            and m.group(3) == "SLOT-BACK"
        ):
            # WO-2052: the job ended before Whisper ran and gave its daily
            # slot back (youtube_drip.RESTING_NO_WHISPER_SKIP_PREFIXES), so
            # its START no longer counts against the cap.
            item = "page:" + rest.strip().split(" ", 1)[0]
            for i in range(len(downloads) - 1, -1, -1):
                if downloads[i][1] == LANE_RESTING and downloads[i][2] == item:
                    del downloads[i]
                    break
            continue
        dl = download_event(folder, m.group(2), m.group(3), rest)
        if dl is not None:
            downloads.append((ts, *dl))
        if folder == "youtube_drip" and SECOND_FETCH_RE.search(line):
            pending_fetch.append(len(turns))
            add((ts, LANE_YT, "channel leads", "", f"fetch2:{m.group(1)}"), line)
            continue
        if m.group(2) == "retry" and m.group(3) == "later":
            item = rest.strip().split("|", 1)[0]
            lane = {"audio": LANE_AUDIO, "vimeo": LANE_VIMEO, "direct": LANE_DIRECT}
            add(
                (
                    ts,
                    lane.get(item, BLOCK_LANE[folder]["blocked_until"]),
                    "retry",
                    "",
                    turn_item("retry", rest),
                ),
                line,
            )
            continue
        key = f"{m.group(2)} {m.group(3)}"
        key = re.sub(r"\[(OK|FAIL|SKIP|NO-OWNER)\].*", r"[\1]", key)
        rule = OUTCOME_RULES.get((folder, key))
        if rule:
            lane, step, outcome = rule
            # `rest` is what follows the status word: the slug, the
            # government, or a line carrying the item's URL
            item = turn_item(step, rest)
            if item.startswith("lead:"):
                url = lead_channels.get((m.group(1), item[5:]))
                if url:
                    item = "channel:" + (url_identity(url) or url)
                # the second fetches before this verdict were for this lead
                for i in pending_fetch:
                    t = turns[i]
                    turns[i] = (*t[:4], "fetch2:" + item, *t[5:])
                pending_fetch = []
            add((ts, lane, step, outcome, item), line)
    restarts.sort()
    clipped = []
    for start, end, lane in blocks:
        nxt = next((r for r in restarts if start < r < end), None)
        clipped.append((start, nxt or end, lane))
    return {
        "turns": turns,
        "blocks": clipped,
        "restarts": restarts,
        "downloads": downloads,
        "starts": starts,
        "waits": waits,
        "start_lanes": start_lanes,
    }


def download_event(
    folder: str, word: str, word2: str, rest: str
) -> tuple[str, str] | None:
    """WO-2025: (lane, item) when this log line marks an audio download that
    used one of the day's slots, else None. The drip counts a slot when the
    download starts (youtube_drip.lane_audio / lane_vimeo_audio) and logs
    only when the job ends, so the line is the job's end:
      YouTube  "audio INGESTED|FAILED|SKIPPED <slug>", the same with
               "audio-req" (a reader's request), "audio job for <slug>
               raised ..." (the job broke after its download; no outcome
               line follows) and "item failure n/m (audio job timed out)
               audio|<slug>". A skip whose detail is a
               NO_DOWNLOAD_SKIP_PREFIXES text gave its slot back.
      Vimeo    "vimeo-audio INGESTED|FAILED <slug>" (one per job).
      Resting  (WO-2048) "resting  START    <slug> (<gov_id>) -- try N of 2":
               the drip counts the slot (today.resting_downloads) as it
               logs this line, so the start is the slot. A job that raised
               logs no outcome line, a try's start still used its slot.
               WO-2052: a later "resting  SLOT-BACK <slug>" line takes that
               slot back off (parse_log())."""
    rest = rest.strip()
    if folder == "youtube_drip":
        if word in ("audio", "audio-req") and word2 in (
            "INGESTED",
            "FAILED",
            "SKIPPED",
        ):
            slug, _, detail = rest.partition(" -- ")
            if word2 == "SKIPPED" and detail.startswith(NO_DOWNLOAD_SKIP_PREFIXES):
                return None
            return LANE_AUDIO, "page:" + slug.strip()
        if word == "audio" and word2 == "job" and rest.startswith("for "):
            return LANE_AUDIO, "page:" + rest[4:].split(" ", 1)[0]
        if word == "item" and "(audio job timed out) audio|" in rest:
            slug = rest.split("(audio job timed out) audio|", 1)[1]
            return LANE_AUDIO, "page:" + slug.split(":", 1)[0].strip()
    if folder == "vimeo_drip" and word == "vimeo-audio":
        if word2 in ("INGESTED", "FAILED"):
            return LANE_VIMEO_AUDIO, "page:" + rest.split(" ", 1)[0]
    if folder == "direct_drip" and word == "resting" and word2 == "START":
        return LANE_RESTING, "page:" + rest.split(" ", 1)[0]
    return None


def parse_wait_line(line: str) -> dict | None:
    """WO-2025: one of the drip's "waiting  no lane has work" lines (WO-2021)
    as {"at": time, "every": seconds between checks, "notes": {lane word:
    note}}, or None for any other line."""
    m = LINE_RE.match(line)
    w = WAIT_RE.search(line)
    if not m or not w:
        return None
    notes = {}
    for part in w.group(1).split("; "):
        word, sep, note = part.partition(": ")
        if sep:
            notes[word.strip()] = note.strip()
    return {
        "at": datetime.strptime(m.group(1), TS_FMT),
        "every": float(w.group(2)) * 60,
        "notes": notes,
    }


def _first_check_after(wait: dict, back: datetime) -> datetime:
    """The drip's first check at or after `back`: it checks every
    wait["every"] seconds from the waiting line, so an item that comes
    back at 10:17 is picked up at the next check, not at 10:17."""
    at, every = wait["at"], wait["every"] or 900.0
    if back <= at:
        return at
    steps = -(-(back - at).total_seconds() // every)
    return at + timedelta(seconds=steps * every)


def wait_note_idle(word: str, note: str, wait: dict) -> tuple[str, datetime | None]:
    """WO-2025: (why, until) when the waiting line's note says this lane
    has nothing it can do, else ("", None). `until` is when that ends on
    its own (an item's set-aside time or midnight, rounded up to the
    drip's next check), or None when only new work ends it.
      why "set aside"  every item left was set aside after a try
          "all done"   every wanted page is done
          "empty"      its queue is empty, or every queued item set aside
          "cap"        the daily download cap is used (optional for Vimeo
                       since WO-2035; WO-2048: the resting lane's cap of
                       Whisper jobs)
          "gap"        waiting out the gap between Vimeo turns (WO-2035)"""
    gap = GAP_RE.search(note)
    if word in ("vimeo", "vimeo-audio") and gap:
        # WO-2035: waiting out the gap between Vimeo turns, until then
        back = datetime.strptime(gap.group(1), "%Y-%m-%d %H:%M")
        return "gap", _first_check_after(wait, back + timedelta(minutes=1))
    if word == "vimeo":
        if note.endswith("all done"):
            return "all done", None
        m = SET_ASIDE_RE.match(note)
        if m and m.group(1) == m.group(2):
            # the line gives the minute only, so the item is back by the
            # end of it (a check inside that minute may still miss it; if
            # it does not, the lane's turn ends the stretch earlier)
            back = datetime.strptime(m.group(3), "%Y-%m-%d %H:%M")
            return "set aside", _first_check_after(wait, back + timedelta(minutes=1))
        return "", None
    if word in ("vimeo-audio", "resting"):
        # WO-2048: the resting lane's notes have the same shapes ("N
        # queued, all set aside", "queue empty", "N queued, daily cap of C
        # used (resets at midnight)"). "a Whisper job is running" and "the
        # Archive's resting list could not be read" are not idle.
        if note == "queue empty" or note.endswith("all set aside"):
            return "empty", None
        if CAP_RE.search(note):
            midnight = (wait["at"] + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            return "cap", _first_check_after(wait, midnight)
    return "", None


def wait_idle_intervals(
    waits: list[dict],
    turns: list[tuple],
    restarts: list[datetime],
    now: datetime,
) -> dict[str, list[tuple[datetime, datetime, str]]]:
    """WO-2025: per lane, the (start, end, why) stretches its drip's own
    "waiting" lines say it had nothing it could do. A stretch starts at the
    waiting line and ends at the lane's next turn, at a restart, when a
    later waiting line no longer says so, or at its own `until`
    (wait_note_idle()), whichever is first."""
    events: list[tuple] = []
    for w in waits:
        for word, note in w["notes"].items():
            lane = WAIT_LANES.get(word)
            if lane:
                events.append((w["at"], 1, lane, word, note, w))
    for t in turns:
        events.append((t[0], 0, t[1], None, None, None))
    lanes = set(WAIT_LANES.values())
    for r in restarts:
        for lane in lanes:
            events.append((r, 0, lane, None, None, None))
    events.sort(key=lambda e: (e[0], e[1]))
    out: dict[str, list] = {lane: [] for lane in lanes}
    open_: dict[str, tuple] = {}

    def close(lane: str, at: datetime) -> None:
        o = open_.pop(lane, None)
        if o is None:
            return
        start, until, why = o
        end = min(at, until) if until else at
        if end > start:
            out[lane].append((start, end, why))

    for at, _order, lane, word, note, w in events:
        if lane not in lanes:
            continue
        close(lane, at)
        if word is not None:
            why, until = wait_note_idle(word, note, w)
            if why:
                open_[lane] = (at, until, why)
    for lane in list(open_):
        close(lane, now)
    return out


def cap_used_intervals(
    downloads: list[datetime],
    cap: float,
    start: datetime,
    end: datetime,
    *,
    today: str | None = None,
    today_count: int = 0,
) -> list[tuple[datetime, datetime]]:
    """WO-2025: (from, to) for each day in [start, end] whose daily cap was
    used: from the download that used the last slot to midnight. Hours
    after the cap is used are not hours the lane could work. Today's count
    comes from state.json (`today_count` for the day `today`) when the log
    shows fewer downloads than that (a job running when the drip
    restarted logs no line)."""
    by_day: dict = {}
    for ts in sorted(downloads):
        by_day.setdefault(ts.date(), []).append(ts)
    out = []
    day = start.date()
    while day <= end.date():
        evs = by_day.get(day, [])
        midnight = datetime.combine(day, datetime.min.time())
        at = None
        if cap and len(evs) >= cap:
            at = evs[int(cap) - 1]
        elif cap and today == day.isoformat() and today_count >= cap:
            at = evs[-1] if evs else midnight
        if at is not None:
            out.append((at, midnight + timedelta(days=1)))
        day += timedelta(days=1)
    return out


def capped_grade(
    *,
    downloads: list[tuple[datetime, str]],
    cap: float,
    start: datetime,
    end: datetime,
    up_from: datetime | None,
    up_to: datetime | None,
    blocked: list[tuple[datetime, datetime]],
    not_workable: list[tuple[datetime, datetime]],
    cap_intervals: list[tuple[datetime, datetime]],
) -> dict:
    """WO-2025: the measures of a lane whose bottleneck is a daily cap of
    `cap` downloads, over [start, end]. Work done is the downloads made
    (each used one slot). Expected is worked out day by day: a day whose
    cap was used inside the window expected the slots it had left at the
    window's start; any other day expected the cap scaled to the hours it
    could work. Hours after the cap was used, blocked hours, and the
    `not_workable` stretches are not hours it could work."""
    times = [t for t, _ in downloads]
    done = sum(1 for t in times if start <= t <= end)
    seen: set = set()
    repeats = 0
    for t, item in sorted(downloads):
        if start <= t <= end and item in seen:
            repeats += 1
        seen.add(item)
    hours = blocked_h = expected = 0.0
    day = start.date()
    while day <= end.date():
        midnight = datetime.combine(day, datetime.min.time())
        lo, hi = max(start, midnight), min(end, midnight + timedelta(days=1))
        if hi > lo:
            h, b = hours_with_work(
                start=lo,
                end=hi,
                up_from=up_from,
                up_to=up_to,
                blocked=blocked,
                work_waiting=True,
                not_workable=not_workable + cap_intervals,
            )
            hours += h
            blocked_h += b
            used_before = sum(1 for t in times if midnight <= t < lo)
            left = max(0.0, cap - used_before)
            if any(lo <= a < hi for a, _b in cap_intervals):
                expected += left
            else:
                expected += min(left, cap * h / 24)
        day += timedelta(days=1)
    eff = round(done / expected, 2) if expected >= 1 else None
    return {
        "work_hours": round(hours, 1),
        "blocked_hours": blocked_h,
        "work_done": done,
        "expected": round(expected, 1),
        "eff": eff,
        "repeats": repeats,
        "cap_used_at": [a for a, _b in cap_intervals if start <= a <= end],
    }


def gap_grade(
    *,
    starts: list[tuple[datetime, str]],
    ends: list[tuple[datetime, str]],
    gap: float,
    start: datetime,
    end: datetime,
    up_from: datetime | None,
    up_to: datetime | None,
    blocked: list[tuple[datetime, datetime]],
    not_workable: list[tuple[datetime, datetime]],
    work_waiting: bool,
) -> dict:
    """WO-2035: the measures of the Vimeo audio lane, whose limit is one
    Whisper job at a time and a gap of `gap` seconds from one Vimeo turn's
    start to the next. Over [start, end], each job is busy from its START
    line to its outcome line (or to `end` while it runs), and at least
    `gap` after its start. The hours it could work are the up, unblocked
    hours with work waiting, less `not_workable` (an empty queue, a longer
    gap after a turn with many requests). Efficiency is the busy share of
    those hours: 100% means it started the next job as soon as the gap and
    the last job allowed. Work done is the jobs started."""
    hours, blocked_h = hours_with_work(
        start=start,
        end=end,
        up_from=up_from,
        up_to=up_to,
        blocked=blocked,
        work_waiting=work_waiting,
        not_workable=not_workable,
    )
    busy = []
    for ts, item in sorted(starts):
        done_at = next((t for t, i in sorted(ends) if i == item and t >= ts), None)
        stop = max(done_at or end, ts + timedelta(seconds=gap))
        busy.append((ts, min(stop, end)))
    lo = max(start, up_from) if up_from else start
    hi = min(end, up_to) if up_to else end
    used_s = 0.0
    if hi > lo:
        used_s = _overlap_seconds(busy, lo, hi) - _overlap_seconds(
            [
                (max(a, c), min(b, d))
                for a, b in busy
                for c, d in list(blocked) + list(not_workable)
                if min(b, d) > max(a, c)
            ],
            lo,
            hi,
        )
    used_h = min(max(0.0, used_s) / 3600, hours)
    done = sum(1 for ts, _ in starts if start <= ts <= end)
    eff = round(used_h / hours, 2) if hours >= 1 else None
    return {
        "work_hours": round(hours, 1),
        "blocked_hours": blocked_h,
        "work_done": done,
        "expected": round(hours, 1),
        "busy_hours": round(used_h, 1),
        "eff": eff,
    }


def parse_log_lines(
    lines, folder: str, since: datetime, lead_channels: dict | None = None
) -> tuple[
    list[tuple[datetime, str, str, str, str]], list[tuple[datetime, datetime, str]]
]:
    """(turns, blocks) of parse_log()."""
    out = parse_log(lines, folder, since, lead_channels=lead_channels)
    return out["turns"], out["blocks"]


def last_restart(
    restarts: list[datetime], since: datetime, now: datetime
) -> datetime | None:
    """The last drip start inside the window, or None."""
    inside = [r for r in restarts if since < r <= now]
    return inside[-1] if inside else None


FINAL_OUTCOMES = ("done", "failed", "skipped", "needs_person", "handed")


def useful_work(
    turns: list[tuple[datetime, str, str, str, str]], since: datetime
) -> Counter:
    """Per lane, the turns that were a useful use of its bottleneck in the
    window: each distinct item counts once, and only if it was not already
    tried in the 24 hours before the window -- unless it reached a final
    outcome in the window (then it counts once anyway). Re-asking a host
    for the same file all day is one unit of work, not hundreds."""
    prior = {(t[1], t[4]) for t in turns if t[0] < since}
    useful: dict[str, set] = {}
    for ts, lane, _step, outcome, item in turns:
        if ts < since:
            continue
        if (lane, item) not in prior or outcome in FINAL_OUTCOMES:
            useful.setdefault(lane, set()).add(item)
    return Counter({lane: len(items) for lane, items in useful.items()})


def read_log(folder: str, since: datetime) -> dict:
    path = STATE_ROOT / folder / "drip.log"
    if not path.exists():
        return {
            "turns": [],
            "blocks": [],
            "restarts": [],
            "downloads": [],
            "starts": [],
            "waits": [],
            "start_lanes": [],
        }
    channels = (
        load_lead_channels(STATE_ROOT / folder / "leads_results.jsonl")
        if folder == "youtube_drip"
        else None
    )
    with path.open(errors="replace") as fh:
        return parse_log(fh, folder, since, lead_channels=channels)


def last_line_time(folder: str) -> str | None:
    path = STATE_ROOT / folder / "drip.log"
    if not path.exists():
        return None
    with path.open("rb") as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - 20000))
        tail = fh.read().decode(errors="replace").splitlines()
    for line in reversed(tail):
        m = LINE_RE.match(line)
        if m:
            return m.group(1)
    return None


def first_line_time_since(folder: str, since: datetime) -> datetime | None:
    path = STATE_ROOT / folder / "drip.log"
    if not path.exists():
        return None
    since_s = since.strftime(TS_FMT)
    with path.open(errors="replace") as fh:
        for line in fh:
            m = LINE_RE.match(line)
            if m and m.group(1) >= since_s:
                return datetime.strptime(m.group(1), TS_FMT)
    return None


def _flag(line: str, name: str) -> float | None:
    m = re.search(rf"--{name}(?:\s+|=)(\S+)", line)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def parse_process_line(line: str) -> tuple[list[str], dict]:
    """(lane words, settings) from one `ps -o lstart=,command=` line of a
    running youtube_drip.py. WO-2004: the settings that set a lane's
    capacity (--spacing-seconds, --audio-per-day, --vimeo-audio-per-day)
    come from the process's own command line; None means the flag was not
    given, so the drip runs on its built-in default."""
    m = re.search(r"--lanes(?:\s+|=)(\S+)", line)
    lanes = m.group(1).split(",") if m else ["captions", "feed", "audio"]
    started = " ".join(line.split()[:5])
    try:
        started = datetime.strptime(started, "%a %b %d %H:%M:%S %Y").strftime(
            "%Y-%m-%d %H:%M"
        )
    except ValueError:
        pass
    return lanes, {
        "started": started,
        "spacing": _flag(line, "spacing-seconds"),
        "audio_per_day": _flag(line, "audio-per-day"),
        "vimeo_audio_per_day": _flag(line, "vimeo-audio-per-day"),
        "vimeo_audio_gap": _flag(line, "vimeo-audio-gap-seconds"),
        # WO-2048: the resting lane's daily cap of Whisper jobs
        "resting_per_day": _flag(line, "resting-per-day"),
    }


def resting_lane_on(
    running: dict[str, dict], direct_starts: list[tuple[datetime, list[str]]]
) -> bool:
    """WO-2048: whether the resting lane is on. It runs only in the direct
    process (--lanes direct,resting). With the direct drip running, its own
    command line says; with it stopped, the lanes on its last "drip start"
    line read from the log. No start line read means off."""
    if "resting" in running:
        return True
    if "direct" in running or not direct_starts:
        return False
    return "resting" in direct_starts[-1][1]


def running_processes() -> dict[str, dict]:
    """lane word -> parse_process_line()'s settings for each running
    youtube_drip.py."""
    out = subprocess.run(
        ["ps", "-axo", "lstart=,command="], capture_output=True, text=True
    ).stdout
    return pick_processes(out.splitlines())


def leads_waiting(rows: list[dict], progress: dict) -> int:
    """Channels the leads lane can still take, by the lane's own rule
    (youtube_drip.lane_leads): not done, and not for a government that
    already has a channel that passed (one per government).

    WO-2057: the count used to be every channel not done. On 2026-12-28 it
    read 494, and the diagnosis called it a red "large queue", while the
    lane itself had nothing left: all 494 were for governments already
    passed. A channel set aside for now still counts; it comes back."""
    done = set(progress.get("done_urls") or [])
    passed = set(progress.get("passed_govs") or [])
    return len(
        {
            r["channel_url"]
            for r in rows
            if r.get("channel_url")
            and r["channel_url"] not in done
            and (r.get("gov_id") or "") not in passed
        }
    )


def pick_processes(lines: list[str]) -> dict[str, dict]:
    """lane word -> settings, from `ps -o lstart=,command=` lines.

    WO-2057: when two processes claim a lane, the one started first wins.
    A short-lived process whose command line names youtube_drip.py with no
    --lanes (a child run around the hourly self-update, say) reads as the
    default lanes with no flags. Last-one-wins let it replace the real
    drip's settings, so the 08:07 snapshot on 2026-12-27 graded the YouTube
    audio lane on the built-in cap of 3 instead of --audio-per-day 6
    ("200% of its pace"). The long-running drip is always the oldest."""
    found: dict[str, dict] = {}
    for line in lines:
        if "youtube_drip.py" not in line or "caffeinate" in line:
            continue
        lanes, settings = parse_process_line(line)
        for lane in lanes:
            have = found.get(lane)
            if have is None or _started_before(settings, have):
                found[lane] = settings
    return found


def _started_before(a: dict, b: dict) -> bool:
    """True when process a started strictly before process b. Start times
    are "%Y-%m-%d %H:%M" strings (they sort as text); an unparsed one
    never wins against a parsed one."""
    sa, sb = a.get("started") or "", b.get("started") or ""
    parsed = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
    if not parsed.match(sa):
        return False
    if not parsed.match(sb):
        return True
    return sa < sb


# WO-2047: a drip worktree this far behind origin/main, or new code waiting
# this long for a drip's restart, turns that drip's lanes yellow.
BEHIND_LIMIT_HOURS = 24.0
RESTART_PENDING_LIMIT_HOURS = 6.0


def read_code_stamp(folder: str) -> dict:
    """WO-2047: the code.json a self-updating drip writes each turn (the
    commit its code was loaded from). Its `ps` start time does not change
    on a self-restart (os.execv keeps the pid), so this is the only record
    of when the running code was loaded."""
    try:
        return json.loads((STATE_ROOT / folder / "code.json").read_text())
    except Exception:
        return {}


def code_findings(
    lag: dict,
    stamp: dict,
    started: str | None,
    now_epoch: float,
    *,
    behind_limit: float = BEHIND_LIMIT_HOURS,
    pending_limit: float = RESTART_PENDING_LIMIT_HOURS,
) -> list[dict]:
    """WO-2047: [{"check", "reason", numbers...}] for one drip process.
      "worktree behind main"  the worktree lacks a commit of origin/main
                              that is over `behind_limit` hours old
      "old code running"      the process runs code older than the
                              worktree's: new code has waited over
                              `pending_limit` hours for its restart, or (a
                              drip with no code.json, from before WO-2047)
                              it started before the worktree's last change
                              to code
    `lag` is drip_self_update.worktree_lag(); `started` is the process's
    "%Y-%m-%d %H:%M" start time from `ps` (None when not running)."""
    out: list[dict] = []
    hours = lag.get("behind_hours")
    if lag.get("behind") and hours is not None and hours > behind_limit:
        out.append(
            {
                "check": "worktree behind main",
                "reason": f"The drip worktree is {lag['behind']} commits behind"
                f" origin/main; the oldest one it lacks is {hours:.0f} hours old.",
                "commits_behind": lag["behind"],
                "behind_hours": hours,
            }
        )
    if not started:
        return out
    try:
        started_epoch = datetime.strptime(started, "%Y-%m-%d %H:%M").timestamp()
    except ValueError:
        return out
    loaded = float(stamp.get("loaded_at") or 0)
    if stamp and loaded >= started_epoch:
        since = stamp.get("pending_since")
        if stamp.get("restart_pending") and since:
            waited = (now_epoch - float(since)) / 3600
            if waited > pending_limit:
                out.append(
                    {
                        "check": "old code running",
                        "reason": f"It runs code from"
                        f" {str(stamp.get('code_commit'))[:8]}; newer code has"
                        f" waited {waited:.0f} hours for it to restart.",
                        "code_commit": str(stamp.get("code_commit"))[:8],
                        "hours_waiting": round(waited, 1),
                    }
                )
        return out
    changed = lag.get("last_code_change_at")
    if changed and started_epoch < changed:
        out.append(
            {
                "check": "old code running",
                "reason": f"Its process started {started}, before the"
                " worktree's last code change at "
                f"{datetime.fromtimestamp(changed).strftime('%Y-%m-%d %H:%M')}.",
                "started": started,
                "last_code_change": datetime.fromtimestamp(changed).strftime(
                    "%Y-%m-%d %H:%M"
                ),
            }
        )
    return out


def code_light(colour: str, reason: str, found: list[dict]) -> tuple[str, str]:
    """WO-2047: green or gray turns yellow; yellow and red keep their colour.
    Each finding's reason is added to the light's reason."""
    if not found:
        return colour, reason
    words = " ".join(f["reason"] for f in found)
    if colour in ("green", "gray"):
        return "yellow", words
    return colour, f"{reason} {words}".strip()


def read_state(folder: str) -> dict:
    try:
        return json.loads((STATE_ROOT / folder / "state.json").read_text())
    except Exception:
        return {}


def git_show_main(rel: str) -> str | None:
    """The file as it is on origin/main (after a fetch, which changes no
    working tree). The drip worktree's own copy can lag it (by up to an
    hour since WO-2047's self-update, longer after a refused update), so
    it is not the current queue."""
    r = subprocess.run(
        ["git", "-C", str(MAIN_REPO), "cat-file", "-p", f"origin/main:{rel}"],
        capture_output=True,
        text=True,
    )
    return r.stdout if r.returncode == 0 else None


def git_fetch_main() -> None:
    subprocess.run(
        ["git", "-C", str(MAIN_REPO), "fetch", "-q", "origin", "main"],
        capture_output=True,
    )


def archive_get(path: str, timeout: int) -> dict | None:
    env_file = DRIP_WORKTREE / ".env"
    try:
        from dotenv import dotenv_values
    except ImportError:
        return None
    env = dotenv_values(env_file)
    base, tok = env.get("ARCHIVE_BASE_URL"), env.get("ARCHIVE_INGEST_TOKEN")
    if not base or not tok:
        return None
    req = urllib.request.Request(
        base.rstrip("/") + path, headers={"Authorization": f"Bearer {tok}"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# ---- meeting identity --------------------------------------------------------

_YT_ID_RE = re.compile(
    r"(?:v=|/embed/|/live/|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)
_VIMEO_ID_RE = re.compile(r"vimeo\.com/(?:video/|.*?/)?(\d{6,})")
_DRIVE_ID_RE = re.compile(r"(?:/file/d/|[?&]id=)([A-Za-z0-9_-]{20,})")
_DROP_PARAMS = {"si", "autoplay", "start", "rel", "t", "feature", "fbclid"}


def url_identity(url: str | None) -> str | None:
    """One key per meeting for a video or page URL. A YouTube, Vimeo or
    Google Drive link is keyed by its video/file id (so two URL shapes of the
    same video are one meeting); anything else by a normalized URL."""
    if not url or not url.strip():
        return None
    url = url.strip()
    low = url.lower()
    if "youtu" in low:
        m = _YT_ID_RE.search(url)
        if m:
            return f"youtube:{m.group(1)}"
    if "vimeo.com" in low:
        m = _VIMEO_ID_RE.search(url)
        if m:
            return f"vimeo:{m.group(1)}"
    if "drive.google.com" in low or "docs.google.com" in low:
        m = _DRIVE_ID_RE.search(url)
        if m:
            return f"gdrive:{m.group(1)}"
    p = urlparse(url if "://" in url else "https://" + url)
    host = (p.hostname or "").lower().removeprefix("www.")
    query = sorted(
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if k.lower() not in _DROP_PARAMS and not k.lower().startswith("utm_")
    )
    path = p.path.rstrip("/")
    return f"url:{host}{path}" + (f"?{urlencode(query)}" if query else "")


def page_identity(slug: str) -> str:
    return f"page:{slug}"


# ---- sorting the sources into queues ----------------------------------------


def classify_backlog_page(
    page: dict,
    *,
    in_audio: set,
    captions_tried: dict,
    vimeo_tried: dict,
    in_vimeo_audio: set = frozenset(),
    dropped: set = frozenset(),
) -> str | None:
    """Which queue an Archive page waiting for a transcript sits in.

    WO-2037: None for a YouTube page whose captions were tried and that the
    audio lane dropped because its government is covered (`dropped`): it
    waits in no queue, on purpose, so it is neither stuck nor Whisper's.

    By video_format, the field both the drip's captions lanes
    (/internal/transcript-wanted filters on it) and the Render worker
    (maybe_generate_batch_auto_jobs() skips video_format == "youtube")
    actually read -- a CivicWeb or PrimeGov page embedding YouTube is a
    YouTube page here, not a Render page."""
    slug = page.get("slug")
    vf = (page.get("video_format") or "").lower()
    if not vf and (page.get("platform") or "") in ("youtube", "vimeo"):
        vf = page["platform"]
    if vf == "youtube":
        if slug in in_audio:
            return Q_AUDIO
        if slug in captions_tried and slug in dropped:
            return None
        return Q_YT_STUCK if slug in captions_tried else Q_YT_NEW
    if vf == "vimeo" and slug in in_vimeo_audio:
        return Q_VIMEO_AUDIO
    if vf == "vimeo" and slug not in vimeo_tried:
        return Q_VIMEO_PAGES
    # Everything else, and a Vimeo page whose captions were already tried
    # (Whisper is all that is left), is the Render workers' to take.
    return Q_RENDER


def attribute_wanted(
    pages: list[dict],
    platform: str,
    *,
    named: set,
    in_audio: set,
    captions_tried: dict,
    vimeo_tried: dict,
    dropped: set = frozenset(),
) -> list[tuple[str | None, str | None, str]]:
    """WO-2001: (queue, identity, slug) for the pages of
    GET /internal/transcript-wanted (?platform=vimeo for Vimeo) that no
    earlier source already counted. These lists ignore the cooldown the
    backlog list applies, and they are what the YouTube captions lane
    (fetch_youtube_transcripts._get_wanted) and the Vimeo lane
    (fetch_vimeo_transcripts) really read, so a resting page on them is
    still that lane's work.

    YouTube: not yet tried by the captions lane -> its "not yet tried"
    queue; tried (captions_done) and not in the audio queue -> "stuck".
    Vimeo: not yet tried (vimeo_done) -> "Vimeo pages waiting for
    captions"; a tried one is left out (no lane takes it; it stays in the
    remainder row).

    WO-2037: a YouTube page tried for captions and dropped as covered
    (`dropped`) comes back as (None, None, slug): named, in no queue."""
    out = []
    for p in pages:
        slug = p.get("slug")
        if not slug or slug in named or slug in in_audio:
            continue
        if platform == "vimeo":
            if slug in vimeo_tried:
                continue
            q = Q_VIMEO_PAGES
        elif slug in captions_tried and slug in dropped:
            out.append((None, None, slug))
            continue
        else:
            q = Q_YT_STUCK if slug in captions_tried else Q_YT_NEW
        out.append((q, page_identity(slug), slug))
    return out


COUNTER_KEY = "render_chunks_completed_all_time"
COUNTER_MIN_HOURS, COUNTER_MAX_HOURS = 18, 30


def counters_baseline(history: list[dict], now: datetime) -> tuple[dict, float | None]:
    """WO-2020: (counters, hours old) of the snapshot to measure the Render
    workers' chunks against. The snapshot runs at uneven times, so one
    exactly 24 hours old rarely exists: take the oldest snapshot between 18
    and 30 hours old that carries the chunk counter, and the caller scales
    the change to 24 hours. ({}, None) when none exists."""
    best = None
    for h in history:
        if (h.get("counters") or {}).get(COUNTER_KEY) is None:
            continue
        try:
            at = datetime.fromisoformat(h["at"])
        except (KeyError, ValueError):
            continue
        if (at.tzinfo is None) != (now.tzinfo is None):
            at = at.replace(tzinfo=now.tzinfo)
        age = (now - at).total_seconds() / 3600
        if COUNTER_MIN_HOURS <= age <= COUNTER_MAX_HOURS and (
            best is None or age > best[1]
        ):
            best = (h["counters"], age)
    return best if best else ({}, None)


def render_lane(
    *,
    stats: dict | None,
    prev_counters: dict,
    waiting: int | None,
    had_work: bool,
    prev_hours: float | None = 24.0,
) -> dict:
    """WO-2001: the Render workers' lane row fields, graded in audio chunks.

    work done = the change in cumulative_chunks_completed_all_time between
    this snapshot and the one counters_baseline() picks (18 to 30 hours
    old), scaled to 24 hours (prev_hours is how old that snapshot is).
    hours with work = 24 when its queue held pages now or 24 hours ago,
    else 0 (snapshots are too sparse to say more).
    Starved = the work waiting is under one day of capacity: the waiting
    pages times the measured all-time chunks per job, plus the chunks left
    in active jobs. Its light is then gray: the workers cannot be graded
    on work they were not given."""
    cur = (stats or {}).get("cumulative_chunks_completed_all_time")
    prev = prev_counters.get(COUNTER_KEY)
    done = None
    scaled_note = ""
    fell_by = None
    if cur is not None and prev is not None and prev_hours and cur < prev:
        # WO-2049: the counter is a sum over the job rows that still exist,
        # so deleting Archive pages lowers it (2026-12-24: -275 after the
        # 2026-12-23 deletes). A fall says nothing about the work done.
        fell_by = prev - cur
    elif cur is not None and prev is not None and prev_hours:
        done = cur - prev
        if abs(prev_hours - 24) >= 0.1:
            raw = done
            done = round(raw * 24 / prev_hours)
            scaled_note = (
                f" (scaled to 24 hours from {raw} chunks in the"
                f" {prev_hours:.1f} hours since the oldest usable snapshot)"
            )
    capacity = float(RENDER_CHUNKS_PER_DAY)
    hours = 24.0 if had_work else 0.0
    expected, eff = efficiency(capacity, done, hours)
    jobs_all = (stats or {}).get("cumulative_jobs_completed_all_time")
    per_job = round(cur / jobs_all, 1) if cur and jobs_all else None
    active_left = (stats or {}).get("remaining_chunks_in_active_jobs") or 0
    work_waiting = (
        round((waiting or 0) * per_job + active_left) if per_job is not None else None
    )
    starved = work_waiting is not None and work_waiting < capacity
    done_txt = f"{done}" if done is not None else "an unknown number of"
    fell_note = (
        f" The all-time chunk count fell by {fell_by}, because pages were"
        " deleted from the Archive, so this day cannot be measured."
        if fell_by is not None
        else ""
    )
    if not stats:
        colour, reason = light(
            capacity_per_day=capacity,
            waiting=waiting,
            running=False,
            blocked_hours=0,
            eff=None,
        )
    elif starved:
        colour = "gray"
        reason = (
            f"Starved: only {waiting or 0} pages it can take; it finished"
            f" {done_txt} chunks in the last 24 hours{scaled_note}.{fell_note}"
        )
    elif fell_by is not None:
        colour, reason = "gray", fell_note.strip()
    elif done is None:
        colour, reason = (
            "gray",
            "Chunks finished shows once a snapshot 18 to 30 hours old carries"
            " the chunk counter.",
        )
    else:
        colour, reason = light(
            capacity_per_day=capacity,
            waiting=waiting,
            running=True,
            blocked_hours=0,
            eff=eff,
        )
        if scaled_note:
            reason = reason.rstrip(".") + scaled_note + "."
    return {
        "unit": "audio chunks",
        "capacity_per_day": capacity,
        "capacity_note": "Measured floor (most chunks in one day, 2026-12-11"
        " report), not a limit",
        "work_done_24h": done,
        "work_done_label": "Audio chunks finished in the last 24 hours",
        "hours_with_work_24h": hours,
        "expected_24h": expected,
        "efficiency": eff,
        "chunks_per_job_all_time": per_job,
        "chunks_waiting_estimate": work_waiting,
        "starved": starved,
        "light": colour,
        "light_reason": reason,
    }


def classify_queue_line(url: str, classify_url, *, handed: set, parked: set) -> str:
    """Which queue a tier-3 line sits in, by the lane that really takes it.

    `classify_url` is youtube_drip._classify_queue_url: kept lines go to the
    YouTube feed lane (or the Vimeo process's feed lane for Vimeo), every
    other line to the direct drip. A line the direct drip handed to the
    YouTube drip (needs_youtube.txt) is the YouTube lane's; one it parked
    (no owner, or unreachable) is taken by no lane."""
    if url in handed:
        return Q_T3_YT
    keep, detail = classify_url(url)
    if keep:
        return Q_T3_VIMEO if detail == "vimeo" else Q_T3_YT
    if url in parked:
        return Q_T3_PARKED
    low = url.lower()
    # WO-2023: drive.usercontent.google.com too (8 download links on
    # 2026-12-15 were counted as "other direct files"); the drip backs off
    # every Drive shape as one host (youtube_drip.direct_host_key)
    if any(
        h in low
        for h in ("drive.google.com", "drive.usercontent.google.com", "docs.google.com")
    ):
        return Q_T3_DRIVE
    return Q_T3_OTHER


def direct_line_deferred(url: str, state: dict, host_key, now_epoch: float) -> bool:
    """True when the direct drip will not try this line right now: the line
    itself (`direct|<url>`) or its whole host (`direct-host|<host>`, WO-2000,
    keyed by youtube_drip.direct_host_key()) is in state.json's
    deferred_until with a time still ahead."""
    until = state.get("deferred_until") or {}
    if float(until.get(f"direct|{url}", 0) or 0) > now_epoch:
        return True
    if host_key is None:
        return False
    try:
        host = host_key(url)
    except Exception:
        return False
    return float(until.get(f"direct-host|{host}", 0) or 0) > now_epoch


HOST_NAMES = {"google-drive": "Google Drive"}


def direct_waiting(urls: list[str], state: dict, host_key, now_epoch: float) -> dict:
    """WO-2023: the direct lane's waiting lines, split by what holds them.

    {"workable": lines it could try now,
     "hosts": {host: {"lines": n, "until": epoch}} for each host set aside,
     "lines_held": lines set aside one by one (their host is not),
     "lines_back": the first time one of those comes back, or None}.
    A line counts under its host when both are set aside, because the host
    is what the drip waits on first."""
    until = state.get("deferred_until") or {}
    out: dict = {"workable": 0, "hosts": {}, "lines_held": 0, "lines_back": None}
    for url in urls:
        host = None
        if host_key is not None:
            try:
                host = host_key(url)
            except Exception:
                host = None
        h_until = float(until.get(f"direct-host|{host}", 0) or 0) if host else 0.0
        l_until = float(until.get(f"direct|{url}", 0) or 0)
        if h_until > now_epoch:
            slot = out["hosts"].setdefault(host, {"lines": 0, "until": h_until})
            slot["lines"] += 1
        elif l_until > now_epoch:
            out["lines_held"] += 1
            back = out["lines_back"]
            out["lines_back"] = l_until if back is None else min(back, l_until)
        else:
            out["workable"] += 1
    return out


def direct_wait_sentence(
    waiting: dict,
    backoff_seconds: float | None,
    pacing: dict | None = None,
    phrase=None,
) -> str:
    """WO-2023: one plain sentence for when every waiting direct line is set
    aside: which host, how many lines, until when. WO-2032: `pacing` is the
    direct drip's state["direct_host_pacing"] and `phrase` is
    youtube_drip.direct_pacing_phrase; a host with a record says its phase
    and gap ("backing off, 24 h between tries")."""
    pacing = pacing or {}
    parts = []
    phrased = set()
    for h, v in sorted(waiting["hosts"].items()):
        part = (
            f"{v['lines']} on {HOST_NAMES.get(h, h)} until"
            f" {datetime.fromtimestamp(v['until']):%H:%M}"
        )
        said = phrase(pacing.get(h)) if phrase else ""
        if said:
            phrased.add(h)
            part += f" ({said})"
        parts.append(part)
    if waiting["lines_held"]:
        parts.append(
            f"{waiting['lines_held']} set aside one by one until"
            f" {datetime.fromtimestamp(waiting['lines_back']):%H:%M} or later"
        )
    held = sum(v["lines"] for v in waiting["hosts"].values()) + waiting["lines_held"]
    sentence = f"All {held} waiting lines are set aside now: " + "; ".join(parts) + "."
    if backoff_seconds and any(h not in phrased for h in waiting["hosts"]):
        sentence += (
            f" The drip waits {backoff_seconds / 3600:.0f} hours on a host"
            " after it refuses a file."
        )
    return sentence


def direct_light(
    colour: str,
    reason: str,
    *,
    used: dict,
    waiting: int | None,
    direct_now: dict,
    backoff_seconds: float | None,
    pacing: dict | None = None,
    phrase=None,
) -> tuple[str, str]:
    """WO-2023: the direct lane's light after pick_window().

    The light is graded on the hours it could work (idle hours, with no turn
    at all, are left out). When every waiting line is set aside right now,
    the reason says so precisely (host, lines, until when) after the grade.
    Only when there was under one hour it could work is the light gray:
    then there is nothing to grade, and the deferral is the whole story.
    Before WO-2023 any "nothing workable right now" made it gray for the
    whole 24 hours, hiding a day of real work (212 files on 2026-12-15)."""
    if used.get("idle"):
        reason += (
            f" {used['idle']} hour(s) with no turn are left out: Render had"
            " enough work, or every host left was set aside."
        )
    all_held = (
        waiting
        and not direct_now["workable"]
        and (direct_now["hosts"] or direct_now["lines_held"])
    )
    if not all_held:
        return colour, reason
    note = direct_wait_sentence(direct_now, backoff_seconds, pacing, phrase)
    if used.get("eff") is None:
        return "gray", f"{note} It had under one hour it could work, so no grade."
    return colour, f"{reason} Now: {note}"


def vimeo_waiting(kept: dict, state: dict, now_epoch: float) -> dict:
    """WO-2046: the Vimeo lane's waiting items, split by whether its drip
    could take one right now, by the drip's own keys in state.json's
    deferred_until: `vimeo|<slug>` for a page (lane_vimeo) and
    `feed|<url>` for a tier-3 Vimeo line (lane_feed). A robots.txt-
    disallowed video is never taken: the drip only files it there.

    {"workable": n, "held": n, "back": first epoch a held item returns or
    None, "robots": n}."""
    until = state.get("deferred_until") or {}
    out: dict = {"workable": 0, "held": 0, "back": None, "robots": 0}
    keys = [f"vimeo|{s}" for s in kept.get(Q_VIMEO_PAGES, [])]
    keys += [f"feed|{u}" for u in kept.get(Q_T3_VIMEO, [])]
    for key in keys:
        t = float(until.get(key, 0) or 0)
        if t > now_epoch:
            out["held"] += 1
            out["back"] = t if out["back"] is None else min(out["back"], t)
        else:
            out["workable"] += 1
    out["robots"] = len(kept.get(Q_ROBOTS, []))
    return out


def vimeo_wait_sentence(v: dict) -> str:
    """WO-2046: why the Vimeo lane has nothing it can take now."""
    parts = []
    if v["held"]:
        parts.append(
            f"{v['held']} set aside after a try, the first back at"
            f" {datetime.fromtimestamp(v['back']):%Y-%m-%d %H:%M}"
        )
    if v["robots"]:
        parts.append(f"{v['robots']} that robots.txt disallows (no drip takes them)")
    return "Every waiting item is held on purpose: " + "; ".join(parts) + "."


def direct_drip_view(
    drip_lines: list[str] | None,
    main_lines: list[str] | None,
    state: dict,
    summary_fn,
    now_epoch: float,
) -> dict | None:
    """WO-2046: the direct lane's work as its own drip counts it.

    The direct drip reads the queue file in its own checkout
    (DRIP_WORKTREE), not origin/main, and decides "nothing waiting" with
    youtube_drip.direct_queue_summary(). This runs that same function on
    that same file, with the drip's own fed, parked and deferred_until.
    `not_in_copy` counts lines on origin/main the drip could take that its
    copy does not hold yet: they reach it once that worktree is brought up
    to main (runbook rule 3). On 2026-12-23 the drip's copy was four days
    behind and one re-queued line (PR #2325) was counted as workable here
    while the drip logged "nothing waiting".

    None when the function or the drip's file cannot be read."""
    if summary_fn is None or drip_lines is None:
        return None
    from app.platforms.queue_probe import parse_queue_entry

    def summary(lines: list[str]) -> dict:
        return summary_fn(
            lines,
            fed=set(state.get("fed") or []),
            parked=set(state.get("direct_parked") or []),
            deferred_until=state.get("deferred_until") or {},
            now=now_epoch,
        )

    def url_of(ln: str) -> str | None:
        s = ln.strip()
        return parse_queue_entry(s).url if s and not s.startswith("#") else None

    own = summary(drip_lines)
    have = {url_of(ln) for ln in drip_lines} - {None}
    missing = [ln for ln in main_lines or [] if url_of(ln) and url_of(ln) not in have]
    return {
        "workable": own["workable"],
        "summary": own,
        "not_in_copy": summary(missing)["workable"] if missing else 0,
    }


def direct_nothing_sentence(view: dict) -> str:
    """WO-2046: the drip's own "nothing waiting" numbers, plus any line on
    origin/main its copy of the queue does not hold yet."""
    s = view["summary"]
    held = sum(s["host_held"].values()) + s["line_held"]
    text = (
        f"Its own copy of the queue has no line it can take now: {s['lines']}"
        f" lines, {s['done']} already fed or parked, {s['feed_lane']} for the"
        " feed lane" + (f", {held} set aside" if held else "") + "."
    )
    n = view["not_in_copy"]
    if n:
        one = n == 1
        text += (
            f" {n} line{'' if one else 's'} it could take"
            f" {'is' if one else 'are'} on origin/main but not in the drip"
            " worktree's copy yet; the drip takes"
            f" {'it' if one else 'them'} once that worktree is brought up to"
            " main."
        )
    return text


def nothing_now_light(
    colour: str, reason: str, *, used: dict, waiting: int | None, workable, note: str
) -> tuple[str, str]:
    """WO-2046: gray, not red, when every waiting item is one the lane is
    rightly not allowed to take yet (set aside, parked, already fed) and it
    had under one hour it could work. Before this the Vimeo lane (one page
    set aside until 2026-12-25) and the direct lane (no line in its own
    queue) were red: "It had work but less than one free hour to do it
    in." With an hour or more it could work, the grade stands (as in
    direct_light(), WO-2023): a deferral now does not hide a day's work."""
    if not waiting or workable != 0 or used.get("eff") is not None:
        return colour, reason
    return (
        "gray",
        f"Nothing it can do now. {note} It had under one hour it could work,"
        " so no grade.",
    )


def tier3_done_sets(
    yt_state: dict, vimeo_state: dict, direct_state: dict
) -> tuple[set, set]:
    """WO-2023: (fed, parked) URLs for sorting tier-3 lines.

    Fed by any drip is done: the YouTube drip's `advance` drops a line any
    sibling fed (sibling_fed_urls). Parked counts only the direct drip's
    own list: the YouTube drip's state still lists lines its old direct lane
    parked before the direct drip had its own process, and the direct drip
    never reads that list, so it will try those lines (9 Google Drive lines
    on 2026-12-15, counted as parked before)."""
    fed: set = set()
    for st in (yt_state, vimeo_state, direct_state):
        fed.update(st.get("fed") or [])
    return fed, set(direct_state.get("direct_parked") or [])


def host_classify(url: str) -> tuple[bool, str]:
    """Fallback for when youtube_drip cannot be imported (reported in
    meta.json's problems): the old host-based guess."""
    low = url.lower()
    if "youtu" in low:
        return True, "youtube"
    if "vimeo" in low:
        return True, "vimeo"
    return False, "host"


def assign_once(members: list[tuple[str, str | None, str]]) -> dict:
    """Put each meeting in exactly one queue.

    `members` is (queue, identity, label) for every item read from every
    source; identity None means the item could not be identified. The first
    queue in PRECEDENCE order that holds a meeting keeps it.

    Returns {"queues": {queue: count}, "duplicates": k, "examples": [...],
    "not_attributed": n, "distinct": set of identities}."""
    rank = {q: i for i, q in enumerate(PRECEDENCE)}
    ordered = sorted((m for m in members if m[1] is not None), key=lambda m: rank[m[0]])
    owner: dict[str, str] = {}
    counts: Counter = Counter()
    dup_ids: dict[str, list[str]] = {}
    kept: dict[str, list[str]] = {}
    for queue, ident, label in ordered:
        if ident in owner:
            dup_ids.setdefault(ident, [owner[ident]]).append(queue)
            continue
        owner[ident] = queue
        counts[queue] += 1
        kept.setdefault(queue, []).append(label)
    examples = [
        f"{ident}: kept in '{qs[0]}', also in '" + "', '".join(qs[1:]) + "'"
        for ident, qs in list(dup_ids.items())[:5]
    ]
    return {
        "queues": {q: counts.get(q, 0) for q in PRECEDENCE},
        "duplicates": sum(len(v) - 1 for v in dup_ids.values()),
        "examples": examples,
        "not_attributed": sum(1 for m in members if m[1] is None),
        "distinct": set(owner),
        # WO-2020: the labels (slugs, URLs) each queue kept, in order
        "kept": kept,
    }


def caption_log_details(drip_mod) -> dict[str, str]:
    """The captions lane's last detail per slug from the YouTube drip's
    logs, read the way the drip reads them on start (stdout_*.log oldest
    first, then drip.log). {} when youtube_drip is not importable."""
    read = getattr(drip_mod, "caption_details_from_logs", None)
    if read is None:
        return {}
    folder = STATE_ROOT / "youtube_drip"
    return read(sorted(folder.glob("stdout_*.log")) + [folder / "drip.log"])


def stuck_reasons(
    slugs: list[str],
    yt_state: dict,
    log_details: dict[str, str],
    classify,
) -> dict[str, int]:
    """WO-2020: why each page in "YouTube pages stuck" is still stuck after
    WO-2005 (PR #2261) widened the audio lane's intake. `classify` is
    youtube_drip.classify_caption_detail; the detail is state.json's
    captions_detail, else the last captions line in drip.log (the drip
    reads both the same way on start).

    Keys: whisper_already_tried (in audio_done, never queued twice),
    dropped_covered (WO-2037: audio_done says AUDIO_DROPPED_COVERED),
    whisper_fixable_not_queued (a reason Whisper can fix, yet not queued:
    a gap), the classifier's own reason for the rest (video_gone,
    video_unplayable, other_language_captions, other), and
    no_reason_recorded."""
    out: Counter = Counter()
    audio_done = yt_state.get("audio_done") or {}
    details = yt_state.get("captions_detail") or {}
    for slug in slugs:
        if audio_done.get(slug) == AUDIO_DROPPED_COVERED:
            # WO-2037: main() keeps these out of the stuck row; if one is
            # passed anyway it is not counted as tried by Whisper.
            out["dropped_covered"] += 1
            continue
        if slug in audio_done:
            out["whisper_already_tried"] += 1
            continue
        detail = details.get(slug) or log_details.get(slug)
        if not detail or classify is None:
            out["no_reason_recorded"] += 1
            continue
        reason, to_audio = classify(detail)
        out["whisper_fixable_not_queued" if to_audio else reason] += 1
    return dict(out)


def residual_unlisted(no_transcript_total: int | None, named_pages: set) -> int | None:
    """Archive pages with no good transcript that no list we read offers:
    pages resting after failed tries (the cooldown the backlog list skips)
    or with a permanent caption-failure marker. The Archive gives only a
    total, so this is that total minus every page we can name (assumed to
    still lack a transcript, since each came from a list of such pages)."""
    if no_transcript_total is None:
        return None
    return max(0, no_transcript_total - len(named_pages))


def unlisted_note(resting_listed: bool) -> str:
    """WO-2001: what the remainder row holds, in plain words."""
    if resting_listed:
        return (
            "Pages with no good transcript that no list names. Resting pages"
            " have their own row; these are the rest (for example a page with"
            " a permanent caption-failure marker)."
        )
    return (
        "Mostly pages resting after failed tries. The Archive cannot yet say"
        " why a page rests: PR #2258 adds ?include_resting=true to"
        " /internal/transcription-backlog, and this snapshot reads it once it"
        " is deployed."
    )


def reconcile(rows: list[dict], assigned: dict, extra_counts: dict) -> dict:
    """The check the page shows: the sum of the meeting rows equals the
    number of distinct meetings, counted separately from the identities."""
    in_rows = sum(r["waiting_now"] or 0 for r in rows if r["unit"] == "meetings")
    distinct = len(assigned["distinct"]) + sum(v or 0 for v in extra_counts.values())
    return {
        "meetings_in_queue_rows": in_rows,
        "distinct_meetings": distinct,
        "equal": in_rows == distinct,
        "duplicates": assigned["duplicates"],
        "duplicate_examples": assigned["examples"],
        "not_attributed": assigned["not_attributed"],
    }


# ---- lane measures -----------------------------------------------------------


def _merge(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    out: list[list[datetime]] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _overlap_seconds(intervals, start: datetime, end: datetime) -> float:
    total = 0.0
    for a, b in _merge(intervals):
        lo, hi = max(a, start), min(b, end)
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


def hours_with_work(
    *,
    start: datetime,
    end: datetime,
    up_from: datetime | None,
    up_to: datetime | None,
    blocked: list[tuple[datetime, datetime]],
    work_waiting: bool,
    idle_hours: int = 0,
    not_workable: list[tuple[datetime, datetime]] | None = None,
) -> tuple[float, float]:
    """(hours the lane had work waiting, was up and was not blocked; hours
    blocked) inside [start, end]. `idle_hours` are whole up, unblocked hours
    the lane was held back on purpose (the direct drip's Render gate) and
    are taken out too. WO-2025: so are the `not_workable` stretches (the
    daily cap used, or every item left set aside); an hour both blocked
    and not workable is taken out once."""
    if up_from is None or up_to is None:
        return 0.0, 0.0
    lo, hi = max(start, up_from), min(end, up_to)
    if hi <= lo:
        return 0.0, 0.0
    blocked_s = _overlap_seconds(blocked, lo, hi)
    if not work_waiting:
        return 0.0, blocked_s / 3600
    out_s = _overlap_seconds(list(blocked) + list(not_workable or []), lo, hi)
    free = (hi - lo).total_seconds() - out_s - idle_hours * 3600
    return max(0.0, free) / 3600, blocked_s / 3600


def efficiency(
    capacity_per_day: float | None, work_done: float | None, hours: float
) -> tuple[float | None, float | None]:
    """(expected_24h, efficiency). Expected is capacity scaled to the hours
    the lane could work; efficiency is what it did over that."""
    if capacity_per_day is None:
        return None, None
    expected = capacity_per_day * hours / 24
    # under one free hour is too little to measure a pace from
    if hours < 1 or work_done is None:
        return round(expected, 1), None
    return round(expected, 1), round(work_done / expected, 2)


def light(
    *,
    capacity_per_day: float | None,
    waiting: int | None,
    running: bool,
    blocked_hours: float,
    eff: float | None,
    capacity_unknown_reason: str = "",
    window_hours: float = 24.0,
) -> tuple[str, str]:
    """(green|yellow|red|gray, one plain sentence). Blocked for more than
    half the window is red."""
    if not waiting:
        return "gray", "No work is waiting in this lane."
    if not running:
        return "red", "The drip for this lane is not running while work waits."
    if capacity_per_day is None:
        return "gray", capacity_unknown_reason or "Its capacity is not known."
    if blocked_hours > window_hours / 2:
        span = (
            "the last 24 hours"
            if window_hours == 24
            else f"the {window_hours:.1f} hours"
        )
        return "red", f"Blocked for {blocked_hours:.1f} of {span}."
    if eff is None:
        return "red", "It had work but less than one free hour to do it in."
    if eff >= 0.8:
        return "green", f"Working at {eff:.0%} of its pace in the hours it could work."
    if eff >= 0.5:
        return "yellow", f"Working at {eff:.0%} of its pace in the hours it could work."
    return "red", f"Working at only {eff:.0%} of its pace in the hours it could work."


def idle_gate_hours(
    turn_hours: set,
    *,
    start: datetime,
    end: datetime,
    up_from: datetime | None,
    up_to: datetime | None,
    blocks: list[tuple[datetime, datetime]],
) -> int:
    """Whole clock hours inside [start, end] that the lane was up and not
    blocked but took no turn at all (`turn_hours` holds "YYYY-MM-DD HH" of
    each hour with a turn). For the direct drip that is the Render gate
    holding it back on purpose."""
    if not up_from or not up_to:
        return 0
    idle = 0
    h = max(up_from, start).replace(minute=0, second=0, microsecond=0)
    while h < up_to:
        h_end = h + timedelta(hours=1)
        if (
            h.strftime("%Y-%m-%d %H") not in turn_hours
            and h >= start
            and h_end <= end
            and _overlap_seconds(blocks, h, h_end) == 0
        ):
            idle += 1
        h = h_end
    return idle


def vimeo_audio_work_from(
    turns: list[tuple], queued: set, since: datetime
) -> datetime | None:
    """WO-2004: when work first waited for the Vimeo audio lane, from its
    own evidence. The Vimeo caption lane logs "vimeo GATED <slug>" as it
    hands a page to this lane's queue (state.json's vimeo_audio_queue,
    whose entries carry no time). If every queued slug has a GATED line
    inside the window, the lane had no work before the first of them;
    otherwise (a slug queued before the log reaches, or none queued) None,
    meaning the whole window."""
    if not queued:
        return None
    gated: dict[str, datetime] = {}
    for t in turns:
        if t[1] == LANE_VIMEO and t[2] == "vimeo captions" and t[3] == "handed":
            slug = t[4][5:] if t[4].startswith("page:") else None
            if slug in queued:
                gated.setdefault(slug, t[0])
    if set(gated) != set(queued):
        return None
    first = min(gated.values())
    return first if first > since else None


def pick_window(
    *,
    full: dict,
    since_restart: dict | None,
    restarted_at: datetime | None,
    min_hours: float = MIN_RESTART_HOURS,
) -> tuple[str, str, str]:
    """WO-2004: (light, light_reason, window) for a drip lane.

    `full` and `since_restart` hold light()'s inputs for each window plus
    "hours" (the window's length), "turns" and "work_done". A drip that
    restarted inside the 24 hours is graded on the time since the restart
    once that is `min_hours` or more: the restart usually brings new code,
    so the hours before it say how the old code did. Otherwise the 24-hour
    figures grade it, and the reason says the restart is too recent."""
    use_restart = (
        since_restart is not None
        and restarted_at is not None
        and since_restart["hours"] >= min_hours
    )
    w = since_restart if use_restart else full
    colour, reason = light(
        capacity_per_day=w["capacity_per_day"],
        waiting=w["waiting"],
        running=w["running"],
        blocked_hours=w["blocked_hours"],
        eff=w["eff"],
        window_hours=w["hours"],
    )
    if (
        colour == "red"
        and w["eff"] is None
        and w["blocked_hours"] < 1
        and w.get("work_from") is not None
    ):
        # under one free hour because the work only just arrived, not
        # because the lane was blocked: too soon to grade
        colour = "gray"
        reason = (
            f"Its work only arrived at {w['work_from']:%H:%M}: under one hour"
            " to grade it on."
        )
    if (
        colour == "red"
        and w["eff"] is None
        and w["blocked_hours"] < 1
        and w.get("left_out_hours")
    ):
        # WO-2025: under one hour it could work because it had nothing it
        # could do (the cap used, every item set aside), not because it
        # was blocked or stuck: too little to grade, not red
        colour = "gray"
        reason = (
            f"It had work it could do for only {w.get('work_hours') or 0:.1f}"
            " hours: too few to grade."
        )
    if w.get("note"):
        reason += " " + w["note"]
    raw, done = w.get("turns") or 0, w.get("work_done") or 0
    if raw >= 2 * max(done, 1) and raw >= 10:
        reason += f" {raw - done} of its {raw} turns were repeat tries on items already tried."
    at = restarted_at.strftime("%H:%M") if restarted_at else ""
    if use_restart:
        prefix = (
            f"Graded on the {since_restart['hours']:.1f} hours since the drip"
            f" restarted at {at}."
        )
        return colour, f"{prefix} {reason}", "since restart"
    if since_restart is not None and restarted_at is not None:
        prefix = (
            f"Graded on the last 24 hours: the drip restarted at {at}, under"
            f" {min_hours:.0f} hours ago (since then {since_restart['work_done']}"
            f" {since_restart.get('unit', 'items')} in {since_restart['hours']:.1f} hours)."
        )
    else:
        prefix = "Graded on the last 24 hours."
    return colour, f"{prefix} {reason}", "24 hours"


# ---- main --------------------------------------------------------------------


def load_classifier(problems: list[str]):
    """youtube_drip's own _classify_queue_url, imported with the YouTube
    fetch guard on (the import itself makes no request)."""
    try:
        from scripts import youtube_fetch_guard

        youtube_fetch_guard.install()
        from scripts import youtube_drip

        return youtube_drip._classify_queue_url, youtube_drip
    except Exception as e:
        problems.append(
            f"youtube_drip not importable ({type(e).__name__}); "
            "tier-3 lines sorted by host instead"
        )
        return host_classify, None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=STATE_ROOT / "dashboard")
    ap.add_argument("--skip-archive", action="store_true")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    now = datetime.now()
    since = now - timedelta(hours=24)
    problems: list[str] = []
    classify_url, drip_mod = load_classifier(problems)
    spacing_default = getattr(drip_mod, "SPACING_SECONDS", DEFAULT_SPACING)
    jitter = getattr(drip_mod, "SPACING_JITTER_SECONDS", DEFAULT_JITTER)
    audio_per_day = getattr(drip_mod, "AUDIO_DOWNLOADS_PER_DAY", DEFAULT_AUDIO_PER_DAY)
    vimeo_audio_gap = getattr(
        drip_mod, "VIMEO_AUDIO_MIN_GAP_SECONDS", DEFAULT_VIMEO_AUDIO_GAP
    )
    resting_per_day = getattr(drip_mod, "RESTING_PER_DAY", DEFAULT_RESTING_PER_DAY)

    all_turns: list[tuple[datetime, str, str, str, str]] = []
    blocks: list[tuple[datetime, datetime, str]] = []
    restarted: dict[str, datetime | None] = {}
    downloads: dict[str, list[tuple[datetime, str]]] = {}
    vimeo_starts: list[tuple[datetime, str]] = []
    not_workable: dict[str, list[tuple[datetime, datetime, str]]] = {}
    start_lanes: dict[str, list[tuple[datetime, list[str]]]] = {}
    for folder in ("youtube_drip", "vimeo_drip", "direct_drip"):
        parsed = read_log(folder, since)
        start_lanes[folder] = parsed.get("start_lanes") or []
        all_turns += parsed["turns"]
        blocks += parsed["blocks"]
        restarted[folder] = last_restart(parsed["restarts"], since, now)
        for ts, lane, item in parsed["downloads"]:
            downloads.setdefault(lane, []).append((ts, item))
        if folder == "vimeo_drip":
            vimeo_starts += parsed.get("starts") or []
        # WO-2025: what the drip's own "waiting" lines say about idle hours
        for lane, spans in wait_idle_intervals(
            parsed["waits"], parsed["turns"], parsed["restarts"], now
        ).items():
            not_workable.setdefault(lane, []).extend(spans)
    useful = useful_work(all_turns, since)
    turns = [t for t in all_turns if t[0] >= since]

    # ---- Archive -------------------------------------------------------
    stats = backlog = None
    wanted: dict[str, list] = {}
    if not args.skip_archive:
        try:
            stats = archive_get("/internal/transcription-queue-stats", 120)
        except Exception as e:
            problems.append(f"Archive stats not read: {type(e).__name__}")
        try:
            # WO-2001: ?include_resting=true (PR #2258) also lists the pages
            # in cooldown, each with a "resting" reason. An Archive without
            # it ignores the parameter and lists only the others.
            b = archive_get("/internal/transcription-backlog?include_resting=true", 300)
            backlog = b["pages"] if b else None
        except Exception as e:
            problems.append(f"Archive backlog not read: {type(e).__name__}")
        for plat, path in (
            ("youtube", "/internal/transcript-wanted"),
            ("vimeo", "/internal/transcript-wanted?platform=vimeo"),
        ):
            try:
                w = archive_get(path, 300)
                if w is not None:
                    wanted[plat] = w.get("pages") or []
            except Exception as e:
                problems.append(
                    f"Archive {plat} wanted list not read: {type(e).__name__}"
                )

    yt_state = read_state("youtube_drip")
    vimeo_state = read_state("vimeo_drip")
    direct_state = read_state("direct_drip")

    # ---- every source, as (queue, identity, label) ---------------------
    members: list[tuple[str, str | None, str]] = []
    alias: dict[str, str] = {}  # video/source URL identity -> page identity
    named_pages: set[str] = set()

    audio_done = yt_state.get("audio_done") or {}
    # WO-2037: a page held behind a queued page of the same government is
    # still the audio lane's work.
    audio_queue = [
        a
        for a in (yt_state.get("audio_queue") or [])
        + (yt_state.get("audio_held") or [])
        if a.get("slug") not in audio_done
    ]
    dropped_covered = {s for s, v in audio_done.items() if v == AUDIO_DROPPED_COVERED}
    dropped_listed: set[str] = set()
    in_audio = {a.get("slug") for a in audio_queue}
    for a in audio_queue:
        slug = a.get("slug")
        members.append((Q_AUDIO, page_identity(slug) if slug else None, slug or "?"))
        if slug:
            named_pages.add(slug)
            for u in (a.get("video_url"), a.get("source_url_normalized")):
                if url_identity(u):
                    alias.setdefault(url_identity(u), page_identity(slug))

    # WO-1997: gated Vimeo videos waiting for Whisper (the Vimeo state file)
    vimeo_audio_done = vimeo_state.get("vimeo_audio_done") or {}
    vimeo_audio_queue = [
        a
        for a in vimeo_state.get("vimeo_audio_queue") or []
        if a.get("slug") not in vimeo_audio_done
    ]
    in_vimeo_audio = {a.get("slug") for a in vimeo_audio_queue}
    for a in vimeo_audio_queue:
        slug = a.get("slug")
        ident = page_identity(slug) if slug else None
        members.append((Q_VIMEO_AUDIO, ident, slug or "?"))
        if slug:
            named_pages.add(slug)
            for u in (a.get("video_url"), a.get("source_url_normalized")):
                if url_identity(u):
                    alias.setdefault(url_identity(u), page_identity(slug))

    # WO-2048: resting pages the direct drip queued for Whisper (its
    # resting_queue). A page it finished leaves the queue; one it gave up on
    # stays there until the next rebuild, so resting_done is checked too.
    resting_done = direct_state.get("resting_done") or {}
    resting_local = [
        a
        for a in direct_state.get("resting_queue") or []
        if a.get("slug") not in resting_done
    ]
    in_resting_local = {a.get("slug") for a in resting_local}
    for a in resting_local:
        slug = a.get("slug")
        ident = page_identity(slug) if slug else None
        members.append((Q_RESTING_LOCAL, ident, slug or "?"))
        if slug:
            named_pages.add(slug)
            for u in (a.get("video_url"), a.get("source_url_normalized")):
                if url_identity(u):
                    alias.setdefault(url_identity(u), page_identity(slug))

    resting_rules: Counter = Counter()
    if backlog is not None:
        for p in backlog:
            slug = p.get("slug")
            q = classify_backlog_page(
                p,
                in_audio=in_audio,
                captions_tried=yt_state.get("captions_done") or {},
                vimeo_tried=vimeo_state.get("vimeo_done") or {},
                in_vimeo_audio=in_vimeo_audio,
                dropped=dropped_covered,
            )
            if q is None:  # WO-2037: dropped as covered, in no queue
                if slug:
                    named_pages.add(slug)
                    dropped_listed.add(slug)
                continue
            if p.get("resting"):
                resting_rules[str(p["resting"].get("rule") or "?")] += 1
                if q == Q_RENDER:  # the Render workers skip a resting page
                    q = Q_RESTING
            # an audio-queue page is already counted there; WO-2048: so is
            # a resting page the resting lane has queued
            if q not in (Q_AUDIO, Q_VIMEO_AUDIO) and slug not in in_resting_local:
                members.append((q, page_identity(slug) if slug else None, slug or "?"))
            if slug:
                named_pages.add(slug)
                for u in (p.get("video_url"), p.get("source_url_normalized")):
                    if url_identity(u):
                        alias.setdefault(url_identity(u), page_identity(slug))

    for plat in ("youtube", "vimeo"):
        for q, ident, slug in attribute_wanted(
            wanted.get(plat) or [],
            plat,
            named=named_pages,
            in_audio=in_audio,
            captions_tried=yt_state.get("captions_done") or {},
            vimeo_tried=vimeo_state.get("vimeo_done") or {},
            dropped=dropped_covered,
        ):
            named_pages.add(slug)
            if q is None:  # WO-2037: dropped as covered, in no queue
                dropped_listed.add(slug)
                continue
            members.append((q, ident, slug))

    git_fetch_main()
    from app.platforms.queue_probe import parse_queue_entry

    fed, parked = tier3_done_sets(yt_state, vimeo_state, direct_state)
    handed: set[str] = set()
    needs_yt = STATE_ROOT / "youtube_drip" / "needs_youtube.txt"
    if needs_yt.exists():
        for ln in needs_yt.read_text().splitlines():
            if ln.strip() and not ln.startswith("#"):
                handed.add(parse_queue_entry(ln.strip()).url)

    def line_identity(url: str, src: str | None) -> str | None:
        ident = url_identity(url)
        return (
            alias.get(ident) or (alias.get(url_identity(src)) if src else None) or ident
        )

    host_key = getattr(drip_mod, "direct_host_key", None)
    qtext = git_show_main(QUEUE_REL)
    if qtext is None:
        problems.append("tier-3 queue not read from origin/main")
    for ln in (qtext or "").splitlines():
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        entry = parse_queue_entry(ln.strip())
        if entry.url in fed:
            continue  # already processed; `advance` drops it on the next PR
        q = classify_queue_line(entry.url, classify_url, handed=handed, parked=parked)
        members.append((q, line_identity(entry.url, entry.source_url), entry.url))

    dtext = git_show_main(DEFERRED_REL)
    if dtext is None:
        problems.append("long-meetings file not read from origin/main")
    for ln in (dtext or "").splitlines():
        if not ln.strip() or ln.startswith("#"):
            continue
        # its own columns (url, source_url, gov_id, jurisdiction, duration,
        # title), so only the first two are read here
        parts = ln.strip().split("\t")
        src = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
        members.append((Q_DEFERRED, line_identity(parts[0].strip(), src), parts[0]))

    rtext = git_show_main(ROBOTS_REL)
    if rtext is None:
        problems.append(
            "no robots-disallowed Vimeo file on origin/main yet (WO-1997); "
            "that queue shows 0"
        )
    else:
        for ln in rtext.splitlines():
            if ln.strip() and not ln.startswith("#"):
                url = parse_queue_entry(ln.strip()).url
                members.append((Q_ROBOTS, line_identity(url, None), url))

    assigned = assign_once(members)
    # WO-2023: from the lines the direct queue rows kept (each meeting once),
    # so the light's numbers are the rows' numbers
    direct_now = direct_waiting(
        [u for q in (Q_T3_DRIVE, Q_T3_OTHER) for u in assigned["kept"].get(q, [])],
        direct_state,
        host_key,
        now.timestamp(),
    )
    direct_workable = direct_now["workable"]
    # WO-2046: what the direct drip itself sees, on the queue file it reads
    try:
        drip_qtext = (DRIP_WORKTREE / QUEUE_REL).read_text()
    except OSError:
        drip_qtext = None
        problems.append("the direct drip's own copy of the tier-3 queue not read")
    drip_view = direct_drip_view(
        drip_qtext.splitlines() if drip_qtext is not None else None,
        (qtext or "").splitlines(),
        direct_state,
        getattr(drip_mod, "direct_queue_summary", None),
        now.timestamp(),
    )
    if drip_view is not None:
        direct_workable = drip_view["workable"]
    vimeo_now = vimeo_waiting(assigned["kept"], vimeo_state, now.timestamp())
    unlisted = residual_unlisted(
        stats.get("backlog_no_transcript") if stats else None, named_pages
    )

    leads_now = None
    try:
        with (STATE_ROOT / "youtube_drip" / "leads_queue.csv").open(
            newline="", encoding="utf-8"
        ) as fh:
            rows = list(csv.DictReader(line for line in fh if not line.startswith("#")))
        progress = json.loads(
            (STATE_ROOT / "youtube_drip" / "leads_progress.json").read_text()
        )
        leads_now = leads_waiting(rows, progress)
    except Exception as e:
        problems.append(f"leads queue not read: {type(e).__name__}")

    backlog_queues = {Q_YT_STUCK, Q_YT_NEW, Q_VIMEO_PAGES, Q_RENDER, Q_RESTING}
    queues_now: dict[str, int | None] = {}
    for q, _lane, _unit in QUEUES:
        if q == Q_UNLISTED:
            queues_now[q] = unlisted
        elif q == Q_CHANNELS:
            queues_now[q] = leads_now
        elif q in backlog_queues and backlog is None:
            queues_now[q] = None
        elif q in (Q_T3_YT, Q_T3_VIMEO, Q_T3_DRIVE, Q_T3_OTHER, Q_T3_PARKED) and (
            qtext is None
        ):
            queues_now[q] = None
        else:
            queues_now[q] = assigned["queues"].get(q, 0)

    # ---- 24 hours ago, by queue name (a new name has no history) --------
    hist_path = args.out / "history.jsonl"
    history = []
    if hist_path.exists():
        for ln in hist_path.read_text().splitlines():
            try:
                history.append(json.loads(ln))
            except ValueError:
                pass
    target = (now - timedelta(hours=24)).isoformat(timespec="minutes")
    old = [h for h in history if h["at"] <= target]
    then = old[-1]["queues"] if old else {}
    then_counters, counters_hours = counters_baseline(history, now)
    then_source = f"snapshot {old[-1]['at']}" if old else ""
    queues = []
    for q, lane, unit in QUEUES:
        n, prev = queues_now[q], then.get(q)
        row = {
            "queue": q,
            "lane": lane,
            "unit": unit,
            "waiting_now": n,
            "waiting_24h_ago": prev,
            "change": (n - prev) if (n is not None and prev is not None) else None,
        }
        if q == Q_UNLISTED:
            row["note"] = unlisted_note(bool(resting_rules))
        if q == Q_YT_STUCK:
            # WO-2037: pages the Archive still lists that the audio lane
            # dropped because their government is covered. Not in this
            # row's count, and not among its reasons.
            row["dropped_covered"] = (
                len(dropped_listed) if backlog is not None else None
            )
        if q == Q_VIMEO_AUDIO:
            # WO-2045: pages set aside for good after the headless browser
            # was challenged on them on 3 different days. Not in this row's
            # count (they left the queue).
            row["set_aside_challenged"] = sum(
                1
                for v in (vimeo_state.get("vimeo_audio_done") or {}).values()
                if v == VIMEO_SET_ASIDE_CHALLENGED
            )
        if q == Q_YT_STUCK and n:
            row["reasons"] = stuck_reasons(
                assigned["kept"].get(Q_YT_STUCK, []),
                yt_state,
                caption_log_details(drip_mod),
                getattr(drip_mod, "classify_caption_detail", None),
            )
        queues.append(row)

    counters = {
        "render_jobs_completed_all_time": stats.get(
            "cumulative_jobs_completed_all_time"
        )
        if stats
        else None,
        "render_chunks_completed_all_time": stats.get(
            "cumulative_chunks_completed_all_time"
        )
        if stats
        else None,
    }
    with hist_path.open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "at": now.isoformat(timespec="minutes"),
                    "queues": queues_now,
                    "counters": counters,
                }
            )
            + "\n"
        )

    # ---- lanes ---------------------------------------------------------
    running = running_processes()
    per_lane: dict[str, Counter] = {lane: Counter() for lane in LANES}
    turns_per_lane: Counter = Counter()
    turn_hours: dict[str, set] = {lane: set() for lane in LANES}
    for ts, lane, _step, outcome, _item in turns:
        turns_per_lane[lane] += 1
        turn_hours[lane].add(ts.strftime("%Y-%m-%d %H"))
        if outcome:
            per_lane[lane][outcome] += 1

    def waiting_in(lane: str, unit: str = "meetings") -> int | None:
        vals = [queues_now[q] for q, ln, u in QUEUES if ln == lane and u == unit]
        known = [v for v in vals if v is not None]
        return sum(known) if known else None

    def lane_had_work(lane: str) -> bool:
        names = [q for q, ln, _ in QUEUES if ln == lane]
        return any((queues_now[q] or 0) > 0 or (then.get(q) or 0) > 0 for q in names)

    def proc(word: str) -> dict:
        return running.get(word) or {}

    # WO-2047: how far the drip worktree is behind origin/main (fetched
    # above), for each drip's code check
    try:
        from scripts.drip_self_update import worktree_lag

        lag = worktree_lag(DRIP_WORKTREE)
    except Exception as e:
        lag = {}
        problems.append(f"drip worktree lag not read: {type(e).__name__}")

    def turns_capacity(word: str) -> float:
        sp = proc(word).get("spacing") or spacing_default
        return round(86400 / (sp + jitter / 2), 1)

    # WO-2004: the running process's own flags, else the drip's constants
    yt_spacing = proc("captions").get("spacing") or spacing_default
    audio_cap = proc("audio").get("audio_per_day") or audio_per_day
    # WO-2035: the Vimeo audio lane's limit is its gap; a cap is optional
    vimeo_gap = proc("vimeo").get("vimeo_audio_gap") or vimeo_audio_gap
    vimeo_audio_cap = proc("vimeo").get("vimeo_audio_per_day")
    # WO-2048: the resting lane runs in the direct process
    resting_cap = proc("resting").get("resting_per_day") or resting_per_day
    resting_on = resting_lane_on(running, start_lanes.get("direct_drip") or [])

    # lane -> (process word, log folder, state, state block keys, bottleneck,
    #          unit)
    drip_lanes = {
        LANE_YT: (
            "captions",
            "youtube_drip",
            yt_state,
            ("blocked_until",),
            "YouTube request pacing: one request per turn, "
            f"{yt_spacing:.0f} s plus up to {jitter:.0f} s between turns",
            "YouTube requests",
        ),
        LANE_AUDIO: (
            "audio",
            "youtube_drip",
            yt_state,
            ("blocked_until", "audio_blocked_until"),
            f"At most {audio_cap:.0f} YouTube audio downloads a day",
            "audio downloads",
        ),
        LANE_VIMEO: (
            "vimeo",
            "vimeo_drip",
            vimeo_state,
            ("vimeo_blocked_until", "blocked_until"),
            "The Vimeo drip's pacing and Vimeo's blocks",
            "Vimeo turns",
        ),
        LANE_VIMEO_AUDIO: (
            "vimeo",
            "vimeo_drip",
            vimeo_state,
            # WO-2035: a Vimeo block pauses it too
            ("vimeo_blocked_until", "blocked_until"),
            "One Vimeo Whisper job at a time, with at least "
            f"{vimeo_gap / 60:.0f} minutes from one Vimeo turn's start to the "
            "next (longer after a turn with many requests); "
            + (
                f"also at most {vimeo_audio_cap:.0f} a day"
                if vimeo_audio_cap
                else "no daily cap"
            ),
            "audio downloads",
        ),
        LANE_DIRECT: (
            "direct",
            "direct_drip",
            direct_state,
            ("blocked_until",),
            "The direct drip's pacing; it also waits while Render has "
            "10 or more pages to do",
            "direct-file turns",
        ),
        LANE_RESTING: (
            "resting",
            "direct_drip",
            direct_state,
            ("blocked_until",),
            f"At most {resting_cap:.0f} Whisper jobs a day on this Mac, one at a time",
            "Whisper jobs",
        ),
    }
    block_lanes = {
        LANE_YT: {LANE_YT},
        LANE_AUDIO: {LANE_YT, LANE_AUDIO},  # a YouTube block pauses audio too
        LANE_VIMEO: {LANE_VIMEO},
        # WO-2004/WO-2035: a whole-process or Vimeo block (BLOCK_ALSO)
        LANE_VIMEO_AUDIO: {LANE_VIMEO_AUDIO},
        LANE_DIRECT: {LANE_DIRECT},
        # WO-2048: a direct block pauses the whole process (BLOCK_ALSO)
        LANE_RESTING: {LANE_RESTING},
    }
    epoch_now = now.timestamp()
    lanes = []
    for lane in LANES:
        c = per_lane[lane]
        row = {
            "lane": lane,
            "status": None,
            "running_since": None,
            "waiting": waiting_in(lane),
            "done_24h": c["done"],
            "failed_24h": c["failed"],
            "skipped_24h": c["skipped"],
            "needs_person_24h": c["needs_person"],
            "blocks_24h": None,
            "last_log_line": None,
            "bottleneck": None,
            "unit": None,
            "capacity_per_day": None,
            "work_done_24h": None,
            "work_done_label": None,
            "turns_24h": None,
            "hours_with_work_24h": None,
            "expected_24h": None,
            "efficiency": None,
            "restarted_at": None,
            "since_restart_hours": None,
            "since_restart_turns": None,
            "since_restart_work_done": None,
            "since_restart_expected": None,
            "since_restart_efficiency": None,
            "light_window": None,
            "light": "gray",
            "light_reason": "",
        }
        if lane in drip_lanes:
            word, folder, st, keys, bottleneck, unit = drip_lanes[lane]
            blocked_until = max(float(st.get(k) or 0) for k in keys)
            is_running = word in running
            if not is_running:
                status = "not running"
            elif blocked_until > epoch_now:
                status = "blocked until " + datetime.fromtimestamp(
                    blocked_until
                ).strftime("%H:%M")
            else:
                status = "running"
            lane_blocks = [(a, b) for a, b, ln in blocks if ln in block_lanes[lane]]
            if blocked_until > epoch_now:
                lane_blocks.append((now, datetime.fromtimestamp(blocked_until)))
            first = first_line_time_since(folder, since)
            last = last_line_time(folder)
            up_from = since if first and first - since < timedelta(hours=1) else first
            up_to = (
                now
                if is_running
                else (datetime.strptime(last, TS_FMT) if last else None)
            )
            if lane == LANE_AUDIO:
                capacity: float | None = float(audio_cap)
            elif lane == LANE_RESTING:
                capacity = float(resting_cap)
            elif lane == LANE_VIMEO_AUDIO:
                # WO-2035: the most jobs the gap allows a day (a ceiling;
                # Whisper's own time is the usual limit)
                capacity = round(86400 / vimeo_gap, 1)
            else:
                capacity = turns_capacity(word)
            # WO-2023: the direct lane too. Its hours with no turn at all
            # (the Render gate, or every host left set aside) come out as
            # idle hours below, so a deferral now no longer wipes out the
            # hours it did work. Before this, "nothing workable right now"
            # graded the whole 24 hours as 0 hours and hid 212 files fed.
            work_waiting = lane_had_work(lane)
            waiting_for_light = (
                row["waiting"]
                if lane != LANE_YT
                else (row["waiting"] or 0) + (leads_now or 0)
            )
            restart = restarted.get(folder)
            work_from = (
                vimeo_audio_work_from(all_turns, in_vimeo_audio, since)
                if lane == LANE_VIMEO_AUDIO
                else None
            )

            # WO-2025: stretches it had nothing it could do: its drip's own
            # "waiting" lines, and for a capped lane the hours after the
            # day's cap was used (cap from the running process's flags)
            idle_spans = not_workable.get(lane, [])
            cap_spans: list[tuple[datetime, datetime]] = []
            if lane in CAPPED_LANES:
                today_key = {
                    LANE_AUDIO: "audio_downloads",
                    LANE_RESTING: "resting_downloads",
                }.get(lane, "vimeo_audio_downloads")
                cap_spans = cap_used_intervals(
                    [t for t, _ in downloads.get(lane, [])],
                    capacity or 0,
                    since,
                    now,
                    today=st.get("day"),
                    today_count=int((st.get("today") or {}).get(today_key) or 0),
                )
            out_spans = [(a, b) for a, b, _w in idle_spans] + cap_spans
            # WO-2048: what one of the day's slots is, in words
            slots = "Whisper jobs" if lane == LANE_RESTING else "downloads"

            def left_out(lo: datetime | None) -> tuple[float, str]:
                """(hours of [lo, now] taken out as not workable, a
                sentence saying why)."""
                if lo is None or up_to is None:
                    return 0.0, ""
                hours = _overlap_seconds(out_spans, lo, min(now, up_to)) / 3600
                if hours < 0.1:
                    return 0.0, ""
                whys = []
                caps = [a for a, b in cap_spans if b > lo]
                if caps:
                    at = " and ".join(f"{a:%H:%M} on {a:%b} {a.day}" for a in caps)
                    whys.append(
                        f"the daily cap of {capacity:.0f} {slots} was used"
                        f" (at {at}) until midnight"
                    )
                kinds = {w for a, b, w in idle_spans if b > lo}
                words = {
                    "set aside": "every item left was set aside after a try",
                    "all done": "every wanted page was done",
                    "empty": "its queue was empty or all set aside",
                    "gap": "it was waiting out a longer gap between Vimeo turns",
                    "cap": "",
                }
                whys += [words[k] for k in sorted(kinds) if words.get(k)]
                if not whys:
                    whys = ["the daily cap was used"]
                return hours, (
                    f"{hours:.1f} hours with nothing it could do are left out:"
                    f" {'; '.join(whys)}."
                )

            def grade(start: datetime, done: int, raw: int) -> dict:
                # An up, unblocked hour with no direct turn at all means the
                # Render gate held the lane back on purpose (the queue had
                # lines): not counted as an hour it could work.
                lo = up_from if start == since else start
                late = work_from is not None and lo is not None and work_from > lo
                if late:
                    lo = work_from  # WO-2004: no work was waiting before it
                out_h, note = left_out(lo)
                if lane == LANE_VIMEO_AUDIO and lo is not None:
                    gg = gap_grade(
                        starts=vimeo_starts,
                        ends=downloads.get(lane, []),
                        gap=vimeo_gap,
                        start=lo,
                        end=now,
                        up_from=lo,
                        up_to=up_to,
                        blocked=lane_blocks,
                        not_workable=out_spans,
                        work_waiting=work_waiting,
                    )
                    if gg["busy_hours"]:
                        note += (
                            f" Busy (a Whisper job, or the gap after a start) for"
                            f" {gg['busy_hours']:.1f} of {gg['work_hours']:.1f}"
                            " hours it could work."
                        )
                    return {
                        "hours": round((now - start).total_seconds() / 3600, 1),
                        "work_hours": gg["work_hours"],
                        "blocked_hours": gg["blocked_hours"],
                        "idle": 0,
                        "turns": raw,
                        "work_done": gg["work_done"],
                        "expected": gg["expected"],
                        "eff": gg["eff"],
                        "capacity_per_day": capacity,
                        "waiting": waiting_for_light,
                        "running": is_running,
                        "unit": unit,
                        "work_from": work_from if late else None,
                        "left_out_hours": round(out_h, 1),
                        "note": note.strip(),
                    }
                if lane in CAPPED_LANES and lo is not None:
                    cg = capped_grade(
                        downloads=downloads.get(lane, []),
                        cap=capacity or 0,
                        start=lo,
                        end=now,
                        up_from=lo,
                        up_to=up_to,
                        blocked=lane_blocks,
                        not_workable=[(a, b) for a, b, _w in idle_spans],
                        cap_intervals=cap_spans if work_waiting else [],
                    )
                    if not work_waiting:
                        cg.update(work_hours=0.0, expected=0.0, eff=None)
                    if cg["repeats"]:
                        note += (
                            f" {cg['repeats']} of its {cg['work_done']} {slots}"
                            " were repeat tries on an item already tried."
                            if lane == LANE_RESTING
                            else f" {cg['repeats']} of its {cg['work_done']}"
                            " downloads were repeat tries on an item already"
                            " downloaded."
                        )
                    return {
                        "hours": round((now - start).total_seconds() / 3600, 1),
                        "work_hours": cg["work_hours"],
                        "blocked_hours": cg["blocked_hours"],
                        "idle": 0,
                        "turns": raw,
                        "work_done": cg["work_done"],
                        "expected": cg["expected"],
                        "eff": cg["eff"],
                        "capacity_per_day": capacity,
                        "waiting": waiting_for_light,
                        "running": is_running,
                        "unit": unit,
                        "work_from": work_from if late else None,
                        "left_out_hours": round(out_h, 1),
                        "note": note.strip(),
                    }
                idle = (
                    idle_gate_hours(
                        turn_hours[lane],
                        start=start,
                        end=now,
                        up_from=lo,
                        up_to=up_to,
                        blocks=lane_blocks,
                    )
                    if lane == LANE_DIRECT
                    else 0
                )
                hours, blocked_h = hours_with_work(
                    start=start,
                    end=now,
                    up_from=lo,
                    up_to=up_to,
                    blocked=lane_blocks,
                    work_waiting=work_waiting,
                    idle_hours=idle,
                    not_workable=out_spans,
                )
                expected, eff = efficiency(capacity, done, hours)
                return {
                    "hours": round((now - start).total_seconds() / 3600, 1),
                    "work_hours": round(hours, 1),
                    "blocked_hours": blocked_h,
                    "idle": idle,
                    "turns": raw,
                    "work_done": done,
                    "expected": expected,
                    "eff": eff,
                    "capacity_per_day": capacity,
                    "waiting": waiting_for_light,
                    "running": is_running,
                    "unit": unit,
                    "work_from": work_from if late else None,
                    "left_out_hours": round(out_h, 1) if work_waiting else 0.0,
                    "note": note if work_waiting else "",
                }

            # useful use of the bottleneck: each item once, a repeat of an
            # item already tried the day before only if it reached a final
            # outcome (see useful_work()). For audio the download's outcome
            # line is logged when Whisper finishes, so it is the same count.
            full = grade(since, useful.get(lane, 0), turns_per_lane[lane])
            full["hours"] = 24.0
            since_r = None
            if restart is not None:
                # WO-2004: the same measures over [restart, now]; "already
                # tried" is judged against everything before the restart
                since_r = grade(
                    restart,
                    useful_work(all_turns, restart).get(lane, 0),
                    sum(1 for t in turns if t[1] == lane and t[0] >= restart),
                )
            colour, reason, window = pick_window(
                full=full, since_restart=since_r, restarted_at=restart
            )
            used = since_r if window == "since restart" else full
            if lane == LANE_DIRECT:
                _phrase = getattr(drip_mod, "direct_pacing_phrase", None)
                _pacing = direct_state.get("direct_host_pacing") or {}

                def pacing_text(host, _phrase=_phrase, _pacing=_pacing):
                    return _phrase(_pacing.get(host)) if _phrase else ""

                colour, reason = direct_light(
                    colour,
                    reason,
                    used=used,
                    waiting=row["waiting"],
                    direct_now=direct_now,
                    backoff_seconds=getattr(
                        drip_mod, "DIRECT_HOST_BACKOFF_SECONDS", None
                    ),
                    pacing=_pacing,
                    phrase=_phrase,
                )
                if drip_view is not None and colour != "gray":
                    colour, reason = nothing_now_light(
                        colour,
                        reason,
                        used=used,
                        waiting=row["waiting"],
                        workable=drip_view["workable"],
                        note=direct_nothing_sentence(drip_view),
                    )
                row["workable_now"] = direct_workable
                if drip_view is not None:
                    # WO-2046: lines on origin/main its copy does not hold yet
                    row["not_in_drip_copy"] = drip_view["not_in_copy"]
                row["deferred_hosts_now"] = {
                    h: {
                        "lines": v["lines"],
                        "until": datetime.fromtimestamp(v["until"]).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        # WO-2032: "backing off, 24 h between tries"
                        "pacing": pacing_text(h),
                    }
                    for h, v in sorted(direct_now["hosts"].items())
                }
                row["lines_set_aside_now"] = direct_now["lines_held"]
                row["parked_in_queue"] = queues_now.get(Q_T3_PARKED)
            elif lane == LANE_VIMEO:
                colour, reason = nothing_now_light(
                    colour,
                    reason,
                    used=used,
                    waiting=row["waiting"],
                    workable=vimeo_now["workable"],
                    note=vimeo_wait_sentence(vimeo_now),
                )
                row["workable_now"] = vimeo_now["workable"]
                row["items_set_aside_now"] = vimeo_now["held"]
            if work_from is not None:
                # WO-2004: when its work first waited (vimeo_audio_work_from)
                row["work_waiting_since"] = work_from.strftime(TS_FMT)
            if since_r is not None:
                row.update(
                    restarted_at=restart.strftime("%Y-%m-%d %H:%M"),
                    since_restart_hours=since_r["hours"],
                    since_restart_turns=since_r["turns"],
                    since_restart_work_done=since_r["work_done"],
                    since_restart_expected=since_r["expected"],
                    since_restart_efficiency=since_r["eff"],
                )
            row.update(
                status=status,
                running_since=proc(word).get("started"),
                blocks_24h=sum(1 for a, _b, ln in blocks if ln == lane and a >= since),
                last_log_line=last,
                bottleneck=bottleneck,
                unit=unit,
                capacity_per_day=capacity,
                work_done_24h=full["work_done"],
                turns_24h=full["turns"],
                work_done_label=f"{unit[0].upper()}{unit[1:]} on new items in the"
                " last 24 hours (each item once)",
                hours_with_work_24h=full["work_hours"],
                expected_24h=full["expected"],
                efficiency=full["eff"],
                light_window=window,
                light=colour,
                light_reason=reason,
            )
            # WO-2047: a worktree behind main, or a process on old code
            found = code_findings(
                lag,
                read_code_stamp(folder),
                proc(word).get("started") if is_running else None,
                epoch_now,
            )
            if found:
                row["light"], row["light_reason"] = code_light(
                    row["light"], row["light_reason"], found
                )
                row["code_checks"] = found
            if lane in CAPPED_LANES:
                # WO-2025: graded on downloads made, each one daily slot
                row["work_done_label"] = (
                    "Whisper jobs started in the last 24 hours (each used one"
                    " of the day's slots)"
                    if lane == LANE_RESTING
                    else "Audio downloads made in the last 24 hours (each used"
                    " one of the day's slots)"
                )
            # WO-2025: the stretches taken out of its hours, with why, so
            # drip_diagnose.py does not report them as unexplained idle
            spans = [(a, b, w) for a, b, w in idle_spans] + [
                (a, b, "cap") for a, b in cap_spans
            ]
            row["not_workable"] = [
                {
                    "from": max(a, since).strftime(TS_FMT),
                    "to": min(b, now).strftime(TS_FMT),
                    "why": w,
                }
                for a, b, w in sorted(spans)
                if b > since and a < now
            ]
            if lane == LANE_RESTING and not resting_on:
                # WO-2048: the direct drip was not started with this lane
                row.update(
                    status="off",
                    light="gray",
                    light_window=None,
                    light_reason="The resting lane is off: the direct drip was"
                    " not started with resting in --lanes (--lanes"
                    " direct,resting turns it on).",
                )
                row.pop("code_checks", None)
        elif lane == LANE_RENDER:
            row.update(
                status=f"{stats.get('active_jobs', 0)} jobs running"
                if stats
                else "not read",
                done_24h=None,
                failed_24h=None,
                skipped_24h=None,
                needs_person_24h=None,
                bottleneck="Two Render Whisper workers, one chunk at a time each",
                # Only worker/main.py ever finishes a chunk or a job
                # (crud.report_chunk_result()), so the change in the
                # all-time counters between two snapshots is the two
                # workers' work. jobs_completed_last_24h is NOT used: it
                # filters on updated_at, which any later write to a
                # finished job moves.
                **render_lane(
                    stats=stats,
                    prev_counters=then_counters,
                    prev_hours=counters_hours,
                    waiting=row["waiting"],
                    had_work=lane_had_work(lane),
                ),
            )
        else:
            row.update(
                status="no lane",
                bottleneck="None: no lane takes these yet",
                unit="meetings",
                light="gray",
                light_reason="No lane takes these; they wait for a person or a new lane.",
            )
        lanes.append(row)

    # ---- hourly --------------------------------------------------------
    hourly_c: Counter = Counter()
    for ts, lane, step, outcome, _item in turns:
        hourly_c[
            (ts.strftime("%Y-%m-%d %H:00"), lane, step, outcome or "other turn")
        ] += 1
    hourly = [
        {"hour": h, "lane": lane, "step": step, "outcome": o, "count": n}
        for (h, lane, step, o), n in sorted(hourly_c.items())
    ]

    meta = {
        "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "window_start": since.isoformat(timespec="minutes"),
        "queue_24h_ago_from": then_source or "not available yet",
        "precedence": PRECEDENCE + [Q_UNLISTED],
        # headers for the lanes table: each says what the column counts
        "column_labels": {
            "waiting": "Meetings waiting now",
            "done_24h": "Finished in the last 24 hours",
            "failed_24h": "Failed in the last 24 hours",
            "skipped_24h": "Skipped in the last 24 hours",
            "needs_person_24h": "Sent to a person in the last 24 hours",
            "blocks_24h": "Blocks in the last 24 hours",
            "capacity_per_day": "Most it can do in a day (in its unit)",
            "work_done_24h": "Useful work in the last 24 hours (each item once)",
            "turns_24h": "All turns in the last 24 hours, repeats included",
            "hours_with_work_24h": "Hours it had work and was not blocked",
            "expected_24h": "Work expected in those hours",
            "efficiency": "Work done / work expected",
            "restarted_at": "When the drip last restarted (in the 24 hours)",
            "since_restart_hours": "Hours since the drip restarted",
            "since_restart_work_done": "Useful work since the restart",
            "since_restart_expected": "Work expected since the restart",
            "since_restart_efficiency": "Work done / work expected, since the restart",
            "light_window": "Which hours the light is graded on",
            "code_checks": "Old code: worktree behind main, or a drip not"
            " restarted on new code (WO-2047)",
        },
        # WO-2047: the drip worktree against origin/main
        "drip_worktree": {k: lag.get(k) for k in ("head", "behind", "behind_hours")},
        "reconcile": reconcile(queues, assigned, {Q_UNLISTED: unlisted}),
        "resting_rules": dict(resting_rules),
        "wanted_lists_read": sorted(wanted),
        "problems": problems,
    }
    for name, rows in (
        ("lanes", lanes),
        ("hourly", hourly),
        ("queues", queues),
        ("meta", meta),
    ):
        (args.out / f"{name}.json").write_text(json.dumps(rows, indent=1))
    print(
        json.dumps(
            {
                "out": str(args.out),
                "lanes": len(lanes),
                "hourly_rows": len(hourly),
                "reconcile_equal": meta["reconcile"]["equal"],
                "problems": problems,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

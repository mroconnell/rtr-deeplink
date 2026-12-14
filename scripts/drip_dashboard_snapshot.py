#!/usr/bin/env python3
"""WO-1994: read-only snapshot of the drip lanes and their queues, for the
"Drip lanes and queues" dashboard (a claude.ai Data artifact).

What it reads (never writes to any of these):
  - ~/.rtr/{youtube,vimeo,direct}_drip/drip.log and state.json
    (the three drip processes started from scripts/youtube_drip.py)
  - the live tier-3 queue in the drip's own worktree
    (RTR_DRIP_WORKTREE, default ~/rtr-deeplink-drip-worktree)
  - ~/.rtr/youtube_drip/leads_queue.csv and leads_progress.json
  - the Archive's read-only GET /internal/transcription-queue-stats and
    GET /internal/transcription-backlog (token from the drip worktree's
    .env; the token is never printed)

What it writes: four JSON files under --out (default ~/.rtr/dashboard/):
  lanes.json   one row per lane: waiting now, done/failed/skipped in 24h
  hourly.json  one row per (hour, lane, outcome) for the last 24 hours
  queues.json  one row per queue: waiting now and 24 hours ago
  meta.json    when it ran and what it could not read
and appends one line per run to history.jsonl (queue sizes), which is
where "24 hours ago" comes from once a day of history exists.

It makes no request to YouTube or Vimeo. Run it from any checkout:
  python3 scripts/drip_dashboard_snapshot.py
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

HOME = Path.home()
STATE_ROOT = HOME / ".rtr"
DRIP_WORKTREE = Path(
    os.environ.get("RTR_DRIP_WORKTREE", HOME / "rtr-deeplink-drip-worktree")
)
# any checkout of this repo; only used for `git fetch` + reading origin/main
MAIN_REPO = Path(
    os.environ.get("RTR_DEEPLINK_REPO", Path(__file__).resolve().parents[1])
)
QUEUE_REL = "scripts/tier3_auto_transcription_queue.txt"
DEFERRED_REL = "scripts/tier3_long_meetings_deferred.txt"
ROBOTS_DISALLOWED_REL = "scripts/vimeo_robots_disallowed_queue.txt"

LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] +(\S+) +(\S+)")

# lane -> (log folder, {log word: outcome})
# outcome is one of: done, failed, skipped, needs_person
LANE_RULES: dict[str, tuple[str, dict[str, str]]] = {
    "YouTube captions": (
        "youtube_drip",
        {
            "captions INGESTED": "done",
            "captions FAILED": "failed",
            "captions SKIPPED": "skipped",
        },
    ),
    "YouTube queue to pages": (
        "youtube_drip",
        {
            "feed [OK]": "done",
            "feed [FAIL]": "failed",
            "feed [SKIP]": "skipped",
            "feed [NO-OWNER]": "skipped",
        },
    ),
    "Whisper (audio)": (
        "youtube_drip",
        {
            "audio INGESTED": "done",
            "audio-req INGESTED": "done",
            "audio FAILED": "failed",
            "audio-req FAILED": "failed",
            "audio SKIPPED": "skipped",
            "audio-req SKIPPED": "skipped",
        },
    ),
    "YouTube channel leads": (
        "youtube_drip",
        {
            "leads pass": "done",
            "leads needs-human": "needs_person",
            "leads off-mission": "skipped",
            "leads wrong-government": "skipped",
            "leads no-meetings-on-channel": "skipped",
        },
    ),
    "Vimeo captions": (
        "vimeo_drip",
        {
            "vimeo INGESTED": "done",
            "vimeo FAILED": "failed",
            "vimeo MARKED": "skipped",
            # WO-1997: handed to the Vimeo Whisper lane (human check, no captions)
            "vimeo GATED": "skipped",
        },
    ),
    # WO-1997: gated Vimeo videos sent to local Whisper, own daily budget.
    "Vimeo Whisper (audio)": (
        "vimeo_drip",
        {"vimeo-audio INGESTED": "done", "vimeo-audio FAILED": "failed"},
    ),
    # WO-1997: Vimeo videos robots.txt disallows on every path; filed, not fetched.
    "Vimeo robots.txt disallowed": ("vimeo_drip", {"vimeo ROBOTS": "skipped"}),
    "Direct files": (
        "direct_drip",
        {
            "direct [OK]": "done",
            "direct [FAIL]": "failed",
            "direct [SKIP]": "skipped",
            "direct PARKED": "skipped",
        },
    ),
}

# which process (by its --lanes argument) and which state key carry a lane
LANE_PROCESS = {
    "YouTube captions": ("captions", "youtube_drip", "blocked_until"),
    "YouTube queue to pages": ("captions", "youtube_drip", "blocked_until"),
    "Whisper (audio)": ("audio", "youtube_drip", "audio_blocked_until"),
    "YouTube channel leads": ("leads", "youtube_drip", "blocked_until"),
    "Vimeo captions": ("vimeo", "vimeo_drip", "vimeo_blocked_until"),
    "Vimeo Whisper (audio)": ("vimeo", "vimeo_drip", "vimeo_blocked_until"),
    "Vimeo robots.txt disallowed": ("vimeo", "vimeo_drip", "vimeo_blocked_until"),
    "Direct files": ("direct", "direct_drip", "blocked_until"),
}


def parse_log(folder: str, since: datetime) -> list[tuple[datetime, str, str]]:
    """(time, lane, outcome) for every outcome line since `since`."""
    path = STATE_ROOT / folder / "drip.log"
    out: list[tuple[datetime, str, str]] = []
    if not path.exists():
        return out
    since_s = since.strftime("%Y-%m-%d %H:%M:%S")
    with path.open(errors="replace") as fh:
        for line in fh:
            m = LINE_RE.match(line)
            if not m or m.group(1) < since_s:
                continue
            key = f"{m.group(2)} {m.group(3)}"
            key = re.sub(r"\[(OK|FAIL|SKIP|NO-OWNER)\].*", r"[\1]", key)
            for lane, (lane_folder, rules) in LANE_RULES.items():
                if lane_folder == folder and key in rules:
                    ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    out.append((ts, lane, rules[key]))
                    break
    return out


def count_blocks(folder: str, since: datetime) -> int:
    path = STATE_ROOT / folder / "drip.log"
    if not path.exists():
        return 0
    since_s = since.strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    with path.open(errors="replace") as fh:
        for line in fh:
            m = LINE_RE.match(line)
            if m and m.group(1) >= since_s and "] BLOCK" in line[:40]:
                n += 1
    return n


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


def running_lanes() -> dict[str, str]:
    """lane word -> start time of the process carrying it."""
    out = subprocess.run(
        ["ps", "-axo", "lstart=,command="], capture_output=True, text=True
    ).stdout
    found: dict[str, str] = {}
    for line in out.splitlines():
        if "youtube_drip.py" not in line or "caffeinate" in line:
            continue
        m = re.search(r"--lanes\s+(\S+)", line)
        lanes = m.group(1).split(",") if m else ["captions", "feed", "audio"]
        started = " ".join(line.split()[:5])
        try:
            started = datetime.strptime(started, "%a %b %d %H:%M:%S %Y").strftime(
                "%Y-%m-%d %H:%M"
            )
        except ValueError:
            pass
        for lane in lanes:
            found[lane] = started
    return found


def state_value(folder: str, key: str) -> float:
    try:
        return float(json.loads((STATE_ROOT / folder / "state.json").read_text())[key])
    except Exception:
        return 0.0


def queue_by_host(text: str, skip: set[str] = frozenset()) -> Counter:
    """Queue lines by video host, leaving out links the drips already
    processed (`fed`) or parked -- the queue file itself only shrinks when
    the daily `youtube_drip.py advance` step lands on main."""
    c: Counter = Counter()
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        raw = line.split("\t", 1)[0].strip()
        if raw in skip:
            continue
        url = raw.lower()
        if "youtu" in url:
            c["YouTube"] += 1
        elif "vimeo" in url:
            c["Vimeo"] += 1
        elif "drive.google.com" in url:
            c["Google Drive"] += 1
        else:
            c["Other direct files"] += 1
    return c


def git_show_main(rel: str) -> str | None:
    """The file as it is on origin/main (after a fetch, which changes no
    working tree). The drip worktree's own copy is not updated while the
    drips run, so it is not the current queue."""
    subprocess.run(
        ["git", "-C", str(MAIN_REPO), "fetch", "-q", "origin", "main"],
        capture_output=True,
    )
    r = subprocess.run(
        ["git", "-C", str(MAIN_REPO), "cat-file", "-p", f"origin/main:{rel}"],
        capture_output=True,
        text=True,
    )
    return r.stdout if r.returncode == 0 else None


def processed_links() -> set[str]:
    out: set[str] = set()
    for folder in ("youtube_drip", "vimeo_drip", "direct_drip"):
        try:
            st = json.loads((STATE_ROOT / folder / "state.json").read_text())
        except Exception:
            continue
        for key in ("fed", "direct_parked"):
            out.update(st.get(key) or [])
    return out


def audio_waiting(folder: str = "youtube_drip", key: str = "audio_queue") -> int | None:
    try:
        st = json.loads((STATE_ROOT / folder / "state.json").read_text())
        return len(st.get(key) or [])
    except Exception:
        return None


def count_lines(text: str | None) -> int | None:
    if text is None:
        return None
    return sum(1 for ln in text.splitlines() if ln.strip() and not ln.startswith("#"))


def split_backlog(pages: list[dict]) -> dict[str, int]:
    """WO-1998: sort the Archive's waiting pages by what is holding each one,
    so a page is counted once on the dashboard.

    A YouTube page already in the drip's audio queue is counted there (the
    audio queue row), not here. The rest are either never tried by the
    captions lane, or tried and skipped/failed with no queue taking them.
    """
    try:
        st = json.loads((STATE_ROOT / "youtube_drip" / "state.json").read_text())
    except Exception:
        st = {}
    in_audio = {a.get("slug") for a in st.get("audio_queue") or []}
    tried = st.get("captions_done") or {}
    out = Counter()
    for p in pages:
        slug = p.get("slug")
        if (p.get("platform") or "") != "youtube":
            out["other platform"] += 1
        elif slug in in_audio:
            out["in audio queue"] += 1
        elif slug in tried:
            out["stuck"] += 1
        else:
            out["never tried"] += 1
    return {
        k: out.get(k, 0)
        for k in ("never tried", "in audio queue", "stuck", "other platform")
    }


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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=STATE_ROOT / "dashboard")
    ap.add_argument("--skip-archive", action="store_true")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    now = datetime.now()
    since = now - timedelta(hours=24)
    problems: list[str] = []

    events: list[tuple[datetime, str, str]] = []
    for folder in ("youtube_drip", "vimeo_drip", "direct_drip"):
        events += parse_log(folder, since)

    # ---- Archive -------------------------------------------------------
    stats = backlog = None
    if not args.skip_archive:
        try:
            stats = archive_get("/internal/transcription-queue-stats", 120)
        except Exception as e:
            problems.append(f"Archive stats not read: {type(e).__name__}")
        try:
            b = archive_get("/internal/transcription-backlog", 300)
            backlog = b["pages"] if b else None
        except Exception as e:
            problems.append(f"Archive backlog not read: {type(e).__name__}")

    # ---- queues --------------------------------------------------------
    qtext = git_show_main(QUEUE_REL)
    q_now = queue_by_host(qtext, processed_links()) if qtext else Counter()
    if qtext is None:
        problems.append("tier-3 queue not read from origin/main")
    deferred_now = None
    dtext = git_show_main(DEFERRED_REL)
    if dtext is not None:
        deferred_now = count_lines(dtext)
    # WO-1997: the tracked file plus the Vimeo drip's not-yet-folded buffer.
    robots_now = count_lines(git_show_main(ROBOTS_DISALLOWED_REL)) or 0
    robots_buffer = (
        DRIP_WORKTREE / "scripts" / "vimeo_robots_disallowed_queue.local.txt"
    )
    if robots_buffer.exists():
        robots_now += count_lines(robots_buffer.read_text()) or 0

    leads_now = None
    try:
        with (STATE_ROOT / "youtube_drip" / "leads_queue.csv").open() as fh:
            urls = {r["channel_url"] for r in csv.DictReader(fh)}
        done = set(
            json.loads(
                (STATE_ROOT / "youtube_drip" / "leads_progress.json").read_text()
            ).get("done_urls", [])
        )
        leads_now = len(urls - done)
    except Exception as e:
        problems.append(f"leads queue not read: {type(e).__name__}")

    split = split_backlog(backlog) if backlog is not None else None
    queues_now: dict[str, int | None] = {
        "Tier-3 queue: YouTube": q_now.get("YouTube", 0),
        "Tier-3 queue: Vimeo": q_now.get("Vimeo", 0),
        "Tier-3 queue: Google Drive": q_now.get("Google Drive", 0),
        "Tier-3 queue: other direct files": q_now.get("Other direct files", 0),
        "Long meetings set aside": deferred_now,
        "Whisper audio queue (on this Mac)": audio_waiting(),
        "Vimeo Whisper audio queue (on this Mac)": audio_waiting(
            "vimeo_drip", "vimeo_audio_queue"
        ),
        "Vimeo robots.txt disallowed": robots_now,
        "YouTube channels not yet checked": leads_now,
        # WO-1998: the Archive's waiting pages, split so each is counted once.
        # Pages already in the audio queue are left out (that row has them).
        "YouTube pages not yet tried for captions": split["never tried"]
        if split
        else None,
        "YouTube pages stuck (captions skipped or failed, in no queue)": split["stuck"]
        if split
        else None,
        "Other pages waiting for a transcript (not YouTube)": split["other platform"]
        if split
        else None,
        "Archive pages with no transcript (all)": stats.get("backlog_no_transcript")
        if stats
        else None,
    }

    # 24 hours ago: from our own history if we have it, else git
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
    then_source = f"snapshot {old[-1]['at']}" if old else ""
    queues = []
    for name, n in queues_now.items():
        prev = then.get(name)
        queues.append(
            {
                "queue": name,
                "waiting_now": n,
                "waiting_24h_ago": prev,
                "change": (n - prev) if (n is not None and prev is not None) else None,
            }
        )

    with hist_path.open("a") as fh:
        fh.write(
            json.dumps({"at": now.isoformat(timespec="minutes"), "queues": queues_now})
            + "\n"
        )

    # ---- lanes ---------------------------------------------------------
    running = running_lanes()
    lane_waiting = {
        "YouTube captions": queues_now["YouTube pages not yet tried for captions"],
        "YouTube queue to pages": queues_now["Tier-3 queue: YouTube"],
        "Whisper (audio)": queues_now["Whisper audio queue (on this Mac)"],
        "YouTube channel leads": leads_now,
        "Vimeo captions": queues_now["Tier-3 queue: Vimeo"],
        "Vimeo Whisper (audio)": queues_now["Vimeo Whisper audio queue (on this Mac)"],
        "Vimeo robots.txt disallowed": queues_now["Vimeo robots.txt disallowed"],
        "Direct files": (
            q_now.get("Google Drive", 0) + q_now.get("Other direct files", 0)
        ),
    }
    per_lane: dict[str, Counter] = {lane: Counter() for lane in LANE_RULES}
    for _, lane, outcome in events:
        per_lane[lane][outcome] += 1

    lanes = []
    epoch_now = now.timestamp()
    for lane in LANE_RULES:
        word, folder, block_key = LANE_PROCESS[lane]
        blocked_until = state_value(folder, block_key)
        if word not in running:
            status = "not running"
        elif blocked_until > epoch_now:
            status = "blocked until " + datetime.fromtimestamp(blocked_until).strftime(
                "%H:%M"
            )
        else:
            status = "running"
        c = per_lane[lane]
        lanes.append(
            {
                "lane": lane,
                "status": status,
                "running_since": running.get(word),
                "waiting": lane_waiting[lane],
                "done_24h": c["done"],
                "failed_24h": c["failed"],
                "skipped_24h": c["skipped"],
                "needs_person_24h": c["needs_person"],
                "blocks_24h": count_blocks(folder, since)
                if lane in ("Vimeo captions", "YouTube captions")
                else None,
                "last_log_line": last_line_time(folder),
            }
        )
    if stats:
        lanes.append(
            {
                "lane": "Cloud Whisper workers (Render)",
                "status": f"{stats.get('active_jobs', 0)} jobs running",
                "running_since": None,
                "waiting": stats.get("backlog_no_transcript"),
                "done_24h": stats.get("jobs_completed_last_24h"),
                "failed_24h": None,
                "skipped_24h": None,
                "needs_person_24h": None,
                "blocks_24h": None,
                "last_log_line": None,
            }
        )

    # ---- hourly --------------------------------------------------------
    hourly_c: Counter = Counter()
    for ts, lane, outcome in events:
        hourly_c[(ts.strftime("%Y-%m-%d %H:00"), lane, outcome)] += 1
    hourly = [
        {"hour": h, "lane": lane, "outcome": o, "count": n}
        for (h, lane, o), n in sorted(hourly_c.items())
    ]

    meta = {
        "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "window_start": since.isoformat(timespec="minutes"),
        "queue_24h_ago_from": then_source or "not available yet",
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
                "problems": problems,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

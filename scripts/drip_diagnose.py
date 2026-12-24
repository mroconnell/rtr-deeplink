#!/usr/bin/env python3
"""WO-2001: explain why a drip lane is yellow, red, or idle with work waiting.

Read-only. It reads the dashboard snapshot that
scripts/drip_dashboard_snapshot.py (WO-1999) writes, plus each drip's own
drip.log, state.json and alerts.log, and the tier-3 queue as it is on the
local origin/main ref (`git cat-file`, no fetch). It makes no network
request and changes no file other than its own diagnosis.json.

What it looks at (see run_checks()):
  - each lane whose light is yellow or red, or gray while meetings wait;
  - each queue over --big-queue meetings whose lane is not green;
  - each "No lane yet" queue over --big-queue meetings ("needs a lane");
  - the snapshot's own reconciliation and "problems".

Each finding is a dict:
  id               "<lane>|<check>|<item>", stable between runs
  lane, queue      queue is "" when the finding is about the whole lane
  severity         "red" or "yellow"
  check            which check found it
  evidence         {"numbers": {...}, "examples": [up to 5 lines or items]}
  kind             "reporting"  the dashboard itself is wrong or blind
                   "one-off"    a state cleanup or a single item to move
                   "long-term"  needs a code change
                   "decision"   needs Ryan: a trade-off
  suggested_action plain words
  auto_fixable     True only for a one-off that is safe and reversible
                   (defer or park one item, with a state.json backup).
                   This tool never applies it.

Output (WO-2004), in the dashboard folder or --out:
  diagnosis.json           a list of flat finding rows (id, lane, queue,
                           severity, check, kind, suggested_action,
                           auto_fixable, evidence_summary), so a dashboard
                           table can render it as a dataset
  diagnosis_evidence.json  each finding's nested evidence, by id
  diagnosis_lanes.json     run times and a summary per lane
and a short markdown report on stdout, for Ryan (--json-only prints only
the file paths).

Restarts (WO-2004): when a drip restarted inside the window ("drip start"
in its log), the block and repeat checks judge only what happened after the
restart. Evidence that is all from before it becomes a "reporting" finding
that says it will clear itself.

Facts only: every number comes from a file it read. Where a file does not
say why something happened, the finding says that, rather than guessing.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import drip_dashboard_snapshot as snap  # noqa: E402

STATE_ROOT = snap.STATE_ROOT
FOLDERS = ("youtube_drip", "vimeo_drip", "direct_drip")
LANE_FOLDER = {
    snap.LANE_YT: "youtube_drip",
    snap.LANE_AUDIO: "youtube_drip",
    snap.LANE_VIMEO: "vimeo_drip",
    snap.LANE_VIMEO_AUDIO: "vimeo_drip",
    snap.LANE_DIRECT: "direct_drip",
    snap.LANE_RESTING: "direct_drip",  # WO-2048: runs in the direct process
}
# a YouTube block pauses the audio lane too (as in the snapshot)
BLOCK_LANES = {
    snap.LANE_YT: {snap.LANE_YT},
    snap.LANE_AUDIO: {snap.LANE_YT, snap.LANE_AUDIO},
    snap.LANE_VIMEO: {snap.LANE_VIMEO},
    # WO-2004: only a whole-process block pauses it (snap.BLOCK_ALSO)
    snap.LANE_VIMEO_AUDIO: {snap.LANE_VIMEO_AUDIO},
    snap.LANE_DIRECT: {snap.LANE_DIRECT},
    # WO-2048: a direct block pauses the whole process (snap.BLOCK_ALSO)
    snap.LANE_RESTING: {snap.LANE_RESTING},
}
# WO-2004: the deferred_until key prefixes each lane writes (youtube_drip:
# "vimeo|<slug>", "vimeo-audio|<slug>", "direct|<url>", "direct-host|<host>"),
# so one lane's deferrals are not read as another's. A lane not named here
# counts every deferral in its state file.
DEFER_PREFIXES = {
    snap.LANE_VIMEO: {"vimeo"},
    snap.LANE_VIMEO_AUDIO: {"vimeo-audio"},
    snap.LANE_DIRECT: {"direct", "direct-host"},
    snap.LANE_RESTING: {"resting"},  # WO-2048: "resting|<slug>"
}
# scripts/youtube_drip.py DEFAULT_DIRECT_LOW_WATER: the direct drip waits
# while Render has this many pages or more
DIRECT_LOW_WATER = 10
BIG_QUEUE = 200
STALE_SNAPSHOT_HOURS = 2

START_RE = re.compile(r"drip start: .*?spacing=(\d+(?:\.\d+)?)s")
_SECRET_PARAM_RE = re.compile(
    r"((?:signature|sig|token|key|auth|policy|credential|expires|x-amz-[a-z-]+)=)"
    r"[^&\s)'\"]+",
    re.IGNORECASE,
)


# ---- small helpers -----------------------------------------------------------


def scrub(line: str, width: int = 220) -> str:
    """A log line safe to show: signed-URL parameters masked, cut short."""
    return _SECRET_PARAM_RE.sub(r"\1...", line.rstrip("\n"))[:width]


def line_time(line: str) -> datetime | None:
    m = snap.LINE_RE.match(line)
    return datetime.strptime(m.group(1), snap.TS_FMT) if m else None


def parse_at(value: str) -> datetime:
    """meta.json's "at" (with offset) or "window_start" (naive), as naive
    local time, the clock drip.log is written in."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def hhmm(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def finding(
    lane: str,
    check: str,
    item: str,
    *,
    severity: str,
    kind: str,
    numbers: dict,
    examples: list[str] | None = None,
    action: str,
    queue: str = "",
    auto_fixable: bool = False,
) -> dict:
    return {
        "id": f"{lane}|{check}|{item}",
        "lane": lane,
        "queue": queue,
        "severity": severity,
        "check": check,
        "evidence": {"numbers": numbers, "examples": (examples or [])[:5]},
        "kind": kind,
        "suggested_action": action,
        "auto_fixable": auto_fixable,
    }


def _plain(key: str, value) -> str:
    words = key.replace("_", " ")
    if isinstance(value, float):
        value = f"{value:g}"
    return f"{words} {value}"


def evidence_summary(f: dict) -> str:
    """WO-2004: a finding's evidence as one plain sentence, for a table
    cell. Only the flat numbers are named (a dict-valued number, such as
    blocks per item, is left to the evidence file), and only facts already
    in the finding are used."""
    nums = f["evidence"]["numbers"]
    parts = [
        _plain(k, v)
        for k, v in nums.items()
        if v is not None and not isinstance(v, (dict, list))
    ]
    if not parts:
        ex = f["evidence"]["examples"]
        return (str(ex[0]) if ex else "No numbers; see the suggested action.")[:220]
    text = "; ".join(parts[:6]) + "."
    return text[0].upper() + text[1:]


ROW_FIELDS = (
    "id",
    "lane",
    "queue",
    "severity",
    "check",
    "kind",
    "suggested_action",
    "auto_fixable",
    "evidence_summary",
)


def finding_rows(findings: list[dict]) -> list[dict]:
    """WO-2004: diagnosis.json's rows, flat, one per finding, for a
    dashboard table. The nested evidence goes to diagnosis_evidence.json,
    keyed by the same id."""
    rows = []
    for f in findings:
        row = {k: f.get(k) for k in ROW_FIELDS if k != "evidence_summary"}
        row["evidence_summary"] = evidence_summary(f)
        rows.append(row)
    return rows


# ---- reading a drip folder ---------------------------------------------------


def window_turns(
    lines: list[str],
    folder: str,
    since: datetime,
    now: datetime,
    lead_channels: dict | None = None,
):
    """(time, lane, step, outcome, item, raw line) for each turn in
    [since, now], classified by the snapshot's own parser (with the same
    leads_results.jsonl channel keys) so a turn here is exactly a turn on
    the dashboard."""
    parsed = snap.parse_log(
        lines, folder, since, lead_channels=lead_channels, keep_lines=True
    )
    return [t for t in parsed["turns"] if since <= t[0] <= now]


def restarts_in(lines: list[str]) -> list[datetime]:
    """Every "drip start" line's time, in order."""
    return sorted(
        ts for ln in lines if snap.RESTART_RE.match(ln) and (ts := line_time(ln))
    )


def block_events(
    lines: list[str],
    folder: str,
    since: datetime,
    now: datetime,
    restarts: list[datetime] | None = None,
):
    """Every BLOCK line that overlaps [since, now]: (start, end, lane, item,
    reason, raw line). `reason` is the text after the item, with numbers
    taken out, so the same refusal on two videos reads the same. As in the
    snapshot, a block ends at the next drip restart, and a whole-process
    block also counts for the lane in snap.BLOCK_ALSO."""
    out = []
    earliest = since - timedelta(hours=5)
    restarts = restarts if restarts is not None else restarts_in(lines)
    for line in lines:
        ts = line_time(line)
        if ts is None or ts < earliest or ts > now:
            continue
        b = snap.BLOCK_RE.search(line[:80])
        if not b or b.group(1) not in snap.BLOCK_LANE.get(folder, {}):
            continue
        end = ts + timedelta(minutes=int(b.group(2)))
        end = next((r for r in restarts if ts < r < end), end)
        if end < since:
            continue
        after = line[line.find(") ", 0, 80) + 2 :]
        item = snap.turn_item("blocked", after)
        tail = after.split(" -- ", 1)[-1]
        reason = tail.split(":", 1)[1] if item.startswith("page:") else tail
        reason = re.sub(r"\d+", "#", reason).strip()[:160]
        lanes = [snap.BLOCK_LANE[folder][b.group(1)]]
        if (folder, b.group(1)) in snap.BLOCK_ALSO:
            lanes.append(snap.BLOCK_ALSO[(folder, b.group(1))])
        for lane in lanes:
            out.append((ts, end, lane, item, reason, line))
    return out


def last_restart(drip: dict, since: datetime, now: datetime) -> datetime | None:
    return snap.last_restart(restarts_in(drip.get("lines") or []), since, now)


def spacing_seconds(lines: list[str]) -> float:
    """The --spacing-seconds the drip last started with (its "drip start"
    line), or the drip's default."""
    for line in reversed(lines):
        m = START_RE.search(line)
        if m:
            return float(m.group(1))
    return snap.DEFAULT_SPACING


def load_drip(folder: str, root: Path = STATE_ROOT) -> dict:
    base = root / folder
    lines: list[str] = []
    if (base / "drip.log").exists():
        with (base / "drip.log").open(errors="replace") as fh:
            lines = fh.read().splitlines()
    try:
        state = json.loads((base / "state.json").read_text())
    except Exception:
        state = {}
    alerts: list[str] = []
    if (base / "alerts.log").exists():
        alerts = (base / "alerts.log").read_text(errors="replace").splitlines()
    # WO-2004: the channel each leads verdict was about, as the snapshot reads it
    channels = snap.load_lead_channels(base / "leads_results.jsonl")
    return {"lines": lines, "state": state, "alerts": alerts, "lead_channels": channels}


def queue_lines_from_main(repo: Path, rel: str = snap.QUEUE_REL) -> list[str] | None:
    """A queue file on the local origin/main ref (no fetch)."""
    r = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-p", f"origin/main:{rel}"],
        capture_output=True,
        text=True,
    )
    return r.stdout.splitlines() if r.returncode == 0 else None


def host_key(url: str) -> str:
    """The direct drip's host unit (youtube_drip.direct_host_key, WO-2000):
    every Google Drive link shape is one host. Kept here so this tool does
    not import youtube_drip."""
    low = url.lower()
    if "drive.google.com" in low or "drive.usercontent.google.com" in low:
        return "google-drive"
    if "docs.google.com" in low:
        return "google-drive"
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "").lower()


# ---- the checks --------------------------------------------------------------


def direct_held_text(row: dict) -> str:
    """WO-2023: "all 67 waiting lines are on Google Drive, set aside until
    10:45" from the snapshot's direct lane row, or "" when the row says the
    lane has a line it could try (or carries no deferral numbers)."""
    hosts = row.get("deferred_hosts_now") or {}
    one_by_one = row.get("lines_set_aside_now") or 0
    if (
        row.get("workable_now") != 0
        or not (hosts or one_by_one)
        or row.get("not_in_drip_copy")
    ):
        return ""
    parts = [
        f"{v['lines']} on {snap.HOST_NAMES.get(h, h)} until {v['until'][-5:]}"
        for h, v in sorted(hosts.items())
    ]
    if one_by_one:
        parts.append(f"{one_by_one} set aside one by one")
    return f"all {row.get('waiting')} waiting lines are set aside ({', '.join(parts)})"


def direct_nothing_text(row: dict) -> str:
    """WO-2046: the direct drip has no line it can take in its own copy of
    the queue (the snapshot's workable_now, from youtube_drip's own
    direct_queue_summary()), and no host or line is set aside: every
    waiting line is parked, already fed, or not in its copy yet. "" when
    the row says otherwise."""
    if row.get("workable_now") != 0 or not row.get("waiting"):
        return ""
    if row.get("deferred_hosts_now") or row.get("lines_set_aside_now"):
        return ""
    text = "its own copy of the queue has no line it can take"
    n = row.get("not_in_drip_copy") or 0
    if n:
        text += (
            f"; {n} line{'' if n == 1 else 's'} it could take"
            f" {'is' if n == 1 else 'are'} on origin/main but not in the drip"
            " worktree's copy yet"
        )
    return text


def direct_nothing_action(row: dict, held: str) -> str:
    """WO-2046: the action for direct_nothing_text()."""
    action = (
        f"The direct drip is waiting on purpose: {held}. It logs one"
        " line when it starts waiting and nothing more until then."
    )
    if row.get("not_in_drip_copy"):
        return action + (
            " Bring the drip worktree up to main (docs/YOUTUBE_DRIP_RUNBOOK.md,"
            " rule 3 and the drip-worktree note) so it sees the new lines."
        )
    return action + " Nothing to fix."


def last_wait_line(lines: list[str]) -> str:
    """WO-2021/WO-2023: the drip's last "waiting  no lane has work" line,
    scrubbed, or ""."""
    for line in reversed(lines):
        if "waiting  no lane has work" in line:
            return scrub(line)
        if "drip start: " in line:
            return ""  # a restart since: that line is from the old process
    return ""


WAIT_WHY = {
    "set aside": "every item left was set aside after a try",
    "all done": "every wanted page is done",
    "empty": "its queue is empty or all set aside",
    "cap": "the daily download cap is used (resets at midnight)",
    # WO-2035: the Vimeo lanes waiting out the gap between Vimeo turns
    "gap": "it is waiting out the gap between Vimeo turns",
}


def waiting_on_purpose(
    lines: list[str], last: str | None, now: datetime, gap_limit: float
) -> str:
    """WO-2025: when the drip's newest log line is a "waiting" line (WO-2021)
    whose every lane note says that lane has nothing it can do, the quiet
    since is the drip waiting on purpose: "vimeo: every item left was set
    aside after a try, back by 10:31; vimeo-audio: ...". "" when the newest
    line is something else, a note says a lane still has work, or the
    first lane should already have woken up (its time plus `gap_limit`
    seconds is past)."""
    raw = next((ln for ln in reversed(lines) if snap.LINE_RE.match(ln)), "")
    wait = snap.parse_wait_line(raw)
    if wait is None or not last or wait["at"].strftime(snap.TS_FMT) != last:
        return ""
    parts, ends = [], []
    for word, note in sorted(wait["notes"].items()):
        why, until = snap.wait_note_idle(word, note, wait)
        if not why:
            return ""
        if until is not None:
            ends.append(until)
        parts.append(
            f"{word}: {WAIT_WHY[why]}"
            + (f", back by {hhmm(until)}" if until is not None else "")
        )
    if not parts or (ends and (now - min(ends)).total_seconds() > gap_limit):
        return ""
    return "; ".join(parts)


def lane_severity(row: dict) -> str:
    return "red" if row.get("light") == "red" else "yellow"


def check_running(row, drip, now, findings):
    lane = row["lane"]
    status = row.get("status") or ""
    last = row.get("last_log_line")
    if status == "not running":
        findings.append(
            finding(
                lane,
                "not running",
                "",
                severity="red",
                kind="one-off",
                numbers={"waiting": row.get("waiting"), "last_log_line": last},
                action="Start this lane's drip again (docs/YOUTUBE_DRIP_RUNBOOK.md,"
                " 'Start it'). Read the end of its stdout log first for why it"
                " stopped.",
            )
        )
        return
    if not last or status.startswith("blocked"):
        return  # a blocked drip sleeps without writing; that is the block check
    spacing = spacing_seconds(drip["lines"])
    gap_limit = 2 * (spacing + snap.DEFAULT_JITTER)
    quiet = (now - datetime.strptime(last, snap.TS_FMT)).total_seconds()
    if quiet <= gap_limit:
        return
    numbers = {
        "minutes_since_last_line": round(quiet / 60, 1),
        "limit_minutes": round(gap_limit / 60, 1),
        "spacing_seconds": spacing,
    }
    action = (
        "Check the process is alive and not stuck: read the end of its"
        " stdout log. Restart it only if it is stuck."
    )
    if lane == snap.LANE_DIRECT:
        st = drip["state"]
        render = st.get("direct_backlog_count")
        numbers["render_pages_last_read"] = render
        checked = st.get("direct_backlog_checked_at")
        numbers["render_count_read_at"] = (
            hhmm(datetime.fromtimestamp(checked)) if checked else None
        )
        numbers["waiting_now"] = row.get("waiting")
        numbers["workable_now"] = row.get("workable_now")
        if "not_in_drip_copy" in row:
            numbers["not_in_drip_copy"] = row["not_in_drip_copy"]
        wait_line = last_wait_line(drip["lines"])
        held = direct_held_text(row)
        nothing = direct_nothing_text(row)
        # WO-2023: the drip writes one "waiting" line (WO-2021) and then
        # nothing while the reason holds, so the quiet is read from that
        # line and the snapshot's numbers, not assumed to be the Render gate
        if (render or 0) >= DIRECT_LOW_WATER:
            action = (
                f"Render had {render} pages (the gate waits at"
                f" {DIRECT_LOW_WATER} or more), so this quiet is the gate"
                " working. Nothing to fix."
            )
        elif held:
            action = (
                f"The direct drip is waiting on purpose: {held}. It logs one"
                " line when it starts waiting and nothing more until then."
                " Nothing to fix."
            )
        elif nothing:
            action = direct_nothing_action(row, nothing)
        else:
            action = (
                "Nothing in state.json explains this quiet: Render had"
                f" {render} pages (under {DIRECT_LOW_WATER}) and no host is set"
                " aside. Check the process is alive: read the end of its"
                " stdout log."
            )
        if wait_line:
            action += f' Its last "waiting" line: {wait_line}'
    elif lane in snap.WAIT_LANES.values():
        held = waiting_on_purpose(drip["lines"], last, now, gap_limit)
        if held:
            action = (
                f"The drip is waiting on purpose: {held}. It logs one"
                ' "waiting" line when it starts waiting and nothing more'
                " while the reasons hold. Nothing to fix."
            )
    findings.append(
        finding(
            lane,
            "stale log",
            "",
            severity=lane_severity(row),
            kind="one-off",
            numbers=numbers,
            action=action,
        )
    )


def _clears_at(times: list[datetime], latest: datetime) -> str:
    """When the last of these leaves the 24-hour window. WO-2020: never
    blank. Everything counted happened before the restart, so `latest`
    (the restart) is the fallback: it is gone from the window 24 hours
    after that at the latest."""
    return hhmm(max(times or [latest]) + timedelta(hours=24))


def _blocks_qualify(events, start: datetime, now: datetime) -> tuple[bool, float]:
    hours = snap._overlap_seconds([(a, b) for a, b, *_ in events], start, now) / 3600
    started = [e for e in events if e[0] >= start]
    return (hours >= 1 or len(started) >= 3), hours


def check_blocks(row, drip, since, now, findings, restart: datetime | None = None):
    """WO-2004: when the drip restarted inside the window, only blocks that
    began after the restart are evidence about the code running now. If
    every block came before it, the finding says so and that it clears
    itself, rather than asking for a fix."""
    lane = row["lane"]
    folder = LANE_FOLDER[lane]
    events = [
        e
        for e in block_events(drip["lines"], folder, since, now)
        if e[2] in BLOCK_LANES[lane]
    ]
    full_ok, full_h = _blocks_qualify(events, since, now)
    start, window_h = since, 24.0
    if restart is not None:
        post = [e for e in events if e[0] >= restart]
        post_ok, post_h = _blocks_qualify(post, restart, now)
        if not post_ok:
            if full_ok:
                # WO-2020: a block that began before the window but ran
                # into it still counts in the 24-hour hours; keep it.
                pre = [e for e in events if e[0] < restart]
                findings.append(
                    finding(
                        lane,
                        "blocked before restart",
                        "",
                        severity="yellow",
                        kind="reporting",
                        numbers={
                            "blocks_24h": len(pre),
                            "hours_blocked_of_24": round(full_h, 1),
                            "drip_restarted_at": hhmm(restart),
                            "blocks_since_restart": len(post),
                            "hours_blocked_since_restart": round(post_h, 1),
                        },
                        examples=[scrub(e[5]) for e in pre[-3:]],
                        action=f"Every block came before the drip restarted at"
                        f" {hhmm(restart)}; it has not been blocked since. The"
                        " 24-hour figures count them until they leave the"
                        f" window (about {_clears_at([e[1] for e in pre], restart)}),"
                        " so this clears itself. Nothing to fix.",
                    )
                )
            return
        events, start, full_h = post, restart, post_h
        window_h = (now - restart).total_seconds() / 3600
    elif not full_ok:
        return
    in_window = [e for e in events if e[0] >= start]
    blocked_h = full_h
    by_item = Counter(e[3] for e in in_window)
    by_reason = Counter(e[4] for e in in_window)
    n = len(in_window)
    numbers = {
        "evidence_window": "since restart " + hhmm(start)
        if restart is not None
        else "24 hours",
        "blocks": n,
        "hours_blocked": round(blocked_h, 1),
        "window_hours": round(window_h, 1),
        "share_of_window_blocked": round(blocked_h / window_h, 2) if window_h else None,
        "items_that_hit_a_block": len(by_item),
        "blocks_per_item": dict(by_item.most_common(5)),
    }
    examples = [scrub(e[5]) for e in in_window[-5:]]
    sev = "red" if blocked_h > window_h / 2 else lane_severity(row)
    top_item, top_n = by_item.most_common(1)[0] if by_item else ("", 0)
    if n and top_n >= 2 and top_n / n >= 0.5:
        numbers["top_item_share"] = round(top_n / n, 2)
        findings.append(
            finding(
                lane,
                "single item blocking a lane",
                top_item,
                severity=sev,
                kind="one-off",
                numbers=numbers,
                examples=examples,
                auto_fixable=True,
                action=f"{top_item} triggered {top_n} of {n} blocks. Back up"
                " state.json, then defer or park that one item so the lane"
                " stops walking into a block on it.",
            )
        )
        return
    reason, reason_n = by_reason.most_common(1)[0] if by_reason else ("", 0)
    numbers["most_common_block_reason"] = reason
    numbers["blocks_with_that_reason"] = reason_n
    st = drip["state"]
    numbers["items_with_strikes"] = len(st.get("strikes") or {})
    if n and reason_n / n >= 0.8 and len(by_item) >= 3:
        action = (
            f"{len(by_item)} different items hit the same refusal, so this is"
            " the host refusing this Mac, not one bad item. Moving items will"
            " not help. Decide whether to pause this lane until the host lets"
            " this Mac through, or to route these meetings another way."
        )
        kind = "decision"
    else:
        action = (
            "Blocks are spread over several items and reasons. Read the"
            " example lines; no single item explains them."
        )
        kind = "long-term"
    findings.append(
        finding(
            lane,
            "blocked",
            "",
            severity=sev,
            kind=kind,
            numbers=numbers,
            examples=examples,
            action=action,
        )
    )


def _churn_qualifies(total: int, repeats: int) -> bool:
    return total >= 10 and repeats >= 10 and repeats / total >= 0.15


def check_churn(row, turns, findings, restart: datetime | None = None):
    """Repeat tries on items already tried. WO-2004: when the drip
    restarted inside the window, only turns after the restart are judged
    (a repeat is an item tried twice since the restart); repeats made only
    before it get a reporting finding that says they clear themselves."""
    lane = row["lane"]
    total, useful = row.get("turns_24h"), row.get("work_done_24h")
    if total is None or useful is None:
        return
    mine = [t for t in turns if t[1] == lane]
    window = "24 hours"
    if restart is not None:
        post = [t for t in mine if t[0] >= restart]
        seen: set = set()
        post_repeats = 0
        for t in post:
            if t[4] in seen:
                post_repeats += 1
            seen.add(t[4])
        if not _churn_qualifies(len(post), post_repeats):
            pre = [t for t in mine if t[0] < restart]
            if _churn_qualifies(total, total - useful):
                findings.append(
                    finding(
                        lane,
                        "repeat churn before restart",
                        "",
                        severity="yellow",
                        kind="reporting",
                        numbers={
                            "turns_24h": total,
                            "repeat_turns_24h": total - useful,
                            "drip_restarted_at": hhmm(restart),
                            "turns_since_drip_started": len(post),
                            "repeat_turns_since_drip_started": post_repeats,
                        },
                        examples=[scrub(t[5]) for t in pre[-2:]],
                        action=f"The repeats were made before the drip restarted"
                        f" at {hhmm(restart)}; since then it has made {len(post)}"
                        f" turns and {post_repeats} repeats. The 24-hour light"
                        " counts the old repeats until they leave the window"
                        f" (about {_clears_at([t[0] for t in pre], restart)}), so this"
                        " clears itself.",
                    )
                )
            return
        mine, total, repeats = post, len(post), post_repeats
        window = "since restart " + hhmm(restart)
    else:
        repeats = total - useful
        if not _churn_qualifies(total, repeats):
            return
    counts = Counter(t[4] for t in mine)
    top = [(item, c) for item, c in counts.most_common(5) if c > 1]
    numbers = {
        "evidence_window": window,
        "turns": total,
        "repeat_turns": repeats,
        "repeat_share": round(repeats / total, 2),
        "most_repeated_items": dict(top),
    }
    examples = []
    for item, _c in top[:3]:
        lines = [t[5] for t in mine if t[4] == item]
        examples.append(scrub(lines[-1]))
    top_item, top_n = top[0] if top else ("", 0)
    if top and (top_n - 1) / repeats >= 0.5:
        findings.append(
            finding(
                lane,
                "repeat churn",
                top_item,
                severity=lane_severity(row),
                kind="one-off",
                numbers=numbers,
                examples=examples,
                auto_fixable=True,
                action=f"{top_item} took {top_n} turns. Back up state.json, then"
                " defer or park it so its turns go to new items.",
            )
        )
        return
    findings.append(
        finding(
            lane,
            "repeat churn",
            "",
            severity=lane_severity(row),
            kind="long-term",
            numbers=numbers,
            examples=examples,
            action="Repeats are spread over many items, so no single item"
            " explains them. The retry rule for this lane needs a code"
            " change to stop re-trying items it already tried today.",
        )
    )


def check_idle(row, hourly, blocks, drip, queue_lines, since, now, findings):
    lane = row["lane"]
    if not row.get("waiting"):
        return
    worked = {r["hour"] for r in hourly if r["lane"] == lane and r["count"]}
    lane_blocks = [(a, b) for a, b, ln, *_ in blocks if ln in BLOCK_LANES[lane]]
    # WO-2004: an hour before the lane's work arrived is not idle
    start = since
    if row.get("work_waiting_since"):
        start = max(since, datetime.strptime(row["work_waiting_since"], snap.TS_FMT))
    # WO-2025: the stretches the snapshot took out of the lane's hours
    # because its drip said it had nothing it could do (its "waiting"
    # lines, WO-2021) or its daily download cap was used
    spans = [
        (
            datetime.strptime(s["from"], snap.TS_FMT),
            datetime.strptime(s["to"], snap.TS_FMT),
            s["why"],
        )
        for s in row.get("not_workable") or []
    ]
    idle, explained = [], Counter()
    h = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while h + timedelta(hours=1) <= now:
        end = h + timedelta(hours=1)
        if (
            h.strftime("%Y-%m-%d %H:00") not in worked
            and snap._overlap_seconds(lane_blocks, h, end) < 1800
        ):
            why = max(
                ((snap._overlap_seconds([(a, b)], h, end), w) for a, b, w in spans),
                default=(0.0, ""),
            )
            covered = snap._overlap_seconds([(a, b) for a, b, _w in spans], h, end)
            if covered >= 1800:
                explained[why[1]] += 1
            else:
                idle.append(h)
        h = end
    st = drip["state"]
    epoch = now.timestamp()
    prefixes = DEFER_PREFIXES.get(lane)
    until = {
        k: float(v)
        for k, v in (st.get("deferred_until") or {}).items()
        if float(v or 0) > epoch
        and (prefixes is None or k.split("|", 1)[0] in prefixes)
    }
    host_defers = {k.split("|", 1)[1]: v for k, v in until.items() if "-host|" in k}
    item_defers = [k for k in until if "-host|" not in k]
    numbers: dict = {
        "idle_hours_with_work_waiting": len(idle),
        # WO-2025: idle hours the drip's own lines or its daily cap explain
        "idle_hours_explained": {WAIT_WHY.get(k, k): n for k, n in explained.items()},
        "waiting_now": row.get("waiting"),
        "items_deferred_now": len(item_defers),
        "hosts_deferred_now": {
            k: hhmm(datetime.fromtimestamp(v)) for k, v in host_defers.items()
        },
        "items_with_strikes": len(st.get("strikes") or {}),
        "lines_parked": len(st.get("direct_parked") or []),
    }
    if lane == snap.LANE_DIRECT:
        numbers["workable_now"] = row.get("workable_now")
        if "not_in_drip_copy" in row:
            numbers["not_in_drip_copy"] = row["not_in_drip_copy"]
        numbers["render_pages_last_read"] = st.get("direct_backlog_count")
        if "parked_in_queue" in row:
            # WO-2023: lines still in the queue that this drip parked (the
            # snapshot's parked row), not every URL it ever parked (118 on
            # 2026-12-15, most long gone from the queue)
            numbers["lines_parked"] = row["parked_in_queue"]
    # how many waiting queue lines sit on each deferred host
    if lane == snap.LANE_DIRECT and "deferred_hosts_now" in row:
        # WO-2023: the snapshot's counts, each meeting once, so this
        # finding and the dashboard rows say the same number
        numbers["queue_lines_on_deferred_hosts"] = {
            h: v["lines"] for h, v in row["deferred_hosts_now"].items()
        }
    elif host_defers and queue_lines is not None:
        fed = set(st.get("fed") or [])
        on_host: Counter = Counter()
        for ln in queue_lines:
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            url = ln.strip().split("\t", 1)[0]
            if url not in fed and host_key(url) in host_defers:
                on_host[host_key(url)] += 1
        numbers["queue_lines_on_deferred_hosts"] = dict(on_host)
    examples = [f"idle hour {hhmm(x)}" for x in idle[:3]]
    examples += [f"deferred: {k}" for k in sorted(until)[:2]]
    all_deferred = lane == snap.LANE_DIRECT and row.get("workable_now") == 0
    if not idle and not all_deferred:
        return
    if host_defers:
        hosts = ", ".join(numbers["hosts_deferred_now"])
        latest = max(host_defers.values())
        findings.append(
            finding(
                lane,
                "idle with work: host deferral",
                hosts,
                severity=lane_severity(row),
                kind="decision" if all_deferred else "one-off",
                numbers=numbers,
                examples=examples,
                action=f"The drip is backing off {hosts} until"
                f" {hhmm(datetime.fromtimestamp(latest))}, on purpose, after the"
                " host refused it. Nothing to clean up: clearing the deferral"
                " only sends it back to a host that refused."
                + (
                    # WO-2023: say how many, with the dashboard's numbers
                    f" Now {direct_held_text(row)}, so decide whether these"
                    " lines need another route."
                    if all_deferred and direct_held_text(row)
                    else " Every waiting line is on a deferred host, so decide"
                    " whether these lines need another route."
                    if all_deferred
                    else ""
                ),
            )
        )
        return
    gate = (
        lane == snap.LANE_DIRECT
        and (st.get("direct_backlog_count") or 0) >= DIRECT_LOW_WATER
    )
    if gate:
        findings.append(
            finding(
                lane,
                "idle with work: Render gate",
                "",
                severity="yellow",
                kind="decision",
                numbers=numbers,
                examples=examples,
                action=f"Render had {st.get('direct_backlog_count')} pages"
                f" (the gate waits at {DIRECT_LOW_WATER} or more), so the"
                " direct drip held back on purpose. Keep the gate, or raise"
                " it if Render keeps up.",
            )
        )
        return
    nothing = direct_nothing_text(row) if lane == snap.LANE_DIRECT else ""
    if nothing:
        # WO-2046: every waiting line is parked, already fed, or not in the
        # drip's copy of the queue yet; before this it read as "no
        # deferral, block or gate explains these hours"
        findings.append(
            finding(
                lane,
                "idle with work: waiting on purpose",
                "",
                severity=lane_severity(row),
                kind="one-off",
                numbers=numbers,
                examples=examples,
                action=direct_nothing_action(row, nothing),
            )
        )
        return
    if item_defers and row.get("waiting") and len(item_defers) >= row["waiting"]:
        kind, action = (
            "one-off",
            "Every waiting item is deferred. Wait for the deferrals to end, or"
            " park the items that keep failing (back up state.json first).",
        )
    else:
        kind, action = (
            "long-term",
            "No deferral, block or gate in state.json explains these hours, and"
            " the log has no line for them. Add a log line when the drip"
            " waits, so the next idle hour can be explained.",
        )
    findings.append(
        finding(
            lane,
            "idle with work",
            "",
            severity=lane_severity(row),
            kind=kind,
            numbers=numbers,
            examples=examples,
            action=action,
        )
    )


def check_lane_reporting(row, findings):
    lane = row["lane"]
    if lane == snap.LANE_NONE or not row.get("waiting"):
        return
    if row.get("capacity_per_day") is None:
        findings.append(
            finding(
                lane,
                "capacity unknown",
                "",
                severity="yellow",
                kind="reporting",
                numbers={
                    "waiting": row.get("waiting"),
                    "work_done_24h": row.get("work_done_24h"),
                },
                examples=[row.get("light_reason", "")],
                action="The dashboard cannot grade this lane: it has no"
                " capacity figure"
                + (
                    " and no work count yet."
                    if row.get("work_done_24h") is None
                    else "."
                )
                + " The gray light means 'not measured', not 'fine'.",
            )
        )
    elif row.get("efficiency") is None and (row.get("hours_with_work_24h") or 0) >= 1:
        findings.append(
            finding(
                lane,
                "efficiency missing",
                "",
                severity="yellow",
                kind="reporting",
                numbers={"hours_with_work_24h": row.get("hours_with_work_24h")},
                action=(
                    "No work count yet: it needs a snapshot from 24 hours ago"
                    " that carries this lane's counter. It fills in by itself;"
                    " keep the snapshot running."
                    if row.get("work_done_24h") is None
                    else "The lane had working hours but no efficiency: check"
                    " the snapshot's work count for this lane."
                ),
            )
        )


# WO-2020: lines that go to a drip-Mac lane, not to the Render workers
# (WO-2006's rule leaves them parked).
DRIP_MAC_HOSTS = ("youtu", "vimeo", "civicweb")


def split_deferred(deferred_lines: list[str]) -> dict:
    """WO-2020: the long meetings file split by Ryan's WO-2006 rule
    (2026-12-14, BACKLOG.md Standing decisions): a parked line may go back
    to the tier-3 queue while the Render workers are idle when it carries a
    gov_id and reaches Render. Lines with no gov_id stay parked, and so do
    YouTube, Vimeo and CivicWeb lines (drip-Mac lanes)."""
    from app.platforms.queue_probe import parse_queue_entry

    out = {"requeue_now": 0, "no_gov_id": 0, "drip_mac_lane": 0}
    for ln in deferred_lines:
        if not ln.strip() or ln.startswith("#"):
            continue
        e = parse_queue_entry(ln.strip())
        if any(h in e.url.lower() for h in DRIP_MAC_HOSTS):
            out["drip_mac_lane"] += 1
        elif not e.gov_id:
            out["no_gov_id"] += 1
        else:
            out["requeue_now"] += 1
    return out


def check_render_starved(row, queues, deferred_lines, findings):
    """The Render workers had less than a day of work while meetings sit
    in no lane. For the long meetings file, only lines WO-2006 lets back
    count as work it could take: a gov_id and a host Render reaches (the
    Render workers never take a YouTube page:
    maybe_generate_batch_auto_jobs() skips video_format == "youtube")."""
    if not row.get("starved"):
        return
    by_name = {q["queue"]: q.get("waiting_now") or 0 for q in queues}
    numbers = {
        "render_pages_waiting": row.get("waiting"),
        "chunks_finished_24h": row.get("work_done_24h"),
        "capacity_chunks_per_day": row.get("capacity_per_day"),
        "chunks_waiting_estimate": row.get("chunks_waiting_estimate"),
    }
    other = {}
    parts = None
    if deferred_lines is not None:
        parts = split_deferred(deferred_lines)
        other[snap.Q_DEFERRED] = parts["requeue_now"]
        numbers["long_meetings_requeue_now"] = parts["requeue_now"]
        numbers["long_meetings_no_gov_id"] = parts["no_gov_id"]
        numbers["long_meetings_drip_mac_lane"] = parts["drip_mac_lane"]
    for q in (snap.Q_RESTING, snap.Q_UNLISTED):
        if by_name.get(q):
            other[q] = by_name[q]
    other = {k: v for k, v in other.items() if v}
    no_gov = parts["no_gov_id"] if parts else 0
    if not other and not no_gov:
        return
    numbers["meetings_in_no_lane_it_could_take"] = other
    said = ["The Render workers sat mostly idle while meetings wait in no lane."]
    if other.get(snap.Q_DEFERRED):
        said.append(
            f"{other[snap.Q_DEFERRED]} long meetings carry a gov_id and reach"
            " Render: Ryan's WO-2006 rule lets them go back to the tier-3"
            " queue now, with append_queue_line(), while Render is idle."
        )
    if no_gov:
        said.append(
            f"{no_gov} long meetings stay parked because they have no gov_id."
            " WO-2006 re-queues only lines that carry one, so each needs its"
            " government found first."
        )
    if other.get(snap.Q_RESTING):
        said.append(
            f"{other[snap.Q_RESTING]} resting pages wait out the Archive's"
            " cooldown after failed tries."
        )
    if other.get(snap.Q_UNLISTED):
        said.append(
            f"{other[snap.Q_UNLISTED]} pages are in no list the snapshot reads."
        )
    said.append("Decide which of these to route to Render.")
    findings.append(
        finding(
            row["lane"],
            "needs work routed to it",
            "",
            severity="yellow",
            kind="decision",
            numbers=numbers,
            examples=[row.get("light_reason", "")],
            action=" ".join(said),
        )
    )


# WO-2020: why a YouTube page is still stuck after WO-2005 widened the
# audio lane's intake. Keys are the snapshot's (snap.stuck_reasons()).
STUCK_WHY = {
    "whisper_fixable_not_queued": "have a reason Whisper can fix but are not"
    " in the audio queue yet",
    "whisper_already_tried": "were already tried by Whisper (audio_done; a"
    " page is never queued twice)",
    "dropped_covered": "dropped because the government is already covered",
    "video_gone": "are gone videos",
    "video_unplayable": "are live events not started yet",
    "other_language_captions": "have captions only in another language"
    " (sent back to the captions lane once)",
    "other": "failed for a reason not about the video (a timeout or an Archive error)",
    "no_reason_recorded": "have no reason recorded in state.json or drip.log",
}


def check_youtube_dropped_covered(row, findings):
    """WO-2037: YouTube pages the audio lane dropped on purpose because
    their government already has a page with a good transcript (Ryan's
    coverage rule; audio_done "dropped-covered"). The snapshot leaves them
    out of the stuck row and counts them in its "dropped_covered" field, so
    they are reported here, apart from the stuck pages and from the pages
    Whisper tried."""
    n = row.get("dropped_covered") or 0
    if not n:
        return
    findings.append(
        finding(
            snap.LANE_NONE,
            "YouTube pages dropped as covered",
            snap.Q_YT_STUCK,
            queue=snap.Q_YT_STUCK,
            severity="yellow",
            kind="reporting",
            numbers={"dropped_covered": n},
            action=(
                f"{n} dropped because the government is already covered."
                " Ryan's rule: one meeting per government, and none for a"
                " government the Archive already has a good transcript for."
                " They are not stuck and Whisper never tried them. Nothing"
                " to do."
            ),
        )
    )


def check_vimeo_set_aside_challenged(queues, findings):
    """WO-2045: Vimeo pages set aside for good because the headless browser
    was challenged on them on 3 different days (vimeo_audio_done
    "challenged"). Vimeo gates these videos one by one; it is not a lane
    block. The snapshot counts them in the Vimeo audio queue row's
    "set_aside_challenged" field."""
    row = next((q for q in queues if q["queue"] == snap.Q_VIMEO_AUDIO), None) or {}
    n = row.get("set_aside_challenged") or 0
    if not n:
        return
    findings.append(
        finding(
            snap.LANE_VIMEO_AUDIO,
            "Vimeo pages set aside after challenges",
            snap.Q_VIMEO_AUDIO,
            queue=snap.Q_VIMEO_AUDIO,
            severity="yellow",
            kind="reporting",
            numbers={"set_aside_challenged": n},
            action=(
                f"{n} set aside for good: Vimeo challenged the headless"
                " browser on each of them on 3 different days. Vimeo gates"
                " these videos one by one; the lane is not blocked. Nothing"
                " to do."
            ),
        )
    )


def check_youtube_stuck(queues, findings):
    """YouTube pages whose captions were tried, did not ingest, and are in
    no queue. WO-2005 (PR #2261) sends every reason Whisper can fix to the
    audio lane, so what is left is mostly not Whisper's. WO-2020: the
    snapshot counts the reasons (the queue row's "reasons"); this finding
    reports them and asks for work only where there is some."""
    row = next((q for q in queues if q["queue"] == snap.Q_YT_STUCK), None) or {}
    check_youtube_dropped_covered(row, findings)
    n = row.get("waiting_now") or 0
    if not n:
        return
    reasons = {k: v for k, v in (row.get("reasons") or {}).items() if v}
    numbers = {"waiting_now": n, **{f"reason_{k}": v for k, v in reasons.items()}}
    if not reasons:
        kind = "reporting"
        action = (
            "The snapshot did not count why these pages are stuck. Rerun it"
            " on code with WO-2020 to see the reasons."
        )
    else:
        listed = "; ".join(
            f"{v} {STUCK_WHY.get(k, k)}"
            for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])
        )
        fixable = reasons.get("whisper_fixable_not_queued", 0)
        tried = reasons.get("whisper_already_tried", 0)
        if fixable:
            kind = "one-off"
            action = (
                f"Why they are stuck: {listed}. The {fixable} Whisper can fix"
                " should already be in the audio queue: the drip queues them"
                " on each captions result and on start"
                " (requeue_stuck_for_audio). Restart the YouTube drip once;"
                " if they are still here, that code has a gap."
            )
        elif tried:
            kind = "decision"
            action = (
                f"Why they are stuck: {listed}. The audio lane already takes"
                " every reason Whisper can fix (WO-2005), so no code change is"
                f" due. Decide whether the {tried} pages Whisper already tried"
                " need a person."
            )
        else:
            kind = "reporting"
            action = (
                f"Why they are stuck: {listed}. None of these is Whisper's to"
                " fix, and the audio lane already takes every reason that is"
                " (WO-2005). Nothing to fix."
            )
    findings.append(
        finding(
            snap.LANE_NONE,
            "YouTube pages no lane takes",
            snap.Q_YT_STUCK,
            queue=snap.Q_YT_STUCK,
            severity="yellow",
            kind=kind,
            numbers=numbers,
            action=action,
        )
    )


def check_queues(queues, lanes_by_name, history, big, findings):
    no_history = []
    for q in queues:
        name, lane, n = q["queue"], q["lane"], q["waiting_now"]
        if n is None:
            findings.append(
                finding(
                    lane,
                    "queue not read",
                    name,
                    queue=name,
                    severity="yellow",
                    kind="reporting",
                    numbers={"waiting_now": None},
                    action="The snapshot could not read this queue's source;"
                    " see meta.json problems.",
                )
            )
            continue
        if q["waiting_24h_ago"] is None and n:
            no_history.append(name)
        if n <= big:
            continue
        unit = q.get("unit", "meetings")
        if lane == snap.LANE_NONE:
            findings.append(
                finding(
                    lane,
                    "needs a lane",
                    name,
                    queue=name,
                    severity="yellow",
                    kind="decision",
                    numbers={"waiting_now": n, "change_24h": q["change"]},
                    action=f"{n} {unit} wait here and no drip or worker takes"
                    " them. Decide whether they need a lane, a person, or to be"
                    " dropped.",
                )
            )
            continue
        light = (lanes_by_name.get(lane) or {}).get("light")
        if light == "green":
            continue
        change = q["change"]
        numbers = {"waiting_now": n, "change_24h": change, "lane_light": light}
        if change is not None and change < 0:
            numbers["days_to_clear_at_this_rate"] = round(n / -change, 1)
            action = (
                f"It is shrinking by {-change} a day, so about"
                f" {numbers['days_to_clear_at_this_rate']} days to clear at the"
                " last 24 hours' rate. Nothing to do unless that is too slow."
            )
        elif change is None:
            action = "Its change over 24 hours is not known yet; check again tomorrow."
        else:
            action = (
                "It is not shrinking while its lane is not green. Decide"
                " whether this queue needs more of the lane's turns."
            )
        findings.append(
            finding(
                lane,
                "large queue",
                name,
                queue=name,
                severity="red" if light == "red" else "yellow",
                kind="decision",
                numbers=numbers,
                action=action,
            )
        )
    if no_history:
        first_seen = {}
        for name in no_history:
            for h in history:
                if name in (h.get("queues") or {}):
                    first_seen[name] = h["at"]
                    break
        numbers = {"queues_with_no_24h_ago_value": len(no_history)}
        if first_seen:
            numbers["first_snapshot_with_the_name"] = first_seen
        findings.append(
            finding(
                "All lanes",
                "no 24 h-ago value",
                "",
                severity="yellow",
                kind="reporting",
                numbers=numbers,
                examples=no_history,
                action="These queues show no change because no snapshot from 24"
                " hours ago carries their name yet. It fills in by itself 24"
                " hours after the first snapshot that has the name; keep the"
                " snapshot running.",
            )
        )


def check_code(row, findings):
    """WO-2047: the snapshot's code checks for a drip lane (the worktree
    behind origin/main, or a drip still on old code), with how to fix it."""
    for c in row.get("code_checks") or []:
        numbers = {k: v for k, v in c.items() if k not in ("check", "reason")}
        if c["check"] == "worktree behind main":
            action = (
                "The drip's self-update has not brought its worktree up to"
                " main. Read the drips' alerts.log for the self-update ALERT:"
                " it names what stopped it (a local edit, or a drip-local"
                " branch with its own commits). Fix that, or pull main into"
                " ~/rtr-deeplink-drip-worktree by hand (runbook rule 3, the"
                " manual fallback), then restart the drips between jobs."
            )
        else:
            action = (
                "This drip runs older code than its worktree. A self-updating"
                " drip restarts after its running Whisper job; if it has not,"
                " restart it by hand between jobs (SIGTERM, then the same"
                " command; runbook 'Start it'). A drip started before WO-2047"
                " has no self-update: restart it once with the new code."
            )
        findings.append(
            finding(
                row["lane"],
                c["check"],
                "",
                severity="yellow",
                kind="one-off",
                numbers=numbers,
                examples=[c["reason"]],
                action=action,
            )
        )


def check_meta(meta, real_now, findings):
    rec = meta.get("reconcile") or {}
    if rec and not rec.get("equal", True):
        findings.append(
            finding(
                "All lanes",
                "reconcile mismatch",
                "",
                severity="red",
                kind="reporting",
                numbers={
                    "meetings_in_queue_rows": rec.get("meetings_in_queue_rows"),
                    "distinct_meetings": rec.get("distinct_meetings"),
                    "difference": (rec.get("meetings_in_queue_rows") or 0)
                    - (rec.get("distinct_meetings") or 0),
                },
                examples=rec.get("duplicate_examples") or [],
                action="The queue rows do not add up to the distinct meetings,"
                " so the dashboard's total is wrong. Fix the snapshot's"
                " counting before reading the lanes.",
            )
        )
    if rec.get("not_attributed"):
        findings.append(
            finding(
                "All lanes",
                "unattributed meetings",
                "",
                severity="yellow",
                kind="reporting",
                numbers={"not_attributed": rec["not_attributed"]},
                action="Some items had no identity, so no queue counts them."
                " Find which source gives items with no slug or URL.",
            )
        )
    # a meeting repeated inside one queue is a repeated line in its file
    for ex in rec.get("duplicate_examples") or []:
        m = re.match(r"(.+?): kept in '(.+?)', also in '(.+)'$", ex)
        if m and m.group(2) in m.group(3).split("', '"):
            findings.append(
                finding(
                    snap.QUEUE_LANE.get(m.group(2), "All lanes"),
                    "repeated line in one queue",
                    m.group(1),
                    queue=m.group(2),
                    severity="yellow",
                    kind="one-off",
                    numbers={"duplicates_total": rec.get("duplicates")},
                    examples=[ex],
                    action=f"The file behind '{m.group(2)}' holds two lines for"
                    f" one meeting ({m.group(1)}). Remove one (a small PR).",
                )
            )
    for p in meta.get("problems") or []:
        key = re.sub(r"[^a-z0-9]+", "-", p.lower())[:40].strip("-")
        findings.append(
            finding(
                "All lanes",
                "snapshot problem",
                key,
                severity="yellow",
                kind="reporting",
                numbers={},
                examples=[p],
                action="The snapshot could not read one source, so a number on"
                " the page is incomplete. Read the problem text; it says which.",
            )
        )
    if meta.get("at"):
        age = (real_now - parse_at(meta["at"])).total_seconds() / 3600
        if age > STALE_SNAPSHOT_HOURS:
            findings.append(
                finding(
                    "All lanes",
                    "snapshot stale",
                    "",
                    severity="red",
                    kind="reporting",
                    numbers={"snapshot_age_hours": round(age, 1)},
                    action="Rerun scripts/drip_dashboard_snapshot.py; every"
                    " finding below is about an old snapshot.",
                )
            )


# ---- run ---------------------------------------------------------------------


def lane_triggered(row: dict) -> bool:
    if row["lane"] == snap.LANE_NONE:
        return False  # its queues are judged by "needs a lane"
    if row.get("status") == "off":
        return False  # WO-2048: a lane its drip was not started with
    light = row.get("light")
    return light in ("yellow", "red") or (light == "gray" and bool(row.get("waiting")))


def run_checks(
    dashboard: dict,
    drips: dict[str, dict],
    *,
    queue_lines: list[str] | None = None,
    deferred_lines: list[str] | None = None,
    real_now: datetime | None = None,
    big_queue: int = BIG_QUEUE,
) -> dict:
    """All findings for one snapshot. `dashboard` holds the parsed lanes,
    queues, hourly, meta and history; `drips` maps a drip folder name to
    load_drip()'s {"lines", "state", "alerts"}."""
    meta = dashboard.get("meta") or {}
    now = parse_at(meta["at"]) if meta.get("at") else datetime.now()
    since = parse_at(meta["window_start"]) if meta.get("window_start") else None
    since = since or now - timedelta(hours=24)
    empty = {"lines": [], "state": {}, "alerts": []}

    turns, blocks = [], []
    for folder in FOLDERS:
        d = drips.get(folder) or empty
        turns += window_turns(
            d["lines"], folder, since, now, d.get("lead_channels") or {}
        )
        blocks += block_events(d["lines"], folder, since, now)

    def restart_of(row: dict, drip: dict) -> datetime | None:
        """The last drip start in the window, from the log; else the
        snapshot's running_since when that falls inside the window."""
        r = last_restart(drip, since, now)
        if r is None and row.get("running_since"):
            try:
                rs = datetime.strptime(row["running_since"], "%Y-%m-%d %H:%M")
            except ValueError:
                rs = None
            r = rs if rs is not None and since < rs <= now else None
        return r

    findings: list[dict] = []
    lanes = dashboard.get("lanes") or []
    for row in lanes:
        if not lane_triggered(row):
            continue
        lane = row["lane"]
        if lane in LANE_FOLDER:
            drip = drips.get(LANE_FOLDER[lane]) or empty
            restart = restart_of(row, drip)
            check_running(row, drip, now, findings)
            check_blocks(row, drip, since, now, findings, restart)
            check_churn(row, turns, findings, restart)
            check_idle(
                row,
                dashboard.get("hourly") or [],
                blocks,
                drip,
                queue_lines,
                since,
                now,
                findings,
            )
            check_code(row, findings)
        check_lane_reporting(row, findings)
    for row in lanes:
        if row["lane"] == snap.LANE_RENDER:
            check_render_starved(
                row, dashboard.get("queues") or [], deferred_lines, findings
            )
    check_youtube_stuck(dashboard.get("queues") or [], findings)
    check_vimeo_set_aside_challenged(dashboard.get("queues") or [], findings)
    check_queues(
        dashboard.get("queues") or [],
        {r["lane"]: r for r in lanes},
        dashboard.get("history") or [],
        big_queue,
        findings,
    )
    check_meta(meta, real_now or now, findings)

    # one finding per id (the same queue can be reached by two routes)
    seen: set = set()
    unique = []
    for f in findings:
        if f["id"] not in seen:
            seen.add(f["id"])
            unique.append(f)

    summary = []
    for row in lanes:
        mine = [f for f in unique if f["lane"] == row["lane"]]
        summary.append(
            {
                "lane": row["lane"],
                "light": row.get("light"),
                "light_reason": row.get("light_reason"),
                "light_window": row.get("light_window"),
                "waiting": row.get("waiting"),
                "checked": lane_triggered(row) or row["lane"] == snap.LANE_NONE,
                "findings": len(mine),
                "checks": [f["check"] for f in mine],
                "kinds": dict(Counter(f["kind"] for f in mine)),
            }
        )
    return {
        "snapshot_at": meta.get("at"),
        "window_start": since.isoformat(timespec="minutes"),
        "diagnosed_at": (real_now or now).isoformat(timespec="minutes"),
        "findings": unique,
        "lanes": summary,
    }


def load_dashboard(folder: Path) -> dict:
    out: dict = {}
    for name in ("lanes", "queues", "hourly", "meta"):
        p = folder / f"{name}.json"
        out[name] = json.loads(p.read_text()) if p.exists() else None
    out["history"] = []
    hist = folder / "history.jsonl"
    if hist.exists():
        for ln in hist.read_text().splitlines():
            try:
                out["history"].append(json.loads(ln))
            except ValueError:
                pass
    return out


def markdown(result: dict) -> str:
    f = result["findings"]
    out = [
        f"# Drip lanes diagnosis, snapshot {result['snapshot_at']}",
        "",
        "What was checked: the dashboard snapshot, and each drip's log and"
        " state file for the same 24 hours. This tool only reads; it changed"
        " nothing.",
        "",
    ]
    if not f:
        out.append("Result: no findings. Every lane is green, or gray with no work.")
        return "\n".join(out) + "\n"
    out += [
        f"Result: {len(f)} findings.",
        "",
        "| Lane | Light | Findings |",
        "|---|---|---|",
    ]
    for s in result["lanes"]:
        if s["checked"]:
            out.append(f"| {s['lane']} | {s['light']} | {s['findings']} |")
    out += [
        "",
        "Findings, worst first. Kind: reporting = the dashboard is wrong;"
        " one-off = one cleanup; long-term = a code change; decision = needs"
        " Ryan.",
        "",
        "| Lane | Check | Kind | Suggested action |",
        "|---|---|---|---|",
    ]
    order = {"red": 0, "yellow": 1}
    for x in sorted(f, key=lambda x: order.get(x["severity"], 2)):
        what = x["check"] + (f" ({x['queue']})" if x["queue"] else "")
        act = x["suggested_action"].replace("|", "/")
        out.append(f"| {x['lane']} | {what} | {x['kind']} | {act} |")
    decisions = [x for x in f if x["kind"] == "decision"]
    if decisions:
        out += ["", f"Decisions for Ryan: {len(decisions)}."]
        for x in decisions:
            out.append(
                f"- {x['lane']}: {x['check']}"
                + (f", {x['queue']}" if x["queue"] else "")
            )
    fixable = [x for x in f if x["auto_fixable"]]
    if fixable:
        out += [
            "",
            f"Safe one-off fixes: {len(fixable)}. Not applied; each needs a"
            " state.json backup first.",
        ]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dashboard", type=Path, default=STATE_ROOT / "dashboard")
    ap.add_argument("--state-root", type=Path, default=STATE_ROOT)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--big-queue", type=int, default=BIG_QUEUE)
    ap.add_argument(
        "--json-only",
        action="store_true",
        help="write the JSON files and print only their paths (no markdown),"
        " for uploading diagnosis.json as a dashboard dataset",
    )
    args = ap.parse_args()

    dashboard = load_dashboard(args.dashboard)
    if not dashboard.get("lanes") or not dashboard.get("meta"):
        print(f"No snapshot in {args.dashboard}: run drip_dashboard_snapshot.py first.")
        return 1
    drips = {f: load_drip(f, args.state_root) for f in FOLDERS}
    result = run_checks(
        dashboard,
        drips,
        queue_lines=queue_lines_from_main(snap.MAIN_REPO),
        deferred_lines=queue_lines_from_main(snap.MAIN_REPO, snap.DEFERRED_REL),
        real_now=datetime.now(),
        big_queue=args.big_queue,
    )
    paths = write_outputs(result, args.out or args.dashboard)
    if args.json_only:
        print(json.dumps({k: str(v) for k, v in paths.items()}))
    else:
        sys.stdout.write(markdown(result))
    return 0


def write_outputs(result: dict, folder: Path) -> dict[str, Path]:
    """WO-2004: three files, so a dashboard can render the first as a table.
    diagnosis.json           a list of flat finding rows (finding_rows())
    diagnosis_evidence.json  {finding id: {"numbers", "examples"}}
    diagnosis_lanes.json     run times plus one summary row per lane"""
    folder.mkdir(parents=True, exist_ok=True)
    paths = {
        "rows": folder / "diagnosis.json",
        "evidence": folder / "diagnosis_evidence.json",
        "lanes": folder / "diagnosis_lanes.json",
    }
    paths["rows"].write_text(json.dumps(finding_rows(result["findings"]), indent=1))
    paths["evidence"].write_text(
        json.dumps({f["id"]: f["evidence"] for f in result["findings"]}, indent=1)
    )
    paths["lanes"].write_text(
        json.dumps({k: v for k, v in result.items() if k != "findings"}, indent=1)
    )
    return paths


if __name__ == "__main__":
    sys.exit(main())

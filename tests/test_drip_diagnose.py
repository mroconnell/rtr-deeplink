"""WO-2001: drip_diagnose explains a yellow or red lane from the drip's own
log and state.

Synthetic throughout: hand-built dashboard rows and log lines. The field
names are the ones drip_dashboard_snapshot.py writes (lanes.json, queues.json,
hourly.json, meta.json) and the ones ~/.rtr/*_drip/state.json carries
(deferred_until, strikes, direct_parked, direct_backlog_count). The log
lines copy the shapes seen in ~/.rtr/{youtube,vimeo,direct}_drip/drip.log on
2026-12-13/14 (a Vimeo BLOCK line, a WO-2000 direct RETRY LATER line, a
leads verdict line). The slugs, hosts and file ids are made up; no real
meeting is asserted to exist. The WO-2020 tests at the end are the
exception: their log and queue lines are copied verbatim from real files.
"""

import json
from datetime import datetime, timedelta

from scripts import drip_dashboard_snapshot as snap
from scripts import drip_diagnose as dx

NOW = datetime(2026, 12, 14, 10, 0, 0)
SINCE = NOW - timedelta(hours=24)


def _ts(dt):
    return dt.strftime("[%Y-%m-%d %H:%M:%S]")


def _lane(lane, **kw):
    row = {
        "lane": lane,
        "status": "running",
        "running_since": "2026-12-10 07:57",
        "waiting": 0,
        "turns_24h": 0,
        "work_done_24h": 0,
        "capacity_per_day": 411.4,
        "efficiency": 1.0,
        "hours_with_work_24h": 24.0,
        "last_log_line": (NOW - timedelta(minutes=2)).strftime(snap.TS_FMT),
        "light": "green",
        "light_reason": "",
    }
    row.update(kw)
    return row


def _dashboard(lanes, queues=None, meta=None, hourly=None):
    m = {
        "at": NOW.isoformat(timespec="seconds"),
        "window_start": SINCE.isoformat(timespec="minutes"),
        "reconcile": {
            "meetings_in_queue_rows": 10,
            "distinct_meetings": 10,
            "equal": True,
            "duplicates": 0,
            "duplicate_examples": [],
            "not_attributed": 0,
        },
        "problems": [],
    }
    m.update(meta or {})
    return {
        "lanes": lanes,
        "queues": queues or [],
        "hourly": hourly or [],
        "meta": m,
        "history": [],
    }


def _all_hours(lane):
    # one turn in every hour of the window, so no hour reads as idle
    return [
        {
            "hour": (SINCE + timedelta(hours=i)).strftime("%Y-%m-%d %H:00"),
            "lane": lane,
            "step": "x",
            "outcome": "done",
            "count": 1,
        }
        for i in range(25)
    ]


def _vimeo_block(dt, slug, minutes=240, video="1222112039"):
    return (
        f"{_ts(dt)} BLOCK (vimeo_blocked_until): sleeping {minutes} min -- {slug}:"
        " vimeo captions fallback: plain-fetch route: player page returned a"
        f" challenge (HTTP 401) (video {video})"
    )


def _direct_retry(dt, url):
    later = (dt + timedelta(hours=4)).strftime("%Y-%m-%d %H:%M")
    return (
        f"{_ts(dt)} direct   RETRY LATER ({later}; host google-drive until {later})"
        f"   {url}   [RETRY-LATER] drive-not-served: [SKIP] reject-dead: Google"
        " Drive did not serve the file: it served a page ('Google Drive - Virus"
        " scan warning') instead of the file"
    )


def _drip(lines=(), state=None):
    return {"lines": list(lines), "state": state or {}, "alerts": []}


def test_single_item_causing_most_blocks_is_a_one_off():
    lines = [
        _vimeo_block(SINCE + timedelta(hours=2), "town-a-2026-08-27-hdc"),
        _vimeo_block(SINCE + timedelta(hours=7), "town-a-2026-08-27-hdc"),
        _vimeo_block(SINCE + timedelta(hours=12), "town-a-2026-08-27-hdc"),
        _vimeo_block(SINCE + timedelta(hours=17), "city-b-2021-04-22-ccm", video="5"),
    ]
    row = _lane(snap.LANE_VIMEO, light="red", waiting=36)
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_VIMEO)),
        {"vimeo_drip": _drip(lines)},
    )
    f = [x for x in res["findings"] if x["check"] == "single item blocking a lane"]
    assert len(f) == 1
    assert f[0]["id"] == "Vimeo|single item blocking a lane|page:town-a-2026-08-27-hdc"
    assert f[0]["kind"] == "one-off" and f[0]["auto_fixable"] is True
    assert f[0]["evidence"]["numbers"]["blocks"] == 4
    assert f[0]["evidence"]["numbers"]["top_item_share"] == 0.75


def test_same_refusal_on_many_items_is_a_decision_not_one_item():
    slugs = ["a-1", "b-2", "c-3", "d-4"]
    lines = [
        _vimeo_block(SINCE + timedelta(hours=1 + 5 * i), s) for i, s in enumerate(slugs)
    ]
    row = _lane(snap.LANE_VIMEO, light="red", waiting=36)
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_VIMEO)),
        {"vimeo_drip": _drip(lines)},
    )
    f = [x for x in res["findings"] if x["check"] == "blocked"]
    assert len(f) == 1 and f[0]["kind"] == "decision"
    assert f[0]["evidence"]["numbers"]["items_that_hit_a_block"] == 4


def test_repeat_churn_on_one_item_is_a_one_off():
    url = "https://drive.google.com/file/d/1AAAAAAAAAAAAAAAAAAAAAAAAA/view?usp=sharing"
    other = "https://files.example.org/meeting.mp3"
    lines = [_direct_retry(SINCE + timedelta(minutes=30 * i), url) for i in range(30)]
    lines.append(f"{_ts(SINCE + timedelta(hours=20))} direct   [OK] {other} -> /m/x")
    row = _lane(
        snap.LANE_DIRECT,
        light="red",
        waiting=20,
        workable_now=20,
        turns_24h=31,
        work_done_24h=2,
        efficiency=0.05,
    )
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_DIRECT)),
        {"direct_drip": _drip(lines)},
    )
    f = [x for x in res["findings"] if x["check"] == "repeat churn"]
    assert len(f) == 1
    assert f[0]["kind"] == "one-off" and f[0]["auto_fixable"] is True
    assert f[0]["id"].endswith("gdrive:1AAAAAAAAAAAAAAAAAAAAAAAAA")
    assert f[0]["evidence"]["numbers"]["most_repeated_items"] == {
        "gdrive:1AAAAAAAAAAAAAAAAAAAAAAAAA": 30
    }


def test_repeats_before_a_restart_are_a_reporting_finding():
    url = "https://drive.google.com/file/d/1BBBBBBBBBBBBBBBBBBBBBBBBB/view"
    lines = [_direct_retry(SINCE + timedelta(minutes=20 * i), url) for i in range(30)]
    for i in range(4):
        dt = NOW - timedelta(minutes=10 * (i + 1))
        lines.append(f"{_ts(dt)} direct   [OK] https://f.example.org/{i}.mp3 -> /m/{i}")
    lines.sort()
    row = _lane(
        snap.LANE_DIRECT,
        light="red",
        waiting=20,
        workable_now=20,
        turns_24h=34,
        work_done_24h=5,
        running_since=(NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M"),
    )
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_DIRECT)),
        {"direct_drip": _drip(lines)},
    )
    checks = {x["check"]: x for x in res["findings"]}
    assert "repeat churn" not in checks
    f = checks["repeat churn before restart"]
    assert f["kind"] == "reporting"
    assert f["evidence"]["numbers"]["repeat_turns_since_drip_started"] == 0


def test_idle_with_work_from_a_host_deferral():
    state = {
        "deferred_until": {
            "direct-host|google-drive": (NOW + timedelta(hours=3)).timestamp(),
            # an expired deferral is not counted
            "direct|https://old.example.org/x.mp4": (
                NOW - timedelta(hours=1)
            ).timestamp(),
        },
        "strikes": {
            "direct|https://drive.google.com/file/d/1CCCCCCCCCCCCCCCCCCC/view": 1
        },
        "direct_backlog_count": 0,
    }
    queue = [
        "https://drive.google.com/file/d/1CCCCCCCCCCCCCCCCCCC/view\t\t123",
        "https://drive.google.com/file/d/1DDDDDDDDDDDDDDDDDDD/view\t\t124",
    ]
    row = _lane(
        snap.LANE_DIRECT,
        light="gray",
        light_reason="Every waiting line, or its host, is deferred for now.",
        waiting=2,
        workable_now=0,
    )
    res = dx.run_checks(
        _dashboard([row]),  # no turn in any hour
        {"direct_drip": _drip([], state)},
        queue_lines=queue,
    )
    f = [x for x in res["findings"] if x["check"] == "idle with work: host deferral"]
    assert len(f) == 1
    n = f[0]["evidence"]["numbers"]
    assert n["idle_hours_with_work_waiting"] == 23
    assert list(n["hosts_deferred_now"]) == ["google-drive"]
    assert n["items_deferred_now"] == 0
    assert n["queue_lines_on_deferred_hosts"] == {"google-drive": 2}
    assert f[0]["kind"] == "decision" and f[0]["auto_fixable"] is False


def test_leads_on_two_channels_of_one_government_are_not_churn():
    # WO-2004: a leads verdict line names the government, not the channel;
    # leads_results.jsonl (checked_at = the verdict's second) says which
    # channel each verdict was about, so the two are two items, not a repeat
    lines, channels = [], {}
    for i in range(12):
        dt = SINCE + timedelta(hours=i)
        for k in range(2):
            at = dt + timedelta(minutes=5 * k)
            lines.append(
                f"{_ts(at)} leads    off-mission"
                f"        Gov {i} School District -- 8 videos checked, none is a"
                " real meeting (identity medium)"
            )
            channels[(at.strftime(snap.TS_FMT), f"Gov {i} School District")] = (
                f"https://youtube.com/@gov{i}-channel{k}"
            )
    row = _lane(snap.LANE_YT, light="yellow", waiting=9, turns_24h=24, work_done_24h=24)
    drip = _drip(lines)
    drip["lead_channels"] = channels
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_YT)), {"youtube_drip": drip}
    )
    assert [x for x in res["findings"] if "churn" in x["check"]] == []
    turns = dx.window_turns(lines, "youtube_drip", SINCE, NOW, channels)
    assert len({t[4] for t in turns}) == 24


def test_reconcile_mismatch_is_a_red_reporting_finding():
    meta = {
        "reconcile": {
            "meetings_in_queue_rows": 1090,
            "distinct_meetings": 1088,
            "equal": False,
            "duplicates": 0,
            "duplicate_examples": [],
            "not_attributed": 0,
        }
    }
    res = dx.run_checks(_dashboard([_lane(snap.LANE_YT)], meta=meta), {})
    f = [x for x in res["findings"] if x["check"] == "reconcile mismatch"]
    assert len(f) == 1
    assert f[0]["severity"] == "red" and f[0]["kind"] == "reporting"
    assert f[0]["evidence"]["numbers"]["difference"] == 2


def test_all_green_gives_no_findings():
    lanes = [
        _lane(snap.LANE_YT, waiting=9, turns_24h=400, work_done_24h=395),
        _lane(snap.LANE_DIRECT, waiting=5, workable_now=5),
        _lane(snap.LANE_NONE, light="gray", waiting=100, capacity_per_day=None),
    ]
    queues = [
        {
            "queue": snap.Q_T3_OTHER,
            "lane": snap.LANE_DIRECT,
            "unit": "meetings",
            "waiting_now": 5,
            "waiting_24h_ago": 9,
            "change": -4,
        },
        {
            "queue": snap.Q_DEFERRED,
            "lane": snap.LANE_NONE,
            "unit": "meetings",
            "waiting_now": 100,
            "waiting_24h_ago": 100,
            "change": 0,
        },
    ]
    res = dx.run_checks(_dashboard(lanes, queues=queues), {}, real_now=NOW)
    assert res["findings"] == []
    assert "no findings" in dx.markdown(res)


def _q(name, lane, n):
    return {
        "queue": name,
        "lane": lane,
        "unit": "meetings",
        "waiting_now": n,
        "waiting_24h_ago": n,
        "change": 0,
    }


def test_starved_render_lane_with_meetings_in_no_lane_needs_work_routed():
    row = _lane(
        snap.LANE_RENDER,
        light="gray",
        light_reason="Starved: only 2 pages it can take; it finished 209 chunks"
        " in the last 24 hours.",
        waiting=2,
        capacity_per_day=1788.0,
        work_done_24h=209,
        efficiency=0.12,
        starved=True,
        chunks_waiting_estimate=20,
    )
    queues = [
        _q(snap.Q_RENDER, snap.LANE_RENDER, 2),
        _q(snap.Q_DEFERRED, snap.LANE_NONE, 3),
        _q(snap.Q_UNLISTED, snap.LANE_NONE, 150),
    ]
    deferred = [
        "# header",
        "https://city.granicus.com/MediaPlayer.php?view_id=1&clip_id=9\t\t1",
        "https://files.example.org/a.mp3\t\t2",
        "https://www.youtube.com/watch?v=abcdefghijk\t\t3",
    ]
    res = dx.run_checks(_dashboard([row], queues=queues), {}, deferred_lines=deferred)
    f = [x for x in res["findings"] if x["check"] == "needs work routed to it"]
    assert len(f) == 1 and f[0]["kind"] == "decision"
    n = f[0]["evidence"]["numbers"]
    assert n["meetings_in_no_lane_it_could_take"] == {
        snap.Q_DEFERRED: 2,
        snap.Q_UNLISTED: 150,
    }
    # WO-2020: the YouTube line goes to a drip-Mac lane (WO-2006 leaves it)
    assert n["long_meetings_drip_mac_lane"] == 1


def test_stuck_youtube_pages_with_no_reason_count_are_a_reporting_finding():
    # WO-2020: a snapshot from before WO-2020 carries no reasons
    queues = [_q(snap.Q_YT_STUCK, snap.LANE_NONE, 29)]
    res = dx.run_checks(_dashboard([_lane(snap.LANE_YT)], queues=queues), {})
    f = [x for x in res["findings"] if x["check"] == "YouTube pages no lane takes"]
    assert len(f) == 1 and f[0]["kind"] == "reporting"


def test_scrub_masks_signed_url_parameters():
    line = "x https://cdn.example.org/a.mp4?Expires=1&Signature=abc123&Key-Pair-Id=K"
    out = dx.scrub(line)
    assert "abc123" not in out and "Signature=..." in out


# ---- WO-2004: evidence after the last restart; flat finding rows -----------
# Synthetic lines in the real shapes (a "drip start" line, Vimeo BLOCK lines,
# WO-2000 direct RETRY LATER lines); made-up slugs and file ids.


def _start(dt, lanes="vimeo,feed"):
    return (
        f"{_ts(dt)} drip start: lanes={lanes} spacing=180s audio/day=3"
        " dry_run=False state=/x/.rtr/vimeo_drip"
    )


def test_blocks_all_before_the_restart_clear_themselves():
    # the Vimeo case on 2026-12-14: blocked most of the day, restarted on new
    # code at 10:17 (here 9:17, so the window holds it), no block since
    slugs = ["a-1", "b-2", "c-3", "d-4"]
    lines = [
        _vimeo_block(SINCE + timedelta(hours=1 + 5 * i), s) for i, s in enumerate(slugs)
    ]
    restart = NOW - timedelta(minutes=43)
    lines.append(_start(restart))
    row = _lane(snap.LANE_VIMEO, light="red", waiting=113)
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_VIMEO)),
        {"vimeo_drip": _drip(lines)},
    )
    checks = {x["check"]: x for x in res["findings"]}
    assert "blocked" not in checks and "single item blocking a lane" not in checks
    f = checks["blocked before restart"]
    assert f["kind"] == "reporting" and f["auto_fixable"] is False
    n = f["evidence"]["numbers"]
    assert n["blocks_since_restart"] == 0 and n["blocks_24h"] == 4
    assert n["drip_restarted_at"] == dx.hhmm(restart)
    assert "clears itself" in f["suggested_action"]


def test_blocks_after_the_restart_are_judged_on_their_own():
    restart = SINCE + timedelta(hours=10)
    lines = [_vimeo_block(SINCE + timedelta(hours=1), "old-1")]
    lines.append(_start(restart))
    lines += [
        _vimeo_block(restart + timedelta(hours=1 + 3 * i), f"new-{i}", minutes=60)
        for i in range(4)
    ]
    row = _lane(snap.LANE_VIMEO, light="red", waiting=113)
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_VIMEO)),
        {"vimeo_drip": _drip(lines)},
    )
    f = [x for x in res["findings"] if x["check"] == "blocked"]
    assert len(f) == 1
    n = f[0]["evidence"]["numbers"]
    assert n["evidence_window"] == "since restart " + dx.hhmm(restart)
    assert n["blocks"] == 4 and n["items_that_hit_a_block"] == 4
    assert "page:old-1" not in n["blocks_per_item"]


def test_churn_after_the_restart_uses_only_post_restart_turns():
    url = "https://drive.google.com/file/d/1EEEEEEEEEEEEEEEEEEEEEEEEE/view"
    restart = SINCE + timedelta(hours=12)
    lines = [_direct_retry(SINCE + timedelta(minutes=10 * i), url) for i in range(40)]
    lines.append(_start(restart, "direct"))
    # the new code still repeats one file after the restart
    lines += [
        _direct_retry(restart + timedelta(minutes=20 * i + 1), url) for i in range(20)
    ]
    row = _lane(
        snap.LANE_DIRECT,
        light="red",
        waiting=20,
        workable_now=20,
        turns_24h=60,
        work_done_24h=1,
    )
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_DIRECT)),
        {"direct_drip": _drip(lines)},
    )
    checks = {x["check"]: x for x in res["findings"]}
    assert "repeat churn before restart" not in checks
    n = checks["repeat churn"]["evidence"]["numbers"]
    assert n["evidence_window"] == "since restart " + dx.hhmm(restart)
    assert n["turns"] == 20 and n["repeat_turns"] == 19


def test_finding_rows_are_flat_and_evidence_is_kept_by_id(tmp_path):
    lines = [
        _vimeo_block(SINCE + timedelta(hours=2), "town-a"),
        _vimeo_block(SINCE + timedelta(hours=7), "town-a"),
        _vimeo_block(SINCE + timedelta(hours=12), "town-a"),
    ]
    row = _lane(snap.LANE_VIMEO, light="red", waiting=36)
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_VIMEO)),
        {"vimeo_drip": _drip(lines)},
    )
    paths = dx.write_outputs(res, tmp_path)
    rows = json.loads(paths["rows"].read_text())
    assert isinstance(rows, list) and rows
    for r in rows:
        assert list(r) == list(dx.ROW_FIELDS)
        assert all(not isinstance(v, (dict, list)) for v in r.values())
        assert r["evidence_summary"].endswith(".")
    top = next(r for r in rows if r["check"] == "single item blocking a lane")
    assert top["evidence_summary"].startswith("Evidence window 24 hours; blocks 3;")
    evidence = json.loads(paths["evidence"].read_text())
    assert evidence[top["id"]]["numbers"]["blocks_per_item"] == {"page:town-a": 3}
    lanes = json.loads(paths["lanes"].read_text())
    assert lanes["lanes"][0]["lane"] == snap.LANE_VIMEO and "findings" not in lanes


def test_vimeo_audio_is_not_idle_before_its_work_arrived():
    # the snapshot's work_waiting_since for the Vimeo audio lane (its first
    # "vimeo GATED" line); the state's "vimeo|" deferrals belong to the
    # Vimeo caption lane and are not counted for it
    state = {
        "deferred_until": {
            f"vimeo|slug-{i}": (NOW + timedelta(hours=3)).timestamp() for i in range(7)
        }
    }
    row = _lane(
        snap.LANE_VIMEO_AUDIO,
        light="gray",
        waiting=2,
        capacity_per_day=3.0,
        work_waiting_since=(NOW - timedelta(minutes=20)).strftime(snap.TS_FMT),
    )
    res = dx.run_checks(_dashboard([row]), {"vimeo_drip": _drip([], state)})
    assert [x for x in res["findings"] if x["check"].startswith("idle")] == []


# ---- WO-2020: stale text and gaps, on real lines --------------------------
# These lines are copied verbatim from ~/.rtr/vimeo_drip/drip.log and
# scripts/tier3_long_meetings_deferred.txt (origin/main, 2026-12-15), and
# the times are the 2026-12-15 08:08 dashboard run's.

REAL_NOW = datetime(2026, 12, 15, 8, 8, 23)
REAL_SINCE = datetime(2026, 12, 14, 8, 7)
REAL_VIMEO_LINES = [
    "[2026-12-14 03:50:13] BLOCK (vimeo_blocked_until): sleeping 240 min --"
    " city-of-rancho-cucamonga-ca-2021-04-22-2021-04-21-ccm-reg-mp4: vimeo"
    " captions fallback: plain-fetch route: player page returned a challenge"
    " (HTTP 401) (video 540243027)",
    "[2026-12-14 07:50:21] BLOCK (vimeo_blocked_until): sleeping 240 min --"
    " town-of-amherst-2026-08-27-hdc-august-27-2026: vimeo captions fallback:"
    " plain-fetch route: player page returned a challenge (HTTP 401) (video"
    " 1222112039)",
    "[2026-12-14 10:17:41] drip start: lanes=vimeo,feed spacing=180s"
    " audio/day=3 dry_run=False state=/Users/oldmcclaude/.rtr/vimeo_drip",
]


def test_block_that_began_before_the_window_still_gives_a_clear_time():
    # The 07:50 block began before the 08:07 window start and ran until the
    # 10:17 restart: 2.2 of the 24 hours. The finding used to drop it and
    # print "(about )".
    meta = {
        "at": REAL_NOW.isoformat(timespec="seconds"),
        "window_start": REAL_SINCE.isoformat(timespec="minutes"),
    }
    row = _lane(
        snap.LANE_VIMEO,
        light="red",
        waiting=22,
        last_log_line=(REAL_NOW - timedelta(minutes=2)).strftime(snap.TS_FMT),
    )
    hours = [
        {
            "hour": (REAL_SINCE + timedelta(hours=i)).strftime("%Y-%m-%d %H:00"),
            "lane": snap.LANE_VIMEO,
            "step": "x",
            "outcome": "done",
            "count": 1,
        }
        for i in range(25)
    ]
    res = dx.run_checks(
        _dashboard([row], meta=meta, hourly=hours),
        {"vimeo_drip": _drip(REAL_VIMEO_LINES)},
    )
    f = {x["check"]: x for x in res["findings"]}["blocked before restart"]
    n = f["evidence"]["numbers"]
    assert n["blocks_24h"] == 1 and n["hours_blocked_of_24"] == 2.2
    assert "(about )" not in f["suggested_action"]
    # the block ended at the restart, so it leaves the window 24 hours later
    assert "(about 2026-12-15 10:17)" in f["suggested_action"]


REAL_DEFERRED = [
    "# WO-2006 (Ryan, 2026-12-14): parked lines may be re-queued when the"
    " Render workers are idle, not only when the queue is empty.",
    "https://comptoncity.granicus.com/MediaPlayer.php?view_id=2&clip_id=2264"
    "\t\t\t\t5:00:03\t",
    "https://www.youtube.com/watch?v=AumDIgXZnBc\t\trtr:ca:ns:municipality-of"
    "-the-county-of-pictou\tMunicipality of the County of Pictou, NS\t1:48:25"
    "\tCouncil meeting 2025-11-18",
    "https://hartford.civicweb.net/Portal/MeetingInformation.aspx?Id=3385\t\t"
    "us:place:0937000\tHartford, CT\t\t",
    # one of the 50 lines WO-2006 moved back (git show 606f7f4e)
    "https://sanramonca.iqm2.com/Citizens/Detail_LegiFile.aspx?Frame=&MeetingID"
    "=5139&MediaPosition=409.779&ID=4653&CssClass=\t\tus:place:0668378\t"
    "San Ramon, CA\t2:48:53\tCity Council Regular Meeting",
]


def test_long_meetings_are_split_by_the_wo2006_rule():
    assert dx.split_deferred(REAL_DEFERRED) == {
        "requeue_now": 1,
        "no_gov_id": 1,
        "drip_mac_lane": 2,
    }


def test_render_finding_cites_wo2006_not_wo299():
    row = _lane(
        snap.LANE_RENDER,
        light="gray",
        waiting=0,
        starved=True,
        capacity_per_day=1788.0,
        chunks_waiting_estimate=0,
    )
    res = dx.run_checks(
        _dashboard([row], queues=[_q(snap.Q_DEFERRED, snap.LANE_NONE, 5)]),
        {},
        deferred_lines=REAL_DEFERRED,
    )
    f = [x for x in res["findings"] if x["check"] == "needs work routed to it"]
    assert len(f) == 1
    act = f[0]["suggested_action"]
    assert "WO-299" not in act and "tier-3 queue is empty" not in act
    assert "1 long meetings carry a gov_id" in act and "WO-2006" in act
    assert "1 long meetings stay parked because they have no gov_id" in act
    n = f[0]["evidence"]["numbers"]
    assert n["meetings_in_no_lane_it_could_take"] == {snap.Q_DEFERRED: 1}


def test_render_finding_with_only_unidentified_long_meetings_still_reports():
    row = _lane(snap.LANE_RENDER, waiting=0, starved=True, chunks_waiting_estimate=0)
    res = dx.run_checks(_dashboard([row]), {}, deferred_lines=REAL_DEFERRED[:3])
    f = [x for x in res["findings"] if x["check"] == "needs work routed to it"]
    assert len(f) == 1
    assert "carry a gov_id and reach" not in f[0]["suggested_action"]


def _stuck(n, reasons):
    q = _q(snap.Q_YT_STUCK, snap.LANE_NONE, n)
    q["reasons"] = reasons
    return [q]


def test_stuck_youtube_finding_reports_reasons_and_asks_no_wo2005_work():
    queues = _stuck(27, {"whisper_already_tried": 20, "video_gone": 4, "other": 3})
    res = dx.run_checks(_dashboard([_lane(snap.LANE_YT)], queues=queues), {})
    f = [x for x in res["findings"] if x["check"] == "YouTube pages no lane takes"]
    assert len(f) == 1 and f[0]["kind"] == "decision"
    act = f[0]["suggested_action"]
    assert "Widen" not in act and "3-downloads" not in act
    assert act.startswith("Why they are stuck: 20 were already tried by Whisper")
    assert "no code change is due" in act
    assert f[0]["evidence"]["numbers"]["reason_video_gone"] == 4


def test_stuck_youtube_pages_whisper_could_fix_are_a_one_off():
    queues = _stuck(5, {"whisper_fixable_not_queued": 2, "video_gone": 3})
    res = dx.run_checks(_dashboard([_lane(snap.LANE_YT)], queues=queues), {})
    f = [x for x in res["findings"] if x["check"] == "YouTube pages no lane takes"]
    assert f[0]["kind"] == "one-off"
    assert "requeue_stuck_for_audio" in f[0]["suggested_action"]


def test_stuck_youtube_pages_that_are_not_whisper_s_need_nothing():
    queues = _stuck(3, {"video_gone": 3})
    res = dx.run_checks(_dashboard([_lane(snap.LANE_YT)], queues=queues), {})
    f = [x for x in res["findings"] if x["check"] == "YouTube pages no lane takes"]
    assert f[0]["kind"] == "reporting"
    assert f[0]["suggested_action"].endswith("Nothing to fix.")


# ---- WO-2025: a daily cap used, or a drip waiting on purpose ---------------
# Real: the "not_workable" stretches the fixed snapshot wrote for the YouTube
# audio lane at 2026-12-16 08:18, and the last two lines of
# ~/.rtr/vimeo_drip/drip.log that morning (also the last two lines of
# tests/fixtures/youtube_drip/wo2025_vimeo_drip_excerpt.log).

WO2025_NOW = datetime(2026, 12, 16, 8, 18, 11)
WO2025_META = {
    "at": WO2025_NOW.isoformat(timespec="seconds"),
    "window_start": (WO2025_NOW - timedelta(hours=24)).isoformat(timespec="minutes"),
}
WO2025_CAP = [
    {"from": "2026-12-15 08:18:11", "to": "2026-12-16 00:00:00", "why": "cap"},
    {"from": "2026-12-16 02:00:06", "to": "2026-12-16 08:18:11", "why": "cap"},
]


def _wo2025_vimeo_tail():
    from pathlib import Path

    path = (
        Path(__file__).parent
        / "fixtures"
        / "youtube_drip"
        / "wo2025_vimeo_drip_excerpt.log"
    )
    return path.read_text().splitlines()[-2:]


def test_wo2025_audio_idle_hours_after_the_daily_cap_are_explained():
    hourly = [
        {
            "hour": h,
            "lane": snap.LANE_AUDIO,
            "step": "audio",
            "outcome": "done",
            "count": 1,
        }
        for h in ("2026-12-16 00:00", "2026-12-16 01:00")
    ]
    state = {"today": {"audio_downloads": 6}, "day": "2026-12-16"}

    def run(row):
        res = dx.run_checks(
            _dashboard([row], meta=WO2025_META, hourly=hourly),
            {"youtube_drip": _drip([], state)},
        )
        return [f for f in res["findings"] if f["check"].startswith("idle with work")]

    row = {"last_log_line": "2026-12-16 08:07:41", "light": "yellow", "waiting": 100}
    # before WO-2025 (no stretches): idle hours and "add a log line"
    old = run(_lane(snap.LANE_AUDIO, **row))
    assert old and "Add a log line" in old[0]["suggested_action"]
    assert old[0]["evidence"]["numbers"]["idle_hours_with_work_waiting"] == 21
    # with them: every idle hour is the used cap, so nothing to report
    assert run(_lane(snap.LANE_AUDIO, not_workable=WO2025_CAP, **row)) == []


def test_wo2025_stale_vimeo_log_is_the_drip_waiting_on_purpose():
    lines = _wo2025_vimeo_tail()
    assert "daily cap of 6 used" in lines[-1]
    row = _lane(
        snap.LANE_VIMEO, light="red", waiting=3, last_log_line="2026-12-16 01:48:28"
    )
    findings = []
    dx.check_running(row, _drip(lines), WO2025_NOW, findings)
    action = findings[0]["suggested_action"]
    assert findings[0]["check"] == "stale log"
    assert action.startswith(
        "The drip is waiting on purpose: vimeo: every item left was set aside"
        " after a try, back by 2026-12-16 10:18; vimeo-audio: the daily"
        " download cap is used"
    )
    assert action.endswith("Nothing to fix.")
    # well past 10:18 with still no line: the drip should have woken up
    findings = []
    dx.check_running(row, _drip(lines), datetime(2026, 12, 16, 10, 40), findings)
    assert findings[0]["suggested_action"].startswith("Check the process is alive")


# ---- WO-2046: the direct lane with no line it can take ---------------------
# Shapes from the real row of 2026-12-23 08:09: one line waiting on
# origin/main, none the drip can take in its own copy of the queue (1
# parked, 1 fed, 36 for the feed lane), no host or line set aside, and the
# drip quiet since its one "waiting" line two days before.

WAIT_LINE = (
    "[2026-12-12 08:08:54] waiting  no lane has work -- direct: nothing"
    " waiting: 38 queue lines, 2 already fed or parked, 36 for the feed lane"
    " (YouTube or Vimeo); checking again every 15 min (next 2026-12-12 08:23)"
)


def _direct_nothing_row(**kw):
    row = _lane(
        snap.LANE_DIRECT,
        light="gray",
        light_reason="Nothing it can do now.",
        waiting=1,
        workable_now=0,
        not_in_drip_copy=1,
        deferred_hosts_now={},
        lines_set_aside_now=0,
        parked_in_queue=1,
        last_log_line="2026-12-12 08:08:54",
    )
    row.update(kw)
    return row


def _direct_state():
    return {
        "direct_backlog_count": 1,
        "direct_parked": ["https://hamden.org/boe-meeting-agendas-minutes-2020"],
        "deferred_until": {},
    }


def test_wo2046_direct_with_nothing_it_can_take_is_waiting_on_purpose():
    res = dx.run_checks(
        _dashboard([_direct_nothing_row()]),
        {"direct_drip": _drip([WAIT_LINE], _direct_state())},
    )
    checks = {x["check"]: x for x in res["findings"] if x["lane"] == snap.LANE_DIRECT}
    assert "idle with work" not in checks  # was "long-term: add a log line"
    stale = checks["stale log"]
    assert stale["severity"] == "yellow"
    assert "waiting on purpose" in stale["suggested_action"]
    assert "Nothing in state.json explains" not in stale["suggested_action"]
    idle = checks["idle with work: waiting on purpose"]
    assert idle["kind"] == "one-off"
    assert "Bring the drip worktree up to main" in idle["suggested_action"]
    assert idle["evidence"]["numbers"]["not_in_drip_copy"] == 1


def test_wo2046_direct_with_nothing_on_main_either_has_nothing_to_fix():
    row = _direct_nothing_row(not_in_drip_copy=0)
    res = dx.run_checks(
        _dashboard([row]), {"direct_drip": _drip([WAIT_LINE], _direct_state())}
    )
    f = [
        x for x in res["findings"] if x["check"] == "idle with work: waiting on purpose"
    ]
    assert len(f) == 1
    assert f[0]["suggested_action"].endswith("Nothing to fix.")


def test_wo2046_direct_with_a_line_it_can_take_is_still_idle_with_work():
    row = _direct_nothing_row(workable_now=1, not_in_drip_copy=0, light="red")
    res = dx.run_checks(
        _dashboard([row]), {"direct_drip": _drip([WAIT_LINE], _direct_state())}
    )
    checks = {x["check"] for x in res["findings"]}
    assert "idle with work" in checks
    assert "idle with work: waiting on purpose" not in checks


# ---- WO-2048: the resting lane ----------------------------------------------
# Synthetic: hand-built rows in the shape the snapshot writes for the new
# lane (no real run of it exists yet).


def test_wo2048_resting_lane_reads_the_direct_drip():
    assert dx.LANE_FOLDER[snap.LANE_RESTING] == "direct_drip"
    assert dx.DEFER_PREFIXES[snap.LANE_RESTING] == {"resting"}


def test_wo2048_resting_lane_that_is_off_is_not_checked():
    off = _lane(snap.LANE_RESTING, status="off", light="gray", waiting=4)
    assert not dx.lane_triggered(off)
    on = _lane(snap.LANE_RESTING, light="gray", waiting=4)
    assert dx.lane_triggered(on)


def test_wo2048_resting_block_comes_from_a_direct_block_line():
    line = (
        f"{_ts(NOW - timedelta(hours=2))} BLOCK (blocked_until): sleeping 60 min"
        " -- HTTP 429 from files.example.gov"
    )
    events = dx.block_events([line], "direct_drip", SINCE, NOW)
    assert {e[2] for e in events} == {snap.LANE_DIRECT, snap.LANE_RESTING}

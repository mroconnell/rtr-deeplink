"""WO-2001: drip_diagnose explains a yellow or red lane from the drip's own
log and state.

Synthetic throughout: hand-built dashboard rows and log lines. The field
names are the ones drip_dashboard_snapshot.py writes (lanes.json, queues.json,
hourly.json, meta.json) and the ones ~/.rtr/*_drip/state.json carries
(deferred_until, strikes, direct_parked, direct_backlog_count). The log
lines copy the shapes seen in ~/.rtr/{youtube,vimeo,direct}_drip/drip.log on
2026-12-13/14 (a Vimeo BLOCK line, a WO-2000 direct RETRY LATER line, a
leads verdict line). The slugs, hosts and file ids are made up; no real
meeting is asserted to exist.
"""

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
    assert f[0]["evidence"]["numbers"]["blocks_24h"] == 4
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
    # a leads verdict line names the government, not the channel
    lines = []
    for i in range(12):
        dt = SINCE + timedelta(hours=i)
        for k in range(2):
            lines.append(
                f"{_ts(dt + timedelta(minutes=5 * k))} leads    off-mission"
                f"        Gov {i} School District -- 8 videos checked, none is a"
                " real meeting (identity medium)"
            )
    row = _lane(snap.LANE_YT, light="yellow", waiting=9, turns_24h=24, work_done_24h=12)
    drip = _drip(lines)
    drip["leads_rows"] = {f"Gov {i} School District": 2 for i in range(12)}
    res = dx.run_checks(
        _dashboard([row], hourly=_all_hours(snap.LANE_YT)), {"youtube_drip": drip}
    )
    checks = {x["check"]: x for x in res["findings"]}
    assert "repeat churn" not in checks
    f = checks["repeats that were separate channels"]
    assert f["kind"] == "reporting"
    n = f["evidence"]["numbers"]
    assert n["repeats_on_another_channel_of_the_same_government"] == 12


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
    assert n["long_meetings_youtube_left_out"] == 1


def test_stuck_youtube_pages_are_a_long_term_finding():
    queues = [_q(snap.Q_YT_STUCK, snap.LANE_NONE, 29)]
    res = dx.run_checks(_dashboard([_lane(snap.LANE_YT)], queues=queues), {})
    f = [x for x in res["findings"] if x["check"] == "YouTube pages no lane takes"]
    assert len(f) == 1 and f[0]["kind"] == "long-term"


def test_scrub_masks_signed_url_parameters():
    line = "x https://cdn.example.org/a.mp4?Expires=1&Signature=abc123&Key-Pair-Id=K"
    out = dx.scrub(line)
    assert "abc123" not in out and "Signature=..." in out

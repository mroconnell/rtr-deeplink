"""WO-1998 / WO-1999: the dashboard counts each waiting meeting once, in the
lane that really takes it, and grades each lane against its bottleneck.

Synthetic throughout: hand-built pages, queue URLs and log lines, using the
field names the real /internal/transcription-backlog answer and
~/.rtr/youtube_drip/state.json carry (slug, platform, video_format,
video_url, source_url_normalized; audio_queue[].slug, captions_done,
vimeo_done) and the real drip.log line shapes seen on 2026-12-14. No real
meeting is asserted to exist. The WO-2020 tests near the end are the
exception: they use real history.jsonl counters and real drip-log lines.
"""

from datetime import datetime, timedelta
from pathlib import Path

from scripts import drip_dashboard_snapshot as snap


def _classify(url):
    # stands in for youtube_drip._classify_queue_url: (keep?, platform)
    if "youtube" in url:
        return True, "youtube"
    if "vimeo" in url:
        return True, "vimeo"
    return False, "platform=granicus, not a YouTube or Vimeo delegator"


# ---- sorting pages and lines into queues --------------------------------


def test_backlog_page_sorted_by_video_format_not_platform():
    kw = {"in_audio": {"in-audio"}, "captions_tried": {"stuck": "failed"}}
    kw["vimeo_tried"] = {"vimeo-tried": "ingested"}
    page = snap.classify_backlog_page
    assert page({"slug": "in-audio", "video_format": "youtube"}, **kw) == snap.Q_AUDIO
    assert page({"slug": "stuck", "video_format": "youtube"}, **kw) == snap.Q_YT_STUCK
    # a CivicWeb page embedding YouTube is the YouTube lane's, not Render's
    civicweb = {"slug": "cw", "platform": "civicweb", "video_format": "youtube"}
    assert page(civicweb, **kw) == snap.Q_YT_NEW
    assert page({"slug": "v", "video_format": "vimeo"}, **kw) == snap.Q_VIMEO_PAGES
    assert page({"slug": "vimeo-tried", "video_format": "vimeo"}, **kw) == snap.Q_RENDER
    assert page({"slug": "g", "video_format": "hls"}, **kw) == snap.Q_RENDER


def test_queue_line_goes_to_the_lane_that_takes_it():
    line = snap.classify_queue_line
    kw = {"handed": {"https://city.granicus.com/handed"}, "parked": {"https://p.x/1"}}
    assert line("https://www.youtube.com/watch?v=abcdefghijk", _classify, **kw) == (
        snap.Q_T3_YT
    )
    assert line("https://vimeo.com/123456789", _classify, **kw) == snap.Q_T3_VIMEO
    assert line("https://drive.google.com/file/d/x", _classify, **kw) == (
        snap.Q_T3_DRIVE
    )
    assert line("https://city.granicus.com/clip/1", _classify, **kw) == snap.Q_T3_OTHER
    assert line("https://city.granicus.com/handed", _classify, **kw) == snap.Q_T3_YT
    assert line("https://p.x/1", _classify, **kw) == snap.Q_T3_PARKED


def test_url_identity_treats_two_shapes_of_one_video_as_one_meeting():
    a = snap.url_identity("https://www.youtube.com/watch?v=abcdefghijk&si=zz")
    b = snap.url_identity("https://youtu.be/abcdefghijk")
    assert a == b == "youtube:abcdefghijk"
    assert snap.url_identity("https://WWW.City.gov/meeting/1/") == snap.url_identity(
        "https://city.gov/meeting/1?utm_source=x"
    )


# ---- dedupe and precedence ------------------------------------------------


def test_assign_once_keeps_the_meeting_in_the_first_queue_by_precedence():
    members = [
        # listed in reverse precedence on purpose
        (snap.Q_DEFERRED, "youtube:aaaaaaaaaaa", "long copy"),
        (snap.Q_T3_YT, "youtube:aaaaaaaaaaa", "queue copy"),
        (snap.Q_T3_YT, "page:already-a-page", "line for an existing page"),
        (snap.Q_YT_NEW, "page:already-a-page", "page"),
        (snap.Q_AUDIO, "page:audio", "audio"),
        (snap.Q_T3_OTHER, None, "unreadable line"),
    ]
    out = snap.assign_once(members)
    assert out["queues"][snap.Q_T3_YT] == 1  # youtube:aaa..., not the page
    assert out["queues"][snap.Q_YT_NEW] == 1
    assert out["queues"][snap.Q_DEFERRED] == 0
    assert out["queues"][snap.Q_AUDIO] == 1
    assert out["duplicates"] == 2
    assert out["not_attributed"] == 1
    assert len(out["distinct"]) == 3
    assert "kept in 'Tier-3 queue: YouTube'" in " ".join(out["examples"])


def test_residual_unlisted_subtracts_every_named_page():
    assert snap.residual_unlisted(10, {"a", "b", "c"}) == 7
    assert snap.residual_unlisted(2, {"a", "b", "c"}) == 0
    assert snap.residual_unlisted(None, {"a"}) is None


# ---- reconciliation ---------------------------------------------------------


def _rows(counts):
    return [
        {"queue": q, "unit": snap.QUEUE_UNIT[q], "waiting_now": n}
        for q, n in counts.items()
    ]


def test_reconcile_equal_when_rows_match_distinct_meetings():
    assigned = snap.assign_once(
        [(snap.Q_T3_YT, "youtube:aaaaaaaaaaa", ""), (snap.Q_RENDER, "page:p", "")]
    )
    rows = _rows(
        {snap.Q_T3_YT: 1, snap.Q_RENDER: 1, snap.Q_UNLISTED: 5, snap.Q_CHANNELS: 900}
    )
    out = snap.reconcile(rows, assigned, {snap.Q_UNLISTED: 5})
    # channels are not meetings and stay out of both sides
    assert out["meetings_in_queue_rows"] == out["distinct_meetings"] == 7
    assert out["equal"] is True


def test_reconcile_unequal_when_a_row_double_counts():
    assigned = snap.assign_once([(snap.Q_RENDER, "page:p", "")])
    rows = _rows({snap.Q_RENDER: 1, snap.Q_YT_NEW: 1})  # same page counted twice
    out = snap.reconcile(rows, assigned, {})
    assert out["meetings_in_queue_rows"] == 2 and out["distinct_meetings"] == 1
    assert out["equal"] is False


# ---- lights and efficiency --------------------------------------------------


def test_light_thresholds():
    base = {"capacity_per_day": 400.0, "waiting": 5, "running": True}
    assert snap.light(**base, blocked_hours=0, eff=0.8)[0] == "green"
    assert snap.light(**base, blocked_hours=0, eff=0.79)[0] == "yellow"
    assert snap.light(**base, blocked_hours=0, eff=0.5)[0] == "yellow"
    assert snap.light(**base, blocked_hours=0, eff=0.49)[0] == "red"
    assert snap.light(**base, blocked_hours=13, eff=0.9)[0] == "red"
    assert snap.light(**{**base, "running": False}, blocked_hours=0, eff=1)[0] == "red"
    assert snap.light(**{**base, "waiting": 0}, blocked_hours=0, eff=0.1)[0] == "gray"
    unknown = {**base, "capacity_per_day": None}
    assert snap.light(**unknown, blocked_hours=0, eff=None)[0] == "gray"


def test_efficiency_with_partial_hours():
    now = datetime(2026, 12, 14, 9, 0)
    since = now - timedelta(hours=24)
    # blocked 6 hours, up the whole day, work waiting all day: 18 free hours
    hours, blocked = snap.hours_with_work(
        start=since,
        end=now,
        up_from=since,
        up_to=now,
        blocked=[(since + timedelta(hours=2), since + timedelta(hours=8))],
        work_waiting=True,
    )
    assert (hours, blocked) == (18.0, 6.0)
    expected, eff = snap.efficiency(400.0, 240, hours)
    assert expected == 300.0 and eff == 0.8
    # under one free hour: too little to grade
    assert snap.efficiency(400.0, 10, 0.5)[1] is None
    # unknown capacity: nothing expected, nothing graded
    assert snap.efficiency(None, 10, 24) == (None, None)


def test_direct_hours_held_back_by_the_render_gate_are_not_counted():
    now = datetime(2026, 12, 14, 9, 0)
    since = now - timedelta(hours=24)
    hours, _ = snap.hours_with_work(
        start=since,
        end=now,
        up_from=since,
        up_to=now,
        blocked=[],
        work_waiting=True,
        idle_hours=4,
    )
    assert hours == 20.0


# ---- log parsing --------------------------------------------------------------


def test_parse_log_lines_counts_turns_and_blocks():
    since = datetime(2026, 12, 13, 9, 0)
    lines = [
        "[2026-12-14 08:07:01] leads    off-mission        Some District -- x",
        "[2026-12-14 08:14:03] leads    add [SKIP] resolve raised: x",
        "[2026-12-14 08:20:00] feed     [OK] https://www.youtube.com/watch?v=x -> /m/y",
        "[2026-12-14 08:30:00] gate     waiting 191s before adding this lead",
        "[2026-12-14 08:40:00] BLOCK (blocked_until): sleeping 15 min -- 429",
        "[2026-12-14 08:50:00] audio    INGESTED some-slug -- 50 segments",
        "[2026-12-12 08:50:00] captions INGESTED too-old -- 1 segment",
    ]
    turns, blocks = snap.parse_log_lines(lines, "youtube_drip", since)
    lanes = [t[1] for t in turns]
    assert lanes.count(snap.LANE_YT) == 4  # off-mission, add, feed, block
    assert lanes.count(snap.LANE_AUDIO) == 1
    assert blocks == [
        (
            datetime(2026, 12, 14, 8, 40),
            datetime(2026, 12, 14, 8, 55),
            snap.LANE_YT,
        )
    ]


def test_direct_lane_repeating_few_files_all_day_is_red():
    # The WO-2000 case: the direct drip re-asked Google Drive for the same
    # three files all day (RETRY LATER lines in the post-WO-2000 shape) and
    # finished one other file. Raw turns would grade it green; useful work
    # counts each file once and grades it red.
    since = datetime(2026, 12, 13, 10, 0)
    drive = [f"https://drive.google.com/file/d/{c * 33}/view" for c in "abc"]
    lines = []
    t = since + timedelta(minutes=1)
    for i in range(380):
        url = drive[i % 3]
        lines.append(
            f"[{t:%Y-%m-%d %H:%M:%S}] direct   RETRY LATER (x; host google-drive"
            f" until y)   {url}   [RETRY-LATER] drive-not-served: z"
        )
        t += timedelta(minutes=3, seconds=45)
    lines.append(
        f"[{t:%Y-%m-%d %H:%M:%S}] direct   [OK] https://files.example.org/a.mp4 -> /m/x"
    )
    turns, _ = snap.parse_log_lines(lines, "direct_drip", since)
    assert sum(1 for x in turns if x[1] == snap.LANE_DIRECT) == 381
    useful = snap.useful_work(turns, since)[snap.LANE_DIRECT]
    assert useful == 4  # three Drive files once each, plus the finished one
    expected, eff = snap.efficiency(411.4, useful, 24.0)
    colour, _ = snap.light(
        capacity_per_day=411.4, waiting=220, running=True, blocked_hours=0, eff=eff
    )
    assert colour == "red"


def test_useful_work_skips_an_item_tried_the_day_before_unless_it_finished():
    since = datetime(2026, 12, 13, 10, 0)
    before = since - timedelta(hours=2)
    turns = [
        (before, snap.LANE_YT, "channel leads", "", "lead:Town A"),
        (before, snap.LANE_YT, "captions", "", "page:b"),
        (since + timedelta(hours=1), snap.LANE_YT, "channel leads", "", "lead:Town A"),
        (since + timedelta(hours=1), snap.LANE_YT, "captions", "done", "page:b"),
        (since + timedelta(hours=2), snap.LANE_YT, "captions", "done", "page:c"),
        (since + timedelta(hours=3), snap.LANE_YT, "captions", "done", "page:c"),
    ]
    # Town A: repeat, no final outcome -> 0; b: repeat but finished -> 1;
    # c: new, tried twice -> 1
    assert snap.useful_work(turns, since)[snap.LANE_YT] == 2


def test_turn_item_reads_the_item_from_real_line_shapes():
    item = snap.turn_item
    assert item("captions", " some-slug -- 12 segments") == "page:some-slug"
    assert item("channel leads", " Lee County School District -- no match") == (
        "lead:Lee County School District"
    )
    assert item("channel leads", " [OK] https://youtu.be/abcdefghijk -> /m/x") == (
        "youtube:abcdefghijk"
    )
    assert item("blocked", "sleeping 15 min -- town-a: vimeo captions") == (
        "page:town-a"
    )


def test_direct_line_deferred_by_line_or_by_host():
    # WO-2000's state.json keys: direct|<url> and direct-host|<host>
    now = 1_000_000.0
    state = {
        "deferred_until": {
            "direct-host|google-drive": now + 3600,
            "direct|https://city.granicus.com/clip/1": now + 60,
            "direct|https://city.granicus.com/clip/2": now - 60,  # expired
        }
    }

    def host(url):
        return "google-drive" if "drive.google" in url else "city.granicus.com"

    deferred = snap.direct_line_deferred
    assert deferred("https://drive.google.com/file/d/x", state, host, now)
    assert deferred("https://city.granicus.com/clip/1", state, host, now)
    assert not deferred("https://city.granicus.com/clip/2", state, host, now)
    assert not deferred("https://drive.google.com/file/d/x", state, None, now)


# ---- WO-2001: the transcript-wanted lists and the Render lane ------------
# Synthetic: page dicts in the shape /internal/transcript-wanted returns
# (slug, title, platform, external_id, source_url_normalized, video_url) and
# the queue-stats fields get_transcription_queue_summary() returns.


def test_wanted_pages_go_to_the_lane_that_reads_that_list():
    kw = {
        "named": {"already-counted"},
        "in_audio": {"in-audio"},
        "captions_tried": {"tried": "failed", "already-counted": "failed"},
        "vimeo_tried": {"vimeo-tried": "skipped"},
    }
    yt = [{"slug": s} for s in ("tried", "new", "in-audio", "already-counted")]
    assert snap.attribute_wanted(yt, "youtube", **kw) == [
        (snap.Q_YT_STUCK, "page:tried", "tried"),
        (snap.Q_YT_NEW, "page:new", "new"),
    ]
    vimeo = [{"slug": "v-new"}, {"slug": "vimeo-tried"}]
    # a Vimeo page already tried is no lane's; it stays in the remainder row
    assert snap.attribute_wanted(vimeo, "vimeo", **kw) == [
        (snap.Q_VIMEO_PAGES, "page:v-new", "v-new")
    ]


def test_render_lane_is_graded_in_chunks_and_gray_when_starved():
    stats = {
        "active_jobs": 0,
        "remaining_chunks_in_active_jobs": 0,
        "cumulative_chunks_completed_all_time": 50_209,
        "cumulative_jobs_completed_all_time": 5_000,
    }
    prev = {"render_chunks_completed_all_time": 50_000}
    row = snap.render_lane(stats=stats, prev_counters=prev, waiting=2, had_work=True)
    assert row["unit"] == "audio chunks"
    assert row["capacity_per_day"] == snap.RENDER_CHUNKS_PER_DAY == 1788
    assert row["work_done_24h"] == 209
    assert row["chunks_per_job_all_time"] == 10.0
    assert row["starved"] is True and row["light"] == "gray"
    assert row["light_reason"].startswith("Starved: only 2 pages it can take")
    assert "209 chunks" in row["light_reason"]


def test_render_lane_says_when_the_chunk_counter_fell_after_deletes():
    """WO-2049: real numbers from the 2026-12-24 snapshot. The counter went
    72,114 -> 71,839 after the 2026-12-23 Archive deletes; the row showed
    "-275 chunks" and an efficiency of -0.15."""
    stats = {
        "active_jobs": 0,
        "remaining_chunks_in_active_jobs": 0,
        "cumulative_chunks_completed_all_time": 71_839,
        "cumulative_jobs_completed_all_time": 5_921,
    }
    prev = {"render_chunks_completed_all_time": 72_114}
    starved = snap.render_lane(
        stats=stats, prev_counters=prev, waiting=4, had_work=True
    )
    assert starved["work_done_24h"] is None
    assert starved["efficiency"] is None
    assert starved["light"] == "gray"
    assert "-275" not in starved["light_reason"]
    assert "fell by 275" in starved["light_reason"]
    full = snap.render_lane(stats=stats, prev_counters=prev, waiting=400, had_work=True)
    assert full["work_done_24h"] is None and full["light"] == "gray"
    assert full["light_reason"].startswith("The all-time chunk count fell by 275")


def test_render_lane_with_a_full_queue_gets_a_real_light():
    stats = {
        "active_jobs": 2,
        "remaining_chunks_in_active_jobs": 40,
        "cumulative_chunks_completed_all_time": 51_600,
        "cumulative_jobs_completed_all_time": 5_000,
    }
    prev = {"render_chunks_completed_all_time": 50_000}
    row = snap.render_lane(stats=stats, prev_counters=prev, waiting=400, had_work=True)
    assert row["starved"] is False
    assert row["efficiency"] == round(1600 / 1788, 2)
    assert row["light"] == "green"


# WO-2020: the real history.jsonl counters of 2026-12-14/15 (queues left
# out). No snapshot was exactly 24 hours before the 2026-12-15 08:07 run,
# and the one just over 24 hours old (07:37) predates the chunk counter, so
# the lane read "an unknown number of chunks".
REAL_HISTORY = [
    {"at": "2026-12-13T07:37", "queues": {}},
    {"at": "2026-12-14T07:37", "queues": {}},
    {
        "at": "2026-12-14T10:06",
        "counters": {
            "render_jobs_completed_all_time": 5852,
            "render_chunks_completed_all_time": 72956,
        },
    },
    {
        "at": "2026-12-14T10:52",
        "counters": {
            "render_jobs_completed_all_time": 5861,
            "render_chunks_completed_all_time": 72990,
        },
    },
]


def test_counters_baseline_takes_the_oldest_snapshot_18_to_30_hours_old():
    now = datetime(2026, 12, 15, 8, 7)
    counters, hours = snap.counters_baseline(REAL_HISTORY, now)
    assert counters["render_chunks_completed_all_time"] == 72956
    assert round(hours, 2) == 22.02
    # none in range -> nothing, and the lane stays gray
    assert snap.counters_baseline(REAL_HISTORY, datetime(2026, 12, 14, 12, 0)) == (
        {},
        None,
    )


def test_render_lane_scales_a_22_hour_change_to_24_hours_and_says_so():
    now = datetime(2026, 12, 15, 8, 7)
    prev, hours = snap.counters_baseline(REAL_HISTORY, now)
    stats = {
        "remaining_chunks_in_active_jobs": 0,
        "cumulative_chunks_completed_all_time": 73691,
        "cumulative_jobs_completed_all_time": 5954,
    }
    row = snap.render_lane(
        stats=stats, prev_counters=prev, prev_hours=hours, waiting=0, had_work=False
    )
    assert row["work_done_24h"] == round(735 * 24 / hours) == 801
    assert row["light"] == "gray" and "unknown" not in row["light_reason"]
    assert (
        "scaled to 24 hours from 735 chunks in the 22.0 hours" in (row["light_reason"])
    )
    # no usable snapshot: still gray, still says it does not know
    row = snap.render_lane(
        stats=stats, prev_counters={}, prev_hours=None, waiting=0, had_work=False
    )
    assert row["work_done_24h"] is None
    assert "an unknown number of chunks" in row["light_reason"]


def test_stuck_reasons_from_real_captions_lines():
    # WO-2020: the real drip-log details WO-2005's tests use
    # (tests/fixtures/youtube_drip/wo2005_drip_log_excerpt.log), classified
    # by the drip's own rules.
    from scripts import youtube_drip as yd

    log = (
        Path(__file__).parent
        / "fixtures"
        / "youtube_drip"
        / "wo2005_drip_log_excerpt.log"
    )
    details = yd.caption_details_from_logs([log])
    slugs = sorted(details) + ["tried-by-whisper", "no-record"]
    state = {"audio_done": {"tried-by-whisper": "skipped"}}
    got = snap.stuck_reasons(slugs, state, details, yd.classify_caption_detail)
    assert got == {
        "video_unplayable": 1,
        "other_language_captions": 2,
        # captions disabled (Middletown, Albion): a gap if left in "stuck"
        "whisper_fixable_not_queued": 2,
        "video_gone": 1,
        "other": 1,
        "whisper_already_tried": 1,
        "no_reason_recorded": 1,
    }
    # state.json's captions_detail wins over the log
    state["captions_detail"] = {"no-record": "VideoUnavailable: gone"}
    assert snap.stuck_reasons(["no-record"], state, {}, yd.classify_caption_detail) == {
        "video_gone": 1
    }


def test_unlisted_note_says_why_resting_is_not_known_yet():
    assert "PR #2258" in snap.unlisted_note(False)
    assert "Resting pages have their own row" in snap.unlisted_note(True)


# ---- WO-1997: the Vimeo audio lane --------------------------------------------
# Log lines in the Vimeo drip's real format (scripts/youtube_drip.py's
# lane_vimeo and _reap_vimeo_audio logger.info calls); slugs are synthetic.


def test_gated_vimeo_page_waiting_for_whisper_is_counted_in_vimeo_audio_only():
    kw = {"in_audio": set(), "captions_tried": {}, "in_vimeo_audio": {"gated"}}
    kw["vimeo_tried"] = {"gated": "needs_audio"}
    page = snap.classify_backlog_page
    assert page({"slug": "gated", "video_format": "vimeo"}, **kw) == snap.Q_VIMEO_AUDIO
    assert page({"slug": "other", "video_format": "vimeo"}, **kw) == snap.Q_VIMEO_PAGES
    # it precedes "Vimeo pages waiting for captions", so one meeting, one row
    assigned = snap.assign_once(
        [
            (snap.Q_VIMEO_PAGES, "page:gated", "backlog copy"),
            (snap.Q_VIMEO_AUDIO, "page:gated", "audio queue copy"),
        ]
    )
    assert assigned["queues"][snap.Q_VIMEO_AUDIO] == 1
    assert assigned["queues"][snap.Q_VIMEO_PAGES] == 0
    rows = _rows({snap.Q_VIMEO_AUDIO: 1, snap.Q_VIMEO_PAGES: 0})
    assert snap.reconcile(rows, assigned, {})["equal"] is True
    assert snap.QUEUE_LANE[snap.Q_VIMEO_AUDIO] == snap.LANE_VIMEO_AUDIO


def test_parse_log_lines_puts_vimeo_audio_in_its_own_lane():
    since = datetime(2026, 12, 13, 9, 0)
    lines = [
        "[2026-12-14 08:00:00] vimeo    GATED    gated -- sent to the Vimeo Whisper path",
        "[2026-12-14 08:05:00] vimeo    ROBOTS   blocked -- robots.txt disallows",
        "[2026-12-14 09:00:00] vimeo-audio INGESTED gated -- 812 segments",
        "[2026-12-14 10:00:00] vimeo-audio FAILED   other -- no usable audio",
    ]
    turns, _ = snap.parse_log_lines(lines, "vimeo_drip", since)
    by_lane = [(t[1], t[3]) for t in turns]
    assert by_lane == [
        (snap.LANE_VIMEO, "handed"),  # WO-2025: a hand-off is useful work
        (snap.LANE_VIMEO, "skipped"),
        (snap.LANE_VIMEO_AUDIO, "done"),
        (snap.LANE_VIMEO_AUDIO, "failed"),
    ]


# ---- WO-2004: restarts, channel keys, second fetches, process flags --------
# Synthetic log lines in the real shapes seen in ~/.rtr/*_drip/drip.log on
# 2026-12-14 ("drip start: lanes=...", a Vimeo BLOCK line, a "gate waiting
# ... second fetch" line, a leads verdict line, a "vimeo GATED" line) and
# leads_results.jsonl rows with their real fields (channel_url, government,
# checked_at). The slugs, governments and channel handles are made up.

START = (
    "[{t}] drip start: lanes=vimeo,feed spacing=180s audio/day=3"
    " dry_run=False state=/x/.rtr/vimeo_drip"
)


def test_a_block_ends_at_the_next_drip_restart():
    since = datetime(2026, 12, 13, 11, 0)
    lines = [
        "[2026-12-14 07:50:21] BLOCK (vimeo_blocked_until): sleeping 240 min --"
        " town-a-2026-08-27-hdc: vimeo captions fallback: plain-fetch route:"
        " player page returned a challenge (HTTP 401) (video 1222112039)",
        START.format(t="2026-12-14 10:17:41"),
        "[2026-12-14 10:29:06] vimeo    INGESTED city-b-2026-08-04 -- 2003 segments",
    ]
    out = snap.parse_log(lines, "vimeo_drip", since)
    assert out["restarts"] == [datetime(2026, 12, 14, 10, 17, 41)]
    # 07:50 + 240 min would be 11:50; the new process did not sleep it out.
    # WO-2035: a Vimeo block pauses the Vimeo Whisper lane too.
    assert out["blocks"] == [
        (
            datetime(2026, 12, 14, 7, 50, 21),
            datetime(2026, 12, 14, 10, 17, 41),
            lane,
        )
        for lane in (snap.LANE_VIMEO, snap.LANE_VIMEO_AUDIO)
    ]
    now = datetime(2026, 12, 14, 11, 0)
    assert snap.last_restart(out["restarts"], since, now) == out["restarts"][0]
    early = datetime(2026, 12, 14, 10, 0)
    assert snap.last_restart(out["restarts"], since, early) is None


def _window(**kw):
    w = {
        "hours": 24.0,
        "blocked_hours": 0.0,
        "turns": 0,
        "work_done": 0,
        "eff": None,
        "capacity_per_day": 411.4,
        "waiting": 100,
        "running": True,
        "unit": "Vimeo turns",
        "work_from": None,
    }
    w.update(kw)
    return w


def test_light_uses_the_hours_since_restart_once_two_hours_old():
    # the Vimeo case: blocked most of the day on the old code, then about
    # one ingest every 3.5 minutes since the restart
    full = _window(blocked_hours=21.0, turns=22, work_done=14)
    after = _window(hours=2.5, turns=40, work_done=40, eff=0.93)
    restart = datetime(2026, 12, 14, 10, 17)
    colour, reason, window = snap.pick_window(
        full=full, since_restart=after, restarted_at=restart
    )
    assert (colour, window) == ("green", "since restart")
    assert reason.startswith(
        "Graded on the 2.5 hours since the drip restarted at 10:17."
    )


def test_light_keeps_the_24_hours_while_the_restart_is_under_two_hours_old():
    full = _window(blocked_hours=23.2, turns=22, work_done=14)
    after = _window(hours=0.7, turns=12, work_done=12)
    restart = datetime(2026, 12, 14, 10, 17)
    colour, reason, window = snap.pick_window(
        full=full, since_restart=after, restarted_at=restart
    )
    assert (colour, window) == ("red", "24 hours")
    assert "restarted at 10:17, under 2 hours ago" in reason
    assert "since then 12 Vimeo turns in 0.7 hours" in reason
    assert "Blocked for 23.2 of the last 24 hours." in reason


def test_blocked_for_more_than_half_of_a_short_window_is_red():
    full = _window(eff=0.9)
    short = _window(hours=4.0, blocked_hours=2.5, eff=0.9)
    colour, reason, _ = snap.pick_window(
        full=full, since_restart=short, restarted_at=datetime(2026, 12, 14, 6)
    )
    assert colour == "red"
    assert reason == (
        "Graded on the 4.0 hours since the drip restarted at 06:00."
        " Blocked for 2.5 of the 4.0 hours."
    )


def test_repeats_before_the_restart_do_not_grade_the_new_code():
    # the direct case: 380 RETRY turns on three Drive files before the
    # 09:50 restart, then only new files
    since = datetime(2026, 12, 13, 11, 0)
    restart = datetime(2026, 12, 14, 9, 50)
    turns = [
        (since + timedelta(minutes=3 * i), snap.LANE_DIRECT, "retry", "", f"d{i % 3}")
        for i in range(380)
    ]
    turns += [
        (
            restart + timedelta(minutes=3 * i),
            snap.LANE_DIRECT,
            "direct",
            "done",
            f"n{i}",
        )
        for i in range(50)
    ]
    assert snap.useful_work(turns, since)[snap.LANE_DIRECT] == 53
    assert snap.useful_work(turns, restart)[snap.LANE_DIRECT] == 50


def test_leads_are_keyed_by_channel_and_second_fetches_are_turns(tmp_path):
    results = tmp_path / "leads_results.jsonl"
    results.write_text(
        '{"channel_url": "https://youtube.com/@towna-schools?si=x", "government":'
        ' "Town A School District", "verdict": "off-mission",'
        ' "checked_at": "2026-12-14T09:30:09"}\n'
        '{"channel_url": "https://www.youtube.com/channel/UCaaaaaaaaaaaaaaaaaaaaaa",'
        ' "government": "Town A School District", "verdict": "off-mission",'
        ' "checked_at": "2026-12-14T09:37:14"}\n'
    )
    channels = snap.load_lead_channels(results)
    lines = [
        "[2026-12-14 09:26:50] gate     waiting 220s before this lead's second fetch",
        "[2026-12-14 09:30:09] leads    off-mission        Town A School District --"
        " 8 videos checked, none is a real meeting (identity medium)",
        "[2026-12-14 09:33:24] gate     waiting 220s before this lead's second fetch",
        "[2026-12-14 09:37:14] leads    off-mission        Town A School District --"
        " 8 videos checked, none is a real meeting (identity medium)",
    ]
    since = datetime(2026, 12, 13, 11, 0)
    turns, _ = snap.parse_log_lines(lines, "youtube_drip", since, channels)
    assert len(turns) == 4 and all(t[1] == snap.LANE_YT for t in turns)
    one = "channel:url:youtube.com/@towna-schools"
    two = "channel:url:youtube.com/channel/UCaaaaaaaaaaaaaaaaaaaaaa"
    assert [t[4] for t in turns] == ["fetch2:" + one, one, "fetch2:" + two, two]
    # two channels of one government are two items, each fetched twice
    assert snap.useful_work(turns, since)[snap.LANE_YT] == 4
    # without the results file, the government key is the fallback
    turns, _ = snap.parse_log_lines(lines, "youtube_drip", since)
    assert {t[4] for t in turns if not t[4].startswith("fetch2:")} == {
        "lead:Town A School District"
    }


def test_capacity_flags_come_from_the_running_process():
    line = (
        "Mon Dec 14 10:34:02 2026 /usr/bin/python -u scripts/youtube_drip.py"
        " --lanes captions,feed,audio,leads --audio-per-day 6"
    )
    lanes, s = snap.parse_process_line(line)
    assert lanes == ["captions", "feed", "audio", "leads"]
    assert s["started"] == "2026-12-14 10:34"
    assert s["audio_per_day"] == 6.0
    assert s["spacing"] is None and s["vimeo_audio_per_day"] is None
    _, s = snap.parse_process_line(
        "Mon Dec 14 10:17:41 2026 python scripts/youtube_drip.py --lanes vimeo,feed"
        " --spacing-seconds 120 --vimeo-audio-per-day=4"
    )
    assert s["spacing"] == 120.0 and s["vimeo_audio_per_day"] == 4.0


def test_vimeo_audio_lane_judged_on_its_own_blocks_and_work():
    since = datetime(2026, 12, 13, 11, 0)
    lines = [
        "[2026-12-14 07:50:21] BLOCK (vimeo_blocked_until): sleeping 240 min --"
        " town-a: vimeo captions fallback: player page returned a challenge",
        "[2026-12-14 08:00:00] BLOCK (blocked_until): sleeping 15 min -- 429",
        "[2026-12-14 10:47:21] vimeo    GATED    gated-a -- sent to the Vimeo"
        " Whisper path",
        "[2026-12-14 10:55:19] vimeo    GATED    gated-b -- sent to the Vimeo"
        " Whisper path",
    ]
    out = snap.parse_log(lines, "vimeo_drip", since)
    audio_blocks = [b for b in out["blocks"] if b[2] == snap.LANE_VIMEO_AUDIO]
    # WO-2035: a Vimeo block pauses the Whisper lane too (it now waits on
    # vimeo_blocked_until), and so does a whole-process block
    assert audio_blocks == [
        (
            datetime(2026, 12, 14, 7, 50, 21),
            datetime(2026, 12, 14, 11, 50, 21),
            snap.LANE_VIMEO_AUDIO,
        ),
        (
            datetime(2026, 12, 14, 8, 0),
            datetime(2026, 12, 14, 8, 15),
            snap.LANE_VIMEO_AUDIO,
        ),
    ]
    work_from = snap.vimeo_audio_work_from
    assert work_from(out["turns"], {"gated-a", "gated-b"}, since) == datetime(
        2026, 12, 14, 10, 47, 21
    )
    # a queued slug with no GATED line in the log: the whole window
    assert work_from(out["turns"], {"gated-a", "older"}, since) is None
    # work that just arrived is too soon to grade, not red
    w = _window(
        capacity_per_day=3.0, waiting=2, work_from=datetime(2026, 12, 14, 10, 47, 21)
    )
    colour, reason, _ = snap.pick_window(full=w, since_restart=None, restarted_at=None)
    assert colour == "gray" and "only arrived at 10:47" in reason


# ---- WO-2025: hand-offs, "waiting" lines and daily caps ---------------------
# Real lines: tests/fixtures/youtube_drip/wo2025_*_excerpt.log are lines
# copied verbatim from ~/.rtr/vimeo_drip/drip.log and
# ~/.rtr/youtube_drip/drip.log (2026-12-10 to 2026-12-16), in log order. The
# dashboard of 2026-12-16 08:08 graded these lanes from those logs.

WO2025 = Path(__file__).parent / "fixtures" / "youtube_drip"
WO2025_NOW = datetime(2026, 12, 16, 8, 18, 11)
WO2025_SINCE = WO2025_NOW - timedelta(hours=24)
VIMEO_RESTART = datetime(2026, 12, 15, 10, 8, 2)


def _wo2025(name, folder):
    lines = (WO2025 / name).read_text().splitlines()
    return lines, snap.parse_log(lines, folder, WO2025_SINCE)


def test_wo2025_a_gated_turn_is_useful_work_even_after_a_restart():
    # The 08:08 dashboard said "19 of its 19 turns were repeat tries on
    # items already tried". Ludington was first tried on 2026-12-14
    # (FAILED, human check, retried later); after the 10:08 restart its
    # turn sent it to Whisper (GATED), which is the lane's work on it.
    _lines, p = _wo2025("wo2025_vimeo_drip_excerpt.log", "vimeo_drip")
    assert p["restarts"][-1] == VIMEO_RESTART
    after = [t for t in p["turns"] if t[1] == snap.LANE_VIMEO and t[0] > VIMEO_RESTART]
    assert [t[3] for t in after] == ["handed"] * 4
    before = {t[4] for t in p["turns"] if t[0] < VIMEO_RESTART}
    ludington = "page:2023-09-26-september-25th-2023-ludington-city-council-meeting"
    assert ludington in before
    assert snap.useful_work(p["turns"], VIMEO_RESTART)[snap.LANE_VIMEO] == 4


def test_wo2025_waiting_line_is_parsed():
    lines, p = _wo2025("wo2025_vimeo_drip_excerpt.log", "vimeo_drip")
    assert len(p["waits"]) == 12
    w = snap.parse_wait_line(lines[-1])  # 2026-12-16 01:48:28
    assert w["every"] == 900
    assert w["notes"]["vimeo"].startswith("2 not done, 2 set aside")
    # back at 10:17 (so by 10:18), picked up at the drip's next check
    assert snap.wait_note_idle("vimeo", w["notes"]["vimeo"], w) == (
        "set aside",
        datetime(2026, 12, 16, 10, 18, 28),
    )
    assert snap.wait_note_idle("vimeo-audio", w["notes"]["vimeo-audio"], w) == (
        "cap",
        datetime(2026, 12, 17, 0, 3, 28),
    )
    # "a Whisper job is running" is work, not idle
    busy = snap.parse_wait_line(lines[-3])  # 01:33:27
    note = busy["notes"]["vimeo-audio"]
    assert "a Whisper job is running" in note
    assert snap.wait_note_idle("vimeo-audio", note, busy) == ("", None)
    assert snap.parse_wait_line(lines[-2]) is None  # an INGESTED line


def test_wo2025_waiting_lines_take_set_aside_hours_out_of_the_vimeo_lane():
    _lines, p = _wo2025("wo2025_vimeo_drip_excerpt.log", "vimeo_drip")
    spans = snap.wait_idle_intervals(p["waits"], p["turns"], p["restarts"], WO2025_NOW)[
        snap.LANE_VIMEO
    ]
    starts = {a: b for a, b, _w in spans}
    # the restart ends the old process's wait
    assert starts[datetime(2026, 12, 15, 8, 49, 58)] == VIMEO_RESTART
    # all 21 set aside until 14:36: the drip's check at 14:48:09 (every 15
    # min from the 11:18:09 line) is when it could work again; its GATED
    # turn came at 14:48:27
    assert starts[datetime(2026, 12, 15, 11, 18, 9)] == datetime(
        2026, 12, 15, 14, 48, 9
    )
    # the 01:48:28 line (back at 10:17) still holds at 08:18
    assert starts[datetime(2026, 12, 16, 1, 48, 28)] == WO2025_NOW
    hours, blocked = snap.hours_with_work(
        start=VIMEO_RESTART,
        end=datetime(2026, 12, 15, 16, 18, 46),
        up_from=VIMEO_RESTART,
        up_to=WO2025_NOW,
        blocked=[],
        work_waiting=True,
        not_workable=[(a, b) for a, b, _w in spans],
    )
    # it could work 10:08-10:11, 14:48-14:52 and 16:07-16:18: 19 minutes
    assert blocked == 0 and round(hours * 60) == 19


def test_wo2025_no_download_prefixes_match_the_drip():
    from scripts import youtube_drip as yd

    assert snap.NO_DOWNLOAD_SKIP_PREFIXES == yd.NO_DOWNLOAD_SKIP_PREFIXES


def test_wo2025_youtube_audio_downloads_and_daily_cap():
    lines, p = _wo2025("wo2025_youtube_audio_excerpt.log", "youtube_drip")
    # a skip before any download gave its slot back (the 2026-12-10 line)
    m = snap.LINE_RE.match(lines[0])
    rest = lines[0][m.end() :]
    assert snap.download_event("youtube_drip", m.group(2), m.group(3), rest) is None
    dl = p["downloads"]
    assert {lane for _t, lane, _i in dl} == {snap.LANE_AUDIO}
    # Dec 15: five "audio INGESTED" and one "audio-req INGESTED". Dec 16:
    # the request, Lenox, Somerset raised twice then skipped on a 403, and
    # Eureka: 6, as state.json's today.audio_downloads says
    assert [sum(1 for t, _l, _i in dl if t.day == d) for d in (15, 16)] == [6, 6]
    caps = snap.cap_used_intervals([t for t, _l, _i in dl], 6, WO2025_SINCE, WO2025_NOW)
    assert caps == [
        (datetime(2026, 12, 15, 1, 1, 37), datetime(2026, 12, 16)),
        (datetime(2026, 12, 16, 2, 0, 6), datetime(2026, 12, 17)),
    ]
    restart = datetime(2026, 12, 15, 10, 47, 38)
    g = snap.capped_grade(
        downloads=[(t, i) for t, _l, i in dl],
        cap=6,
        start=restart,
        end=WO2025_NOW,
        up_from=restart,
        up_to=WO2025_NOW,
        blocked=[],
        not_workable=[],
        cap_intervals=caps,
    )
    # Before WO-2025: 4 items against 6 x 21.3 / 24 = 5.3 expected, 75%,
    # yellow. The cap was used before the restart on Dec 15 and by 02:00
    # on Dec 16, so the lane could work only 00:00-02:00, and it used all 6.
    assert (g["work_done"], g["expected"], g["eff"]) == (6, 6.0, 1.0)
    assert g["work_hours"] == 2.0
    assert g["repeats"] == 2  # Somerset was downloaded three times


def test_wo2025_vimeo_audio_cap_counts_the_slots_used_before_a_restart():
    _lines, p = _wo2025("wo2025_vimeo_drip_excerpt.log", "vimeo_drip")
    dl = [(t, i) for t, lane, i in p["downloads"] if lane == snap.LANE_VIMEO_AUDIO]
    caps = snap.cap_used_intervals([t for t, _ in dl], 6, WO2025_SINCE, WO2025_NOW)
    # 3 before the 10:08 restart (the cap was 3 then), 3 after it: the 6th
    # at 11:18:08. Dec 16's 6th at 01:48:27.
    assert [a for a, _b in caps] == [
        datetime(2026, 12, 15, 11, 18, 8),
        datetime(2026, 12, 16, 1, 48, 27),
    ]
    g = snap.capped_grade(
        downloads=dl,
        cap=6,
        start=VIMEO_RESTART,
        end=WO2025_NOW,
        up_from=VIMEO_RESTART,
        up_to=WO2025_NOW,
        blocked=[],
        not_workable=[],
        cap_intervals=caps,
    )
    # before WO-2025: 9 against 6 x 22 / 24 = 5.5 expected, "164%"
    assert (g["work_done"], g["expected"], g["eff"]) == (9, 9.0, 1.0)


def test_wo2025_cap_from_state_when_the_log_has_fewer_lines():
    # Synthetic: a job running at a restart logs no line, so state.json's
    # count says the cap is used although the log shows only 5. Not yet
    # seen in a real log.
    t = [datetime(2026, 12, 16, h) for h in range(5)]
    caps = snap.cap_used_intervals(
        t, 6, WO2025_SINCE, WO2025_NOW, today="2026-12-16", today_count=6
    )
    assert caps == [(datetime(2026, 12, 16, 4), datetime(2026, 12, 17))]


def test_wo2025_too_few_workable_hours_is_gray_not_red():
    w = _window(work_hours=0.4, left_out_hours=21.0, note="21.0 hours left out.")
    colour, reason, _ = snap.pick_window(full=w, since_restart=None, restarted_at=None)
    assert colour == "gray"
    assert "only 0.4 hours: too few to grade" in reason
    assert reason.endswith("21.0 hours left out.")
    # still red when nothing explains the missing hours
    colour, _r, _ = snap.pick_window(
        full=_window(work_hours=0.4), since_restart=None, restarted_at=None
    )
    assert colour == "red"


# ---- WO-2035: the Vimeo audio lane is graded on its gap, not a cap --------
# Synthetic lines in the shape youtube_drip.py writes since WO-2035 (no live
# drip has run the new code yet); slugs are real Vimeo-queue pages.


def test_wo2035_vimeo_audio_is_not_a_capped_lane():
    assert snap.LANE_VIMEO_AUDIO not in snap.CAPPED_LANES
    assert snap.DEFAULT_VIMEO_AUDIO_PER_DAY is None


def test_wo2035_gap_waiting_note_is_idle_until_the_gap_ends():
    line = (
        "[2026-12-17 05:00:10] waiting  no lane has work -- vimeo: next Vimeo"
        " turn allowed at 2026-12-17 05:04; vimeo-audio: 20 queued, next Vimeo"
        " turn allowed at 2026-12-17 05:04 (at least 5 min apart, longer after a"
        " turn with more requests); checking again every 4 min (next"
        " 2026-12-17 05:04)"
    )
    w = snap.parse_wait_line(line)
    for word in ("vimeo", "vimeo-audio"):
        why, until = snap.wait_note_idle(word, w["notes"][word], w)
        assert why == "gap"
        assert until >= datetime(2026, 12, 17, 5, 5)


def test_wo2035_start_lines_are_parsed_and_graded():
    since = datetime(2026, 12, 17, 0, 0)
    lines = [
        "[2026-12-17 06:00:00] vimeo-audio START    gander-nl-a -- try 1 of 3",
        "[2026-12-17 06:20:00] vimeo-audio INGESTED gander-nl-a -- 300 segments",
        "[2026-12-17 06:25:00] vimeo-audio START    easton-ct-b -- try 1 of 3",
        "[2026-12-17 06:55:00] vimeo-audio FAILED   easton-ct-b -- ffprobe couldn't",
    ]
    out = snap.parse_log(lines, "vimeo_drip", since)
    assert [i for _t, i in out["starts"]] == ["page:gander-nl-a", "page:easton-ct-b"]
    ends = [(t, i) for t, ln, i in out["downloads"] if ln == snap.LANE_VIMEO_AUDIO]
    g = snap.gap_grade(
        starts=out["starts"],
        ends=ends,
        gap=300,
        start=datetime(2026, 12, 17, 6, 0),
        end=datetime(2026, 12, 17, 7, 0),
        up_from=datetime(2026, 12, 17, 6, 0),
        up_to=datetime(2026, 12, 17, 7, 0),
        blocked=[],
        not_workable=[],
        work_waiting=True,
    )
    # busy 06:00-06:20 and 06:25-06:55: 50 of the 60 minutes
    assert g["work_done"] == 2
    assert g["work_hours"] == 1.0
    assert g["eff"] == 0.83


# ---- WO-2046: a lane whose only work is held on purpose is gray -----------
# Shapes from the real state of 2026-12-23 08:09: the Vimeo drip's one
# waiting page was set aside until 2026-12-25 08:08 (`vimeo|<slug>` in its
# deferred_until), and the direct drip's own copy of the tier-3 queue held
# 38 lines (1 parked, 1 fed, 36 for the feed lane) while origin/main held
# one more, a Granicus line re-queued by PR #2325.

WO2046_NOW = datetime(2026, 12, 23, 8, 9, 34)
VIMEO_SLUG = (
    "city-of-new-brunswick-nj-2021-12-29-new-brunswick-city-council-meeting-december"
)
PARKED = "https://hamden.org/boe-meeting-agendas-minutes-2020"
FED = "https://files.example.org/fed-meeting.mp4"
REQUEUED = "https://yazoo.granicus.com/MediaPlayer.php?view_id=1&clip_id=238"
NO_GRADE = {"eff": None, "blocked_hours": 0.0}
RED = (
    "Graded on the last 24 hours. It had work but less than one free hour to do it in."
)


def test_wo2046_vimeo_page_set_aside_is_not_workable():
    back = datetime(2026, 12, 25, 8, 8, 53).timestamp()
    state = {"deferred_until": {f"vimeo|{VIMEO_SLUG}": back}}
    kept = {snap.Q_VIMEO_PAGES: [VIMEO_SLUG]}
    v = snap.vimeo_waiting(kept, state, WO2046_NOW.timestamp())
    assert v == {"workable": 0, "held": 1, "back": back, "robots": 0}
    colour, reason = snap.nothing_now_light(
        "red",
        RED,
        used=NO_GRADE,
        waiting=1,
        workable=v["workable"],
        note=snap.vimeo_wait_sentence(v),
    )
    assert colour == "gray"
    assert reason.startswith("Nothing it can do now.")
    assert "1 set aside after a try, the first back at 2026-12-25 08:08" in reason


def test_wo2046_vimeo_deferral_that_ended_is_workable_and_stays_red():
    # the same page once its set-aside time has passed: real work, so red
    state = {"deferred_until": {f"vimeo|{VIMEO_SLUG}": WO2046_NOW.timestamp() - 60}}
    v = snap.vimeo_waiting(
        {snap.Q_VIMEO_PAGES: [VIMEO_SLUG]}, state, WO2046_NOW.timestamp()
    )
    assert v["workable"] == 1
    assert snap.nothing_now_light(
        "red", RED, used=NO_GRADE, waiting=1, workable=1, note="x"
    ) == ("red", RED)


def test_wo2046_a_graded_lane_keeps_its_grade():
    # an hour or more it could work: the grade stands (WO-2023's rule)
    assert snap.nothing_now_light(
        "red",
        "Working at only 10%.",
        used={"eff": 0.1},
        waiting=1,
        workable=0,
        note="x",
    ) == ("red", "Working at only 10%.")


def _drip_queue():
    lines = [PARKED + "\t\t", FED + "\t\t"]
    lines += [f"https://www.youtube.com/watch?v=AAAAAAAAA{i:02d}" for i in range(36)]
    return lines


def test_wo2046_direct_uses_the_drips_own_count_on_its_own_copy():
    from scripts import youtube_drip as yd

    state = {"fed": [FED], "direct_parked": [PARKED], "deferred_until": {}}
    drip_lines = _drip_queue()
    main_lines = drip_lines + [REQUEUED + "\t\tcity:ms:yazoo-city"]
    view = snap.direct_drip_view(
        drip_lines, main_lines, state, yd.direct_queue_summary, WO2046_NOW.timestamp()
    )
    # the drip's own "nothing waiting" numbers, from its own function
    s = view["summary"]
    assert (s["lines"], s["done"], s["feed_lane"], s["workable"]) == (38, 2, 36, 0)
    assert view["workable"] == 0
    assert view["not_in_copy"] == 1
    note = snap.direct_nothing_sentence(view)
    assert "38 lines, 2 already fed or parked, 36 for the feed lane." in note
    assert "1 line it could take is on origin/main but not in the drip" in note
    colour, reason = snap.nothing_now_light(
        "red", RED, used=NO_GRADE, waiting=1, workable=view["workable"], note=note
    )
    assert colour == "gray" and reason.startswith("Nothing it can do now.")


def test_wo2046_direct_line_in_the_drips_copy_is_workable():
    from scripts import youtube_drip as yd

    state = {"fed": [FED], "direct_parked": [PARKED], "deferred_until": {}}
    lines = _drip_queue() + [REQUEUED + "\t\t"]
    view = snap.direct_drip_view(
        lines, lines, state, yd.direct_queue_summary, WO2046_NOW.timestamp()
    )
    assert view["workable"] == 1 and view["not_in_copy"] == 0


def test_wo2046_direct_view_needs_the_drips_file():
    assert snap.direct_drip_view(None, [], {}, lambda *a, **k: {}, 0.0) is None


# ---- WO-2048: the resting lane (Whisper on this Mac, direct process) -------
# Synthetic: no real run of the lane exists yet. Each line is built in the
# exact shape youtube_drip.py's lane_resting(), _reap_resting() and
# _resting_refresh() write ("resting  %-8s %s   %s" for a job's end); the
# slugs and gov_ids are made up.

WO2048_NOW = datetime(2026, 12, 25, 8, 0, 0)
WO2048_SINCE = WO2048_NOW - timedelta(hours=24)


def _resting_end(ts: str, status: str, slug: str, detail: str) -> str:
    return f"[{ts}] " + "resting  %-8s %s   %s" % (status.upper(), slug, detail)


def _resting_start(ts: str, slug: str, gov: str, n: int) -> str:
    return f"[{ts}] resting  START    {slug} ({gov}) -- try {n} of 2"


def _wo2048_lines() -> list[str]:
    return [
        "[2026-12-24 09:00:00] drip start: lanes=direct,resting spacing=180s"
        " audio/day=3 dry_run=False state=/x/direct_drip code=abcd1234"
        " self-update=on",
        "[2026-12-24 09:00:05] resting  queue rebuilt: 9 page(s) to try; left"
        " out: 2 another lane's host, 1 government covered",
        _resting_start("2026-12-24 09:00:06", "town-a-2026-11-03", "city:ks:a", 1),
        _resting_end("2026-12-24 10:10:00", "ingested", "town-a-2026-11-03", "812"),
        _resting_start("2026-12-24 10:10:01", "town-b-2026-10-01", "city:ks:b", 1),
        _resting_end("2026-12-24 10:40:00", "skipped", "town-b-2026-10-01", "x"),
        _resting_start("2026-12-24 10:40:01", "town-c-2026-09-09", "city:ks:c", 1),
        _resting_end("2026-12-24 11:30:00", "failed", "town-c-2026-09-09", "y"),
        _resting_start("2026-12-24 11:30:01", "town-d-2026-08-08", "city:ks:d", 1),
        # this job raised: no outcome line, only the strike, and its slot
        # was still used
        "[2026-12-24 12:00:00] item failure 1/3 (resting job raised)"
        " resting|town-d-2026-08-08: RuntimeError: boom",
        _resting_start("2026-12-24 12:00:01", "town-e-2026-07-07", "city:ks:e", 1),
        _resting_end("2026-12-24 13:00:00", "ingested", "town-e-2026-07-07", "z"),
        _resting_start("2026-12-24 13:00:01", "town-f-2026-06-06", "city:ks:f", 1),
        "[2026-12-24 13:05:00] waiting  no lane has work -- direct: nothing"
        " waiting; resting: 3 queued, a Whisper job is running; checking"
        " again every 15 min (next 2026-12-24 13:20)",
        _resting_end("2026-12-24 14:00:00", "ingested", "town-f-2026-06-06", "z"),
        "[2026-12-24 14:00:05] waiting  no lane has work -- direct: nothing"
        " waiting; resting: 3 queued, daily cap of 6 used (resets at midnight);"
        " checking again every 15 min (next 2026-12-24 14:15)",
    ]


def test_wo2048_default_cap_matches_the_drip():
    from scripts import youtube_drip as yd

    assert snap.DEFAULT_RESTING_PER_DAY == yd.RESTING_PER_DAY


def test_wo2048_resting_lane_is_a_capped_wait_lane():
    assert snap.LANE_RESTING in snap.CAPPED_LANES
    assert snap.WAIT_LANES["resting"] == snap.LANE_RESTING
    assert snap.QUEUE_LANE[snap.Q_RESTING_LOCAL] == snap.LANE_RESTING
    # a direct block pauses the whole direct process, this lane too
    assert snap.BLOCK_ALSO[("direct_drip", "blocked_until")] == snap.LANE_RESTING


def test_wo2048_resting_lines_are_turns_slots_and_waits():
    p = snap.parse_log(_wo2048_lines(), "direct_drip", WO2048_SINCE)
    turns = [t for t in p["turns"] if t[1] == snap.LANE_RESTING]
    assert [(t[3], t[4]) for t in turns] == [
        ("done", "page:town-a-2026-11-03"),
        ("skipped", "page:town-b-2026-10-01"),
        ("failed", "page:town-c-2026-09-09"),
        ("done", "page:town-e-2026-07-07"),
        ("done", "page:town-f-2026-06-06"),
    ]
    # every START used one of the day's slots, the job that raised too
    dl = [(t, i) for t, lane, i in p["downloads"] if lane == snap.LANE_RESTING]
    assert len(dl) == 6
    assert dl[3] == (datetime(2026, 12, 24, 11, 30, 1), "page:town-d-2026-08-08")
    assert p["start_lanes"] == [
        (datetime(2026, 12, 24, 9, 0, 0), ["direct", "resting"])
    ]
    # the queue-rebuilt line is not a turn
    assert not any("queue" in t[4] for t in turns)

    busy, capped = p["waits"]
    assert snap.wait_note_idle("resting", busy["notes"]["resting"], busy) == ("", None)
    assert snap.wait_note_idle("resting", capped["notes"]["resting"], capped) == (
        "cap",
        datetime(2026, 12, 25, 0, 0, 5),
    )


def test_wo2048_resting_waiting_notes():
    def note(text: str):
        w = snap.parse_wait_line(
            "[2026-12-24 15:00:00] waiting  no lane has work -- resting:"
            f" {text}; checking again every 15 min (next 2026-12-24 15:15)"
        )
        return snap.wait_note_idle("resting", w["notes"]["resting"], w)

    assert note("queue empty") == ("empty", None)
    assert note("4 queued, all set aside") == ("empty", None)
    # a failed read of the Archive is not "nothing to do"
    assert note(
        "the Archive's resting list could not be read (tried again in 15 min)"
    ) == ("", None)


def test_wo2048_resting_lane_graded_on_its_daily_cap():
    p = snap.parse_log(_wo2048_lines(), "direct_drip", WO2048_SINCE)
    dl = [(t, i) for t, lane, i in p["downloads"] if lane == snap.LANE_RESTING]
    caps = snap.cap_used_intervals([t for t, _ in dl], 6, WO2048_SINCE, WO2048_NOW)
    # the 6th START, at 13:00:01, used the last slot until midnight
    assert caps == [(datetime(2026, 12, 24, 13, 0, 1), datetime(2026, 12, 25))]
    start = datetime(2026, 12, 24, 9, 0, 0)
    g = snap.capped_grade(
        downloads=dl,
        cap=6,
        start=start,
        end=WO2048_NOW,
        up_from=start,
        up_to=WO2048_NOW,
        blocked=[],
        not_workable=[],
        cap_intervals=caps,
    )
    # Dec 24: all 6 slots used. Dec 25: 8 hours it could work, 6 x 8 / 24
    # = 2 expected, none started yet: 6 of 8 expected
    assert (g["work_done"], g["expected"], g["eff"]) == (6, 8.0, 0.75)
    assert g["repeats"] == 0


def test_wo2048_resting_per_day_comes_from_the_process_line():
    lanes, s = snap.parse_process_line(
        "Thu Dec 24 09:00:00 2026 python -u scripts/youtube_drip.py run"
        " --lanes direct,resting --resting-per-day 4"
    )
    assert lanes == ["direct", "resting"]
    assert s["resting_per_day"] == 4.0
    _, s = snap.parse_process_line(
        "Thu Dec 24 09:00:00 2026 python scripts/youtube_drip.py --lanes direct"
    )
    assert s["resting_per_day"] is None


def test_wo2048_resting_lane_off_unless_the_direct_drip_runs_it():
    started = datetime(2026, 12, 24, 9, 0)
    assert snap.resting_lane_on({"direct": {}, "resting": {}}, [])
    # the direct drip runs without it: off, whatever an old start line says
    assert not snap.resting_lane_on({"direct": {}}, [(started, ["direct", "resting"])])
    # the direct drip stopped: its last start line says
    assert snap.resting_lane_on({}, [(started, ["direct", "resting"])])
    assert not snap.resting_lane_on({}, [(started, ["direct"])])
    assert not snap.resting_lane_on({}, [])


def test_wo2048_a_queued_resting_page_is_counted_in_one_queue_only():
    ident = snap.page_identity("town-g-2026-05-05")
    members = [
        (snap.Q_RESTING, ident, "town-g-2026-05-05"),
        (snap.Q_RESTING_LOCAL, ident, "town-g-2026-05-05"),
        (snap.Q_RESTING, snap.page_identity("town-h"), "town-h"),
    ]
    out = snap.assign_once(members)
    assert out["queues"][snap.Q_RESTING_LOCAL] == 1
    assert out["queues"][snap.Q_RESTING] == 1
    order = snap.PRECEDENCE
    assert order.index(snap.Q_RESTING_LOCAL) < order.index(snap.Q_RESTING)


def test_wo2052_a_slot_given_back_is_not_counted():
    """WO-2052: Tucson AZ's START and SKIPPED lines and Fort Myers Beach
    FL's START line are real lines of 2026-12-24 from
    ~/.rtr/direct_drip/drip.log. Synthetic: the SLOT-BACK line (the shape
    youtube_drip._reap_resting() now writes after such a skip) and Fort
    Myers Beach's "ingested" end (it really ended on an ffprobe skip)."""
    lines = [
        "[2026-12-24 11:10:39] drip start: lanes=direct,resting spacing=180s"
        " audio/day=3 dry_run=False state=/x/direct_drip code=a340fee9"
        " self-update=on",
        _resting_start(
            "2026-12-24 11:15:19",
            "tucson-az-2026-08-05-regular-meeting",
            "us:place:0477000",
            1,
        ),
        _resting_end(
            "2026-12-24 11:18:35",
            "skipped",
            "tucson-az-2026-08-05-regular-meeting",
            "no usable audio/video source on re-resolve",
        ),
        "[2026-12-24 11:18:35] resting  SLOT-BACK"
        " tucson-az-2026-08-05-regular-meeting   Whisper did not run",
        _resting_start(
            "2026-12-24 11:18:35",
            "town-of-fort-myers-beach-fl-2020-01-21-town-council-regular-meeting",
            "us:place:1224150",
            1,
        ),
        _resting_end(
            "2026-12-24 11:21:50",
            "ingested",
            "town-of-fort-myers-beach-fl-2020-01-21-town-council-regular-meeting",
            "599 segments",
        ),
    ]
    p = snap.parse_log(lines, "direct_drip", WO2048_SINCE)
    dl = [i for _, lane, i in p["downloads"] if lane == snap.LANE_RESTING]
    assert dl == [
        "page:town-of-fort-myers-beach-fl-2020-01-21-town-council-regular-meeting"
    ]
    turns = [t for t in p["turns"] if t[1] == snap.LANE_RESTING]
    assert [t[3] for t in turns] == ["skipped", "done"]


def test_wo2057_the_oldest_process_keeps_its_lanes():
    # Real lines from 2026-12-27: the YouTube drip (started Dec 23,
    # --audio-per-day 6), and a later process naming youtube_drip.py with
    # no --lanes, which reads as the default lanes with no flags.
    drip = (
        "Wed Dec 23 09:52:11 2026     /usr/local/Cellar/python@3.12/3.12.14/"
        "Frameworks/Python.framework/Versions/3.12/Resources/Python.app/"
        "Contents/MacOS/Python -u scripts/youtube_drip.py --lanes "
        "captions,feed,audio,leads --audio-per-day 6"
    )
    child = "Sun Dec 27 08:07:02 2026     .venv/bin/python scripts/youtube_drip.py"
    for lines in ([drip, child], [child, drip]):
        got = snap.pick_processes(lines)
        assert got["audio"]["audio_per_day"] == 6.0
        assert got["audio"]["started"] == "2026-12-23 09:52"
        assert got["leads"]["audio_per_day"] == 6.0


def test_wo2057_leads_left_skips_governments_already_passed():
    # The lane takes one channel per government. On 2026-12-28 all 494
    # unchecked channels were for governments already passed, so the lane
    # had nothing to do while the dashboard counted 494.
    rows = [
        {"channel_url": "https://www.youtube.com/@a", "gov_id": "us:place:1"},
        {"channel_url": "https://www.youtube.com/@b", "gov_id": "us:place:1"},
        {"channel_url": "https://www.youtube.com/@c", "gov_id": "us:place:2"},
        {"channel_url": "https://www.youtube.com/@d", "gov_id": ""},
    ]
    progress = {
        "done_urls": ["https://www.youtube.com/@a"],
        "passed_govs": ["us:place:1"],
    }
    assert snap.leads_waiting(rows, progress) == 2  # @c and @d
    assert snap.leads_waiting(rows, {}) == 4

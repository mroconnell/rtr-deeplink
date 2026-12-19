"""WO-2045: in the drip's two Vimeo lanes, a headless-browser challenge is a
strike on that one video, not a Vimeo-wide block.

Ryan approved this on 2026-12-19 after a count of the Vimeo drip's stdout
logs: of 52 Vimeo videos tried from 2026-12-14 to 12-19, 31 got through
every time, 18 were challenged on every try and 3 were mixed, all from the
same Mac at the same pacing. WO-2035's "challenged on 2 pages in a row =
block" rule therefore kept the lane asleep once the queue held mostly
always-challenged videos.

The slugs, video ids and gov_ids below are real (the Vimeo drip's
state.json, read on 2026-12-19). Which of them were challenged comes from
the same logs (Gander NL, Easton CT, Columbia Twp MI, Pierce County WA and
Western Springs IL were challenged on every try). The process_one() results
and the request lists are synthetic, in process_one()'s and
record_vimeo_requests()'s own shapes; the "passed, then challenged" order
of test_a_challenge_on_a_video_that_passed_before_is_a_block is synthetic
too (no such Rockland ME sequence was seen). Every test runs the lanes
through tick(), as WO-2026 asks."""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import drip_dashboard_snapshot as snap  # noqa: E402
from scripts import drip_diagnose as dx  # noqa: E402
from scripts import youtube_drip as yd  # noqa: E402
from tests.test_youtube_drip_wo2035 import (  # noqa: E402
    CHALLENGED,
    WORKED,
    _ok,
    _setup,
    _skip,
    _ticks,
)

DAY = 24 * 3600.0
GAP = 300.0


def _item(slug, video, gov):
    return {
        "slug": slug,
        "platform": "vimeo",
        "external_id": f"vimeo:{video.split('?')[0]}",
        "source_url_normalized": f"https://vimeo.com/{video.split('?')[0]}",
        "video_url": f"https://player.vimeo.com/video/{video}",
        "video_format": "vimeo",
        "gov_id": gov,
    }


GANDER = _item(
    "gander-nl-2020-05-22-special-meeting-of-council-1", "421632159", "ca:csd:1006009"
)
EASTON = _item(
    "easton-ct-2022-04-09-april-7th-2022-affordable-housing-committee",
    "697711522?h=afbcc0c15d",
    "us:cousub:0912023890",
)
COLUMBIA = _item(
    "columbia-township-2021-11-15-november-15-2021",
    "646255429",
    "us:cousub:2607517400",
)
PIERCE = _item(
    "pierce-county-wa-2022-05-06-sshap-executive-board-meeting-may-6-2022",
    "707985726",
    "us:county:53053",
)
WESTERN_SPRINGS = _item(
    "western-springs-il-2024-11-11-november-11-2024", "1029046024", "us:place:1780242"
)
ROCKLAND = _item(
    "rockland-me-2024-12-09-2024-12-09-city-council-meeting",
    "1037615779",
    "us:place:2363590",
)


def _no_media(slug):
    from scripts import transcribe_backlog_locally as tbl

    return _skip(slug, tbl.VIMEO_NO_MEDIA_URL_REASON)


def _challenged_jobs(results, *items, times=1):
    for it in items:
        results[it["slug"]] = [(_no_media(it["slug"]), CHALLENGED)] * times


def _no_block(d):
    assert d["vimeo_blocked_until"] == 0.0
    assert d["vimeo_block_level"] == 0
    assert "vimeo_blocks" not in d["today"]


# ---- the Whisper lane -------------------------------------------------------


def test_a_challenge_is_a_strike_on_that_video_not_a_block(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [dict(GANDER), dict(EASTON)]
    _challenged_jobs(results, GANDER, EASTON)
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + GAP, t0 + GAP + 5])
    # WO-2035 slept 15 minutes after the second challenge in a row.
    assert calls == [GANDER["slug"], EASTON["slug"]]
    assert all(s < 900 for s in sleeps)
    _no_block(d)
    today = yd.date.fromtimestamp(t0).isoformat()
    for it in (GANDER, EASTON):
        key = f"vimeo-audio|{it['slug']}"
        assert d["vimeo_challenge_days"][it["slug"]] == [today]
        assert d["deferred_until"][key] >= t0 + yd.VIMEO_RETRY_MIN_SECONDS
        assert key not in d.get("strikes", {})  # not one of its 3 tries
    assert d["vimeo_audio_done"] == {}
    assert len(d["vimeo_audio_queue"]) == 2
    assert d["today"]["vimeo_audio_challenged"] == 2


def test_after_a_challenge_the_lane_moves_on_after_the_normal_gap(
    tmp_path, monkeypatch
):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [dict(COLUMBIA), dict(ROCKLAND)]
    _challenged_jobs(results, COLUMBIA)
    results[ROCKLAND["slug"]] = [(_ok(ROCKLAND["slug"]), WORKED)]
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + GAP - 1, t0 + GAP, t0 + GAP + 5])
    # 3 requests at 100 s each is the same 5 minutes as the gap.
    assert calls == [COLUMBIA["slug"], ROCKLAND["slug"]]
    assert d["vimeo_audio_last_start_at"] == t0 + GAP
    assert d["vimeo_audio_done"] == {ROCKLAND["slug"]: "ingested"}
    _no_block(d)


def test_challenges_on_three_different_days_set_the_page_aside(
    tmp_path, monkeypatch, caplog
):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [dict(PIERCE)]
    _challenged_jobs(results, PIERCE, times=3)
    t0 = clock.now
    times = []
    for day in range(3):
        start = t0 + day * (DAY + 60)
        times += [start, start + 5]
    with caplog.at_level(logging.INFO, logger="youtube_drip"):
        _ticks(drip, clock, tmp_path, times)
    assert calls == [PIERCE["slug"]] * 3
    assert len(d["vimeo_challenge_days"][PIERCE["slug"]]) == 3
    # Set aside for good, the way a final Whisper result leaves the queue.
    assert d["vimeo_audio_done"] == {PIERCE["slug"]: yd.VIMEO_SET_ASIDE_CHALLENGED}
    assert d["vimeo_audio_queue"] == []
    assert d["vimeo_done"][PIERCE["slug"]] == "needs_audio"
    assert f"vimeo-audio|{PIERCE['slug']}" not in d.get("strikes", {})
    _no_block(d)
    lines = [r.getMessage() for r in caplog.records]
    assert sum("vimeo-audio CHALLENGED" in ln for ln in lines) == 2
    aside = [ln for ln in lines if ln.startswith("vimeo-audio SET-ASIDE")]
    assert len(aside) == 1
    assert PIERCE["slug"] in aside[0] and "3 different days" in aside[0]
    # Every start was "try 1 of 3": the challenges used none of its tries.
    starts = [ln for ln in lines if ln.startswith("vimeo-audio START")]
    assert all("try 1 of 3" in ln for ln in starts)


def test_challenges_on_the_same_day_count_once(tmp_path, monkeypatch):
    drip, clock, _c, _r, _f = _setup(tmp_path, monkeypatch, coverage={})
    slug = WESTERN_SPRINGS["slug"]
    assert drip._vimeo_challenge_strike(slug) == (1, False)
    clock.now += 3600
    assert drip._vimeo_challenge_strike(slug) == (1, False)
    clock.now += DAY
    assert drip._vimeo_challenge_strike(slug) == (2, False)
    clock.now += DAY
    assert drip._vimeo_challenge_strike(slug) == (3, True)


def test_a_challenge_does_not_use_one_of_the_three_tries(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    key = f"vimeo-audio|{EASTON['slug']}"
    d["vimeo_audio_queue"] = [dict(EASTON)]
    d["strikes"] = {key: 2}  # two ffprobe failures already
    _challenged_jobs(results, EASTON)
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 5])
    assert d["strikes"][key] == 2
    assert EASTON["slug"] not in d["vimeo_audio_done"]


def test_a_challenge_on_a_video_that_passed_before_is_a_block(tmp_path, monkeypatch):
    from scripts import transcribe_backlog_locally as tbl

    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [dict(ROCKLAND)]
    ffprobe = _skip(ROCKLAND["slug"], "ffprobe couldn't read the media")
    results[ROCKLAND["slug"]] = [
        (ffprobe, WORKED),
        (_skip(ROCKLAND["slug"], tbl.VIMEO_NO_MEDIA_URL_REASON), CHALLENGED),
    ]
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + DAY + 60, t0 + DAY + 65])
    assert d["vimeo_headless_passed"] == ["1037615779"]
    assert sleeps[3] == 900.0  # the ladder's first step
    assert d["vimeo_block_level"] == 1
    # Vimeo's fault, not the page's: no challenge day, no new strike.
    assert ROCKLAND["slug"] not in d["vimeo_challenge_days"]
    assert d["strikes"][f"vimeo-audio|{ROCKLAND['slug']}"] == 1
    assert [p["slug"] for p in d["vimeo_audio_queue"]] == [ROCKLAND["slug"]]


def test_three_fresh_challenges_within_an_hour_are_a_block(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [dict(GANDER), dict(EASTON), dict(COLUMBIA)]
    _challenged_jobs(results, GANDER, EASTON, COLUMBIA)
    t0 = clock.now
    times = [t0, t0 + 5, t0 + GAP, t0 + GAP + 5, t0 + 2 * GAP, t0 + 2 * GAP + 5]
    sleeps = _ticks(drip, clock, tmp_path, times)
    assert len(calls) == 3
    assert sleeps[5] == 900.0
    assert d["vimeo_block_level"] == 1
    assert COLUMBIA["slug"] not in d["vimeo_challenge_days"]  # the block's page
    assert d["vimeo_fresh_challenges"] == []


def test_known_or_spread_out_challenges_are_not_a_block(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    # Easton was challenged before: it says nothing new about Vimeo, and it
    # breaks the run of never-challenged videos.
    d["vimeo_challenge_days"] = {EASTON["slug"]: ["2026-12-15"]}
    d["vimeo_audio_queue"] = [dict(GANDER), dict(EASTON), dict(COLUMBIA), dict(PIERCE)]
    _challenged_jobs(results, GANDER, EASTON, COLUMBIA, PIERCE)
    t0 = clock.now
    times = [t0 + i * GAP + s for i in range(3) for s in (0, 5)]
    # Pierce comes more than an hour after Gander's challenge.
    times += [t0 + 3700, t0 + 3705]
    sleeps = _ticks(drip, clock, tmp_path, times)
    assert len(calls) == 4
    assert all(s < 900 for s in sleeps)
    _no_block(d)
    assert len(d["vimeo_challenge_days"]) == 4


# ---- the captions lane ------------------------------------------------------


def _gated_both(page):
    return (
        "needs_audio",
        "human check on both the plain fetch and the headless browser, no"
        " captions read: headless route: player page returned a challenge",
        CHALLENGED,
    )


def test_caption_lane_challenge_is_a_strike_and_defers_the_whisper_try(
    tmp_path, monkeypatch
):
    drip, clock, calls, results, _f = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=[dict(GANDER), dict(EASTON)],
        captions=_gated_both,
    )
    d = drip.state.data
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + GAP])
    assert all(s < 900 for s in sleeps)
    _no_block(d)
    for it in (GANDER, EASTON):
        assert d["vimeo_done"][it["slug"]] == "needs_audio"
        assert len(d["vimeo_challenge_days"][it["slug"]]) == 1
        assert drip.state.is_deferred(f"vimeo-audio|{it['slug']}")
    # Queued for Whisper, but not tried today.
    assert [p["slug"] for p in d["vimeo_audio_queue"]] == [
        GANDER["slug"],
        EASTON["slug"],
    ]
    assert calls == []


def test_caption_lane_sets_aside_a_page_challenged_on_three_days(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=[dict(WESTERN_SPRINGS)],
        captions=_gated_both,
    )
    d = drip.state.data
    d["vimeo_challenge_days"] = {WESTERN_SPRINGS["slug"]: ["2026-12-14", "2026-12-15"]}
    _ticks(drip, clock, tmp_path, [clock.now])
    assert d["vimeo_audio_done"] == {
        WESTERN_SPRINGS["slug"]: yd.VIMEO_SET_ASIDE_CHALLENGED
    }
    assert d["vimeo_audio_queue"] == []
    _no_block(d)


def test_caption_lane_challenge_on_a_passed_video_is_a_block(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=[dict(ROCKLAND)],
        captions=_gated_both,
    )
    d = drip.state.data
    d["vimeo_headless_passed"] = ["1037615779"]
    sleeps = _ticks(drip, clock, tmp_path, [clock.now])
    assert sleeps == [900.0]
    assert d["vimeo_block_level"] == 1
    assert ROCKLAND["slug"] not in d["vimeo_done"]  # tried again after the block


def test_old_streak_key_is_dropped_at_start(tmp_path, monkeypatch):
    drip, clock, _c, _r, _f = _setup(tmp_path, monkeypatch, coverage={})
    drip.state.data["vimeo_headless_challenge_streak"] = 6
    _ticks(drip, clock, tmp_path, [clock.now])
    assert "vimeo_headless_challenge_streak" not in drip.state.data


# ---- the dashboard and the diagnosis ---------------------------------------


def test_dashboard_constant_matches_the_drip():
    assert snap.VIMEO_SET_ASIDE_CHALLENGED == yd.VIMEO_SET_ASIDE_CHALLENGED


def test_dashboard_reads_a_challenge_as_a_try_not_a_block():
    from datetime import datetime

    g, p = GANDER["slug"], PIERCE["slug"]
    lines = [
        f"[2026-12-19 10:00:00] vimeo-audio START    {g} -- try 1 of 3",
        f"[2026-12-19 10:00:05] vimeo-audio CHALLENGED {g} -- Vimeo challenged the"
        " headless browser on this video (challenged on 1 of 3 days; next try"
        " after 2026-12-20 10:00); not counted against its 3 tries",
        f"[2026-12-19 10:05:00] vimeo-audio START    {p} -- try 1 of 3",
        f"[2026-12-19 10:05:05] vimeo-audio SET-ASIDE {p} -- Vimeo challenged the"
        " headless browser on this video on 3 different days (2026-12-14,"
        " 2026-12-15, 2026-12-19); set aside for good",
    ]
    out = snap.parse_log(lines, "vimeo_drip", datetime(2026, 12, 19, 0, 0))
    assert out["blocks"] == []
    outcomes = {(t[3], t[4]) for t in out["turns"]}
    assert ("", "page:" + g) in outcomes
    assert ("failed", "page:" + p) in outcomes


def test_diagnosis_reports_set_aside_pages_apart():
    queues = [{"queue": snap.Q_VIMEO_AUDIO, "set_aside_challenged": 6}]
    findings = []
    dx.check_vimeo_set_aside_challenged(queues, findings)
    assert len(findings) == 1
    f = findings[0]
    assert f["lane"] == snap.LANE_VIMEO_AUDIO
    assert f["evidence"]["numbers"] == {"set_aside_challenged": 6}
    assert "not blocked" in f["suggested_action"]
    dx.check_vimeo_set_aside_challenged(
        [{"queue": snap.Q_VIMEO_AUDIO, "set_aside_challenged": 0}], findings
    )
    assert len(findings) == 1

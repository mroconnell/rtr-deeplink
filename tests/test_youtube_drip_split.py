"""WO-1990: one YouTube gate, independent lanes and processes.

Synthetic: no network, no YouTube, no Whisper. The failing-lane case is a
real one (drip.log 2026-10-14: 174 HTTP 500s from the direct lane's backlog
count, each pausing every lane for five minutes)."""

import asyncio
import json
import time

import pytest

import scripts.feed_tier3_auto_transcription as feed_mod
import scripts.transcribe_backlog_locally as tbl
import scripts.youtube_drip as yd
import scripts.youtube_leads_fetch as leads


def _drip(tmp_path, lanes=("captions", "feed", "audio", "leads"), spacing=0.0):
    state = yd.State(tmp_path / "state.json")
    drip = yd.Drip(
        state,
        dry_run=False,
        lanes=lanes,
        audio_per_day=3,
        spacing=spacing,
        model_size=None,
        cpu_threads=None,
        jitter=0.0,
    )
    drip._audio_coverage = (time.time(), {}, {})  # WO-2037: no Archive here
    return drip


def _lane(calls, name, result=(False, None), error=None):
    async def lane(session):
        calls.append(name)
        if error:
            raise error
        return result

    return lane


def test_a_failing_lane_does_not_stop_the_lanes_after_it(tmp_path, monkeypatch):
    drip = _drip(tmp_path)
    calls = []
    monkeypatch.setattr(drip, "lane_captions", _lane(calls, "captions"))
    monkeypatch.setattr(
        drip, "lane_feed", _lane(calls, "feed", error=ConnectionError("500"))
    )
    monkeypatch.setattr(drip, "lane_audio", _lane(calls, "audio"))
    monkeypatch.setattr(drip, "lane_leads", _lane(calls, "leads", (True, None)))
    assert asyncio.run(drip.tick(None, tmp_path / "daily.csv")) == 0.0
    assert calls == ["captions", "feed", "audio", "leads"]


def test_a_failure_with_nothing_else_to_do_is_still_an_outage(tmp_path, monkeypatch):
    drip = _drip(tmp_path, lanes=("captions",))
    monkeypatch.setattr(
        drip, "lane_captions", _lane([], "captions", error=ConnectionError("down"))
    )
    with pytest.raises(ConnectionError):
        asyncio.run(drip.tick(None, tmp_path / "daily.csv"))


def test_audio_turn_ends_at_the_download_and_whisper_runs_behind(tmp_path, monkeypatch):
    drip = _drip(tmp_path)
    drip.state.data["audio_queue"] = [{"slug": "a"}, {"slug": "b"}]
    monkeypatch.setattr(drip, "_audio_requests", _async([]))
    monkeypatch.setattr(drip, "_get_engine", lambda: None)

    async def scenario():
        whisper_done = asyncio.Event()

        async def fake_process_one(session, engine, page, **kw):
            kw["on_youtube_downloaded"]()
            await whisper_done.wait()
            return {"status": "ingested", "detail": "ok"}

        monkeypatch.setattr(tbl, "process_one", fake_process_one)
        assert await drip.lane_audio(None) == (True, None)
        assert drip.state.data["audio_done"] == {}  # still transcribing
        # The next turn is free for other lanes, with no second audio job.
        assert await drip.lane_audio(None) == (False, None)
        assert drip.state.data["today"]["audio_downloads"] == 1
        whisper_done.set()
        await drip.drain()

    asyncio.run(scenario())
    assert drip.state.data["audio_done"] == {"a": "ingested"}
    assert [p["slug"] for p in drip.state.data["audio_queue"]] == ["b"]


def test_a_blocked_download_still_pauses_the_drip(tmp_path, monkeypatch):
    drip = _drip(tmp_path)
    drip.state.data["audio_queue"] = [{"slug": "a"}]
    monkeypatch.setattr(drip, "_audio_requests", _async([]))
    monkeypatch.setattr(drip, "_get_engine", lambda: None)

    async def blocked(session, engine, page, **kw):
        kw["on_youtube_downloaded"]()
        return {"status": "skipped", "detail": "Sign in to confirm you're not a bot"}

    monkeypatch.setattr(tbl, "process_one", blocked)

    async def scenario():
        touched, override = await drip.lane_audio(None)
        await asyncio.sleep(0)
        return touched, override or drip._reap_audio()

    touched, override = asyncio.run(scenario())
    assert touched and override == yd.BLOCK_SLEEPS_SECONDS[0]
    assert drip.state.data["audio_done"] == {}


def test_a_skip_before_any_download_does_not_use_a_daily_slot(tmp_path, monkeypatch):
    """WO-1992. Real shape: 2026-12-10 audio skips such as Somerset, Lenox
    Township, Pittsfield and Clinton Township ("no usable audio/video source
    on re-resolve") each used one of the 3 daily downloads."""
    drip = _drip(tmp_path)
    drip.state.data["audio_queue"] = [{"slug": "a"}]
    monkeypatch.setattr(drip, "_audio_requests", _async([]))
    monkeypatch.setattr(drip, "_get_engine", lambda: None)

    async def skipped(session, engine, page, **kw):
        kw["on_youtube_downloaded"]()
        return {
            "status": "skipped",
            "detail": "no usable audio/video source on re-resolve",
        }

    monkeypatch.setattr(tbl, "process_one", skipped)

    async def scenario():
        await drip.lane_audio(None)
        await asyncio.sleep(0)
        drip._reap_audio()

    asyncio.run(scenario())
    assert drip.state.data["audio_done"] == {"a": "skipped"}
    assert drip.state.data["today"]["audio_downloads"] == 0


def test_a_skip_after_the_download_still_uses_the_slot(tmp_path, monkeypatch):
    drip = _drip(tmp_path)
    drip.state.data["audio_queue"] = [{"slug": "a"}]
    monkeypatch.setattr(drip, "_audio_requests", _async([]))
    monkeypatch.setattr(drip, "_get_engine", lambda: None)

    async def skipped(session, engine, page, **kw):
        kw["on_youtube_downloaded"]()
        return {
            "status": "skipped",
            "detail": "transcription produced no usable segments",
        }

    monkeypatch.setattr(tbl, "process_one", skipped)

    async def scenario():
        await drip.lane_audio(None)
        await asyncio.sleep(0)
        drip._reap_audio()

    asyncio.run(scenario())
    assert drip.state.data["today"]["audio_downloads"] == 1


def test_the_audio_lane_lets_a_page_fall_back_to_its_own_youtube_video(
    tmp_path, monkeypatch
):
    drip = _drip(tmp_path)
    drip.state.data["audio_queue"] = [{"slug": "a"}]
    monkeypatch.setattr(drip, "_audio_requests", _async([]))
    monkeypatch.setattr(drip, "_get_engine", lambda: None)
    seen = {}

    async def fake(session, engine, page, **kw):
        seen.update(kw)
        kw["on_youtube_downloaded"]()
        return {"status": "ingested", "detail": "ok"}

    monkeypatch.setattr(tbl, "process_one", fake)

    async def scenario():
        await drip.lane_audio(None)
        await drip.drain()

    asyncio.run(scenario())
    assert seen["allow_youtube_fallback"] is True


def _async(value):
    async def f(*a, **k):
        return value

    return f


@pytest.mark.parametrize("kind,expected_waits", [("single_video", 1), ("channel", 0)])
def test_each_youtube_fetch_of_a_lead_gets_its_own_turn(
    monkeypatch, kind, expected_waits
):
    events = []

    def fake_dump(url, playlist_end=12):
        events.append("fetch")
        if kind == "single_video" and len(events) == 1:
            return (
                {"id": "x", "title": "Ribbon cutting", "channel_id": "UC1"},
                None,
            )
        return None, "DEAD"

    monkeypatch.setattr(leads, "yt_dump", fake_dump)
    monkeypatch.setattr(leads, "is_linked_from_gov_site", lambda *a, **k: False)
    monkeypatch.setattr(leads, "pick_best_meeting", lambda *a, **k: None)
    monkeypatch.setattr(
        leads,
        "assess_identity",
        lambda **k: type("I", (), {"tier": "medium", "reason": "r"})(),
    )
    # WO-2063: a channel address filed as a single video is read as a channel.
    url = "https://www.youtube.com/" + (
        "watch?v=dQw4w9WgXcQ" if kind == "single_video" else "@x"
    )
    row = {"channel_url": url, "kind": kind, "gov_id": ""}
    leads.process_row(row, before_next_fetch=lambda: events.append("wait"))
    assert events.count("wait") == expected_waits
    if expected_waits:
        assert events == ["fetch", "wait", "fetch"]


@pytest.mark.parametrize(
    "lanes,ok",
    [
        ("captions,feed,audio,leads", True),
        ("direct", True),
        ("vimeo,feed", True),
        ("captions,feed,direct", False),
        ("captions,vimeo", False),
    ],
)
def test_only_the_youtube_process_shares_the_gate(lanes, ok):
    if ok:
        yd.check_lane_mix(tuple(lanes.split(",")))
    else:
        with pytest.raises(SystemExit):
            yd.check_lane_mix(tuple(lanes.split(",")))


def test_direct_hands_a_youtube_line_to_the_youtube_drip(tmp_path, monkeypatch):
    queue = tmp_path / "queue.txt"
    line = "https://x.portal.civicclerk.com/event/1/media\t\tus-x"
    queue.write_text(line + "\n")
    monkeypatch.setattr(yd, "QUEUE_FILE", queue)
    monkeypatch.setattr(yd, "NEEDS_YOUTUBE_HANDOFF", tmp_path / "needs.txt")
    monkeypatch.setattr(yd, "_classify_queue_url", lambda u: (False, "civicclerk"))
    monkeypatch.setattr(yd.youtube_fetch_guard, "REFUSED", [])
    drip = _drip(tmp_path, lanes=("direct",))
    monkeypatch.setattr(drip, "_direct_backlog_count", _async(0))

    async def push(*a, **k):
        yd.youtube_fetch_guard.REFUSED.append("www.youtube.com")
        return "[SKIP] no video"

    monkeypatch.setattr(feed_mod, "_push_if_has_video", push)
    assert asyncio.run(drip.lane_direct(None)) == (True, None)
    url = line.split("\t")[0]
    assert url not in drip.state.data["fed"]  # advance must not drop it
    assert url in drip.state.data["direct_parked"]
    assert [h[1] for h in yd.needs_youtube_lines()] == [url]


@pytest.mark.parametrize(
    "lanes,expected",
    [
        (("feed",), "https://www.youtube.com/watch?v=ax-OzF0VRk4"),
        (("vimeo", "feed"), "https://vimeo.com/1212025580"),
    ],
)
def test_the_feed_lane_stays_in_its_own_process(tmp_path, monkeypatch, lanes, expected):
    queue = tmp_path / "queue.txt"
    queue.write_text(
        "https://vimeo.com/1212025580\nhttps://www.youtube.com/watch?v=ax-OzF0VRk4\n"
    )
    monkeypatch.setattr(yd, "QUEUE_FILE", queue)
    monkeypatch.setattr(yd, "NEEDS_YOUTUBE_HANDOFF", tmp_path / "none.txt")
    drip = _drip(tmp_path, lanes=lanes)
    seen = []

    async def push(session, url, *a, **k):
        seen.append(url)
        return "[SKIP] x"

    monkeypatch.setattr(feed_mod, "_push_if_has_video", push)
    asyncio.run(drip.lane_feed(None))
    assert seen == [expected]


def test_new_processes_start_from_what_was_already_done(tmp_path, monkeypatch):
    main, direct = tmp_path / "yt", tmp_path / "direct"
    main.mkdir()
    direct.mkdir()
    (main / "state.json").write_text(
        json.dumps({"fed": {"u1": "[OK]"}, "direct_parked": ["u2"]})
    )
    monkeypatch.setattr(yd, "DEFAULT_STATE_DIR", main)
    monkeypatch.setattr(yd, "DIRECT_STATE_DIR", direct)
    monkeypatch.setattr(yd, "VIMEO_STATE_DIR", tmp_path / "vimeo")
    state = yd.State(direct / "state.json")
    yd.seed_new_state(state, "direct")
    assert state.data["fed"] == {"u1": "[OK]"}
    assert state.data["direct_parked"] == ["u2"]
    assert yd.sibling_fed_urls() == {"u1"}

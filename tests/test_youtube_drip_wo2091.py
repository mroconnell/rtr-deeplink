"""WO-2091 (Ryan, 2026-12-31): readers' requests go before our own backlog,
on the YouTube audio lane and on both Vimeo lanes. Synthetic pages, using
WO-2035's fake drip."""

import scripts.youtube_drip as yd
from tests.test_youtube_drip_wo2035 import _item, _ok, _setup, _ticks

T = 1797500000.0


def _request(slug, gov, **kw):
    return {**_item(slug, gov), "captions_tried": False, **kw}


def _with_requests(drip, monkeypatch, requests):
    async def read(session, kind):
        return requests if kind == "vimeo" else []

    monkeypatch.setattr(drip, "_read_requests", read)


def test_requests_may_use_every_youtube_download_of_the_day():
    requests = [{"slug": s} for s in ("r1", "r2", "r3", "r4")]
    today, picked = {}, []
    for _ in range(4):
        page, source = yd.pick_audio_page(
            requests,
            [{"slug": "backlog"}],
            today=today,
            audio_per_day=3,
            request_slots=3,
            audio_done={},
            is_deferred=lambda key: False,
            picked_today=[f"audio|{s}" for s in picked],
        )
        if page is None:
            break
        picked.append(page["slug"])
        today["audio_downloads"] = today.get("audio_downloads", 0) + 1
        if source == "request":
            today["audio_request_downloads"] = today["audio_downloads"]
    assert picked == ["r1", "r2", "r3"]  # the day's total is unchanged


def test_the_drip_gives_requests_every_slot(tmp_path, monkeypatch):
    drip, *_ = _setup(tmp_path, monkeypatch, coverage={})
    assert drip.audio_request_slots == drip.audio_per_day == 3


def test_a_requested_vimeo_page_is_captioned_first(tmp_path, monkeypatch):
    seen = []

    def captions(page):
        seen.append(page["slug"])
        return "ingested", "500 segments", []

    wanted = [_item("old", "us:place:1"), _item("asked", "us:place:2")]
    drip, clock, *_ = _setup(
        tmp_path, monkeypatch, coverage={}, wanted=wanted, captions=captions
    )
    _with_requests(drip, monkeypatch, [_request("asked", "us:place:2")])
    _ticks(drip, clock, tmp_path, [T])
    assert seen == ["asked"]


def test_a_request_skips_the_covered_and_one_per_government_rules(
    tmp_path, monkeypatch
):
    drip, clock, calls, results, _ = _setup(
        tmp_path, monkeypatch, coverage={"us:place:1": ["already-good"]}
    )
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item("other", "us:place:2")]
    d["vimeo_done"]["asked"] = "skipped"  # no captions, found earlier
    d["vimeo_audio_dropped"] = {"asked": "covered by already-good"}
    _with_requests(drip, monkeypatch, [_request("asked", "us:place:1")])
    results.update(asked=[(_ok("asked"), [])], other=[(_ok("other"), [])])
    _ticks(drip, clock, tmp_path, [T])
    assert calls == ["asked"]


def test_a_request_never_beats_the_vimeo_gate(tmp_path, monkeypatch):
    drip, clock, calls, _results, _ = _setup(tmp_path, monkeypatch, coverage={})
    drip.state.data["vimeo_next_turn_at"] = T + 200
    _with_requests(
        drip, monkeypatch, [_request("asked", "us:place:1", captions_tried=True)]
    )
    _ticks(drip, clock, tmp_path, [T])
    assert calls == []


def test_whisper_still_gets_a_requested_page_once(tmp_path, monkeypatch):
    drip, *_ = _setup(tmp_path, monkeypatch, coverage={})
    drip.state.data["vimeo_audio_done"] = {"asked": "failed"}
    drip._queue_vimeo_requests([_request("asked", "us:place:1", captions_tried=True)])
    assert drip.state.data["vimeo_audio_queue"] == []


def test_an_archive_without_the_vimeo_list_reads_as_no_requests(tmp_path, monkeypatch):
    drip, clock, calls, _r, _f = _setup(tmp_path, monkeypatch, coverage={})
    old = {**_request("yt", "us:place:1"), "video_format": "youtube"}
    _with_requests(drip, monkeypatch, [old])
    _ticks(drip, clock, tmp_path, [T])
    assert calls == [] and drip._vimeo_requested == set()

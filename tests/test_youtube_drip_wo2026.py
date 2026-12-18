"""WO-2026: an audio job that raises keeps its strike when the lane picks the
page again, a page that fails AUDIO_MAX_STRIKES times is recorded as failed,
and one page never takes two of the day's audio slots.

The error text comes from the real drip log
(tests/fixtures/youtube_drip/wo2026_somerset_audio_excerpt.log, copied
verbatim from ~/.rtr/youtube_drip/drip.log on 2026-12-16). On that day the
Somerset page was downloaded three times: two jobs raised on the ingest push
(each logged `item failure 1/2`, because the next pick wiped the strike), and
the third download ended in a 403. These tests run the lane through tick(),
which is where the strike was being cleared; the WO-2005 test called
lane_audio() directly and so never saw it."""

import asyncio
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402

LOG = Path(__file__).parent / "fixtures" / "youtube_drip"
LOG = LOG / "wo2026_somerset_audio_excerpt.log"
SOMERSET = "2026-05-26-somerset-planning-board-may-26-2026"
KEY = f"audio|{SOMERSET}"


def _log_lines():
    return LOG.read_text(encoding="utf-8").splitlines()


def _real_error():
    """The RuntimeError message the 01:13:41 job raised, from the log."""
    m = re.search(r"raised RuntimeError: (.*)$", _log_lines()[0])
    assert m, "fixture's first line is the raised job"
    return m.group(1)


def test_fixture_shows_the_strike_being_lost():
    lines = _log_lines()
    failures = [ln for ln in lines if "item failure" in ln and KEY in ln]
    # Two raised jobs, and both say 1/2: the count was reset in between.
    assert len(failures) == 2
    assert all("item failure 1/2 (audio job raised)" in ln for ln in failures)
    assert "HTTP Error 403" in lines[-1] and SOMERSET in lines[-1]


def _drip(tmp_path):
    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=True,
        lanes=("audio",),
        audio_per_day=6,
        spacing=0.0,
        model_size=None,
        cpu_threads=None,
    )
    drip.jitter = 0.0
    drip.audio_request_slots = 0  # no reader-request list (no network here)
    drip._get_engine = lambda: None
    drip._vimeo_coverage = (time.time(), {})  # WO-2035: no Archive here
    drip._audio_coverage = (time.time(), {}, {})  # WO-2037: no Archive here
    return drip


def _raise_after_download(monkeypatch, message, calls):
    """Synthetic job: the download finishes, then the ingest push raises
    with the real message, as at 01:13:41 and 01:52:10."""
    from scripts import transcribe_backlog_locally as tbl

    async def process_one(session, engine, page, *, on_youtube_downloaded, **kw):
        calls.append(page["slug"])
        on_youtube_downloaded()
        await asyncio.sleep(0.01)  # Whisper runs in the background
        raise RuntimeError(message)

    monkeypatch.setattr(tbl, "process_one", process_one)


def _run_day(drip, tmp_path, monkeypatch, day, ticks=4):
    """One drip day: tick() rolls over to `day` (its date is faked), then
    several ticks run in one loop so the background job can finish and be
    reaped at the start of a later tick."""

    class _Date(yd.date):
        @classmethod
        def today(cls):
            return yd.date.fromisoformat(day)

    monkeypatch.setattr(yd, "date", _Date)

    async def go():
        for _ in range(ticks):
            await drip.tick(None, tmp_path / "daily.csv")
            await asyncio.sleep(0.03)
        if drip._audio_task is not None:
            await asyncio.wait({drip._audio_task})
            drip._reap_audio()

    asyncio.run(go())


def test_raised_job_keeps_its_strike_and_is_given_up_after_three(tmp_path, monkeypatch):
    drip = _drip(tmp_path)
    d = drip.state.data
    d["audio_queue"] = [{"slug": SOMERSET}]
    calls = []
    _raise_after_download(monkeypatch, _real_error(), calls)

    # Day 1: one download, one strike, and no second pick the same day
    # (before the fix: three downloads, strike always 1).
    _run_day(drip, tmp_path, monkeypatch, "2026-12-16")
    assert calls == [SOMERSET]
    assert d["today"]["audio_downloads"] == 1
    assert d["strikes"][KEY] == 1
    assert d["audio_queue"] == [{"slug": SOMERSET}]

    # Day 2: the strike carried over and the second one defers the page.
    _run_day(drip, tmp_path, monkeypatch, "2026-12-17")
    assert calls == [SOMERSET] * 2
    assert d["strikes"][KEY] == 2
    assert drip.state.is_deferred(KEY)

    # Day 3, after the deferral: the third strike records it as failed.
    d["deferred_until"].pop(KEY)
    _run_day(drip, tmp_path, monkeypatch, "2026-12-18")
    assert calls == [SOMERSET] * 3
    assert d["audio_queue"] == []
    assert d["audio_done"][SOMERSET] == "failed"

    # Day 4: never picked again.
    d["deferred_until"].pop(KEY, None)
    _run_day(drip, tmp_path, monkeypatch, "2026-12-19")
    assert calls == [SOMERSET] * 3
    assert d["today"].get("audio_downloads", 0) == 0


def test_job_that_raises_at_the_download_keeps_its_strike(tmp_path, monkeypatch):
    # Synthetic: the job raises before any download (reaped inside
    # lane_audio itself, the other place the strike was being wiped).
    from scripts import transcribe_backlog_locally as tbl

    drip = _drip(tmp_path)
    d = drip.state.data
    d["audio_queue"] = [{"slug": SOMERSET}]

    async def process_one(session, engine, page, **kw):
        raise RuntimeError(_real_error())

    monkeypatch.setattr(tbl, "process_one", process_one)
    _run_day(drip, tmp_path, monkeypatch, "2026-12-16", ticks=2)
    assert d["strikes"][KEY] == 1
    assert d["today"]["audio_downloads"] == 1


def test_a_job_with_a_result_clears_the_strike(tmp_path, monkeypatch):
    from scripts import transcribe_backlog_locally as tbl

    drip = _drip(tmp_path)
    d = drip.state.data
    d["audio_queue"] = [{"slug": SOMERSET}]
    d["strikes"][KEY] = 1  # a passing failure yesterday

    async def process_one(session, engine, page, *, on_youtube_downloaded, **kw):
        on_youtube_downloaded()
        return {"slug": page["slug"], "status": "ingested", "detail": "2541 segments"}

    monkeypatch.setattr(tbl, "process_one", process_one)
    _run_day(drip, tmp_path, monkeypatch, "2026-12-17", ticks=2)
    assert d["audio_done"][SOMERSET] == "ingested"
    assert KEY not in d["strikes"]


def test_pick_skips_a_page_already_picked_today():
    page = {"slug": SOMERSET}
    other = {"slug": "other-page"}
    kwargs = dict(
        today={},
        audio_per_day=6,
        request_slots=1,
        audio_done={},
        is_deferred=lambda key: False,
    )
    assert yd.pick_audio_page([page], [page, other], **kwargs) == (page, "request")
    assert yd.pick_audio_page([page], [page, other], picked_today=[KEY], **kwargs) == (
        other,
        "backlog",
    )
    assert yd.pick_audio_page(
        [], [page], picked_today=[KEY, "audio|other-page"], **kwargs
    ) == (None, None)


def test_rollover_empties_the_picked_list(tmp_path):
    state = yd.State(tmp_path / "state.json")
    state.data["day"] = "2026-12-16"
    state.data["audio_picked_today"] = [KEY]
    state.rollover(tmp_path / "daily.csv", today="2026-12-16")
    assert state.data["audio_picked_today"] == [KEY]
    state.rollover(tmp_path / "daily.csv", today="2026-12-17")
    assert state.data["audio_picked_today"] == []


# --- the Vimeo audio lane ---------------------------------------------------

_VIMEO = {
    "slug": "salisbury-gated",
    "video_url": "https://player.vimeo.com/video/1219600094",
    "video_format": "vimeo",
}


def test_vimeo_audio_takes_a_page_once_even_if_queued_twice(tmp_path, monkeypatch):
    # Synthetic: the lane already sends each gated video to Whisper once
    # (vimeo_audio_done, WO-2021); this checks it holds through tick() and
    # against a duplicate queue line.
    from app.platforms import vimeo
    from scripts import transcribe_backlog_locally as tbl

    drip = _drip(tmp_path)
    drip.lanes = ("vimeo",)
    drip.vimeo_audio_per_day = 5
    d = drip.state.data
    d["vimeo_audio_queue"] = [dict(_VIMEO), dict(_VIMEO)]
    d["vimeo_done"]["salisbury-gated"] = "needs_audio"
    calls = []

    async def process_one(session, engine, page, **kw):
        calls.append(page["slug"])
        raise RuntimeError(_real_error())

    async def no_wanted(session):
        return []

    from scripts import fetch_vimeo_transcripts as vimeo_fetch

    monkeypatch.setattr(vimeo_fetch, "_get_wanted", no_wanted)
    monkeypatch.setattr(tbl, "process_one", process_one)
    monkeypatch.setattr(vimeo, "capture_media_url", _null_capture)
    _run_day(drip, tmp_path, monkeypatch, "2026-12-16")
    assert calls == ["salisbury-gated"]
    # WO-2035: a raised job is try 1 of 3; the page stays queued once (the
    # duplicate line is gone) and is set aside for a day.
    assert d["vimeo_audio_queue"] == [dict(_VIMEO)]
    assert d["strikes"]["vimeo-audio|salisbury-gated"] == 1
    assert "salisbury-gated" not in d["vimeo_audio_done"]

    # The next calendar day, within 24 hours of the try: still set aside.
    _run_day(drip, tmp_path, monkeypatch, "2026-12-17")
    assert calls == ["salisbury-gated"]


def _null_capture():
    import contextlib

    return contextlib.nullcontext()

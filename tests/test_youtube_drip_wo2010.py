"""WO-2010: a YouTube page the audio lane skipped before any download
(re-resolve failed / no usable audio/video source) gets one more Whisper
try, once. The log lines are copied in shape from the real
~/.rtr/youtube_drip/drip.log (2026-12-10 and 2026-12-13); the slugs are
real pages. Pages Whisper really heard are never reset."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402

CLINTON_TWP = (
    "clinton-township-2021-01-15-clinton-township-planning-commission-meeting-january"
)
COUNCIL = "2023-01-18-council-meeting-january-17-2023"
OTHER = "some-other-page"

LOG_LINES = (
    "[2026-12-10 00:55:08] audio    SKIPPED  "
    f"{CLINTON_TWP} -- no usable audio/video source on re-resolve\n"
    "[2026-12-13 00:52:36] audio    SKIPPED  "
    f"{COUNCIL} -- transcription produced no usable segments\n"
    "2026-12-13 00:52:36 [INFO] audio    SKIPPED  "
    f"{COUNCIL} -- transcription produced no usable segments\n"
    "[2026-12-11 10:00:00] audio    SKIPPED  "
    f"{OTHER} -- re-resolve failed after 2 attempts: CalendarPageError\n"
)


def _page(slug, **kw):
    return {"slug": slug, "video_url": f"https://youtu.be/{slug[:6]}", **kw}


def _data():
    data = yd._empty_state()
    data["audio_done"] = {
        CLINTON_TWP: "skipped",
        COUNCIL: "skipped",
        OTHER: "skipped",
        "done-ok": "ingested",
    }
    data["audio_queue"] = [{"slug": "already-queued"}]
    return data


def test_audio_details_from_logs_reads_both_line_shapes(tmp_path):
    log = tmp_path / "drip.log"
    log.write_text(LOG_LINES)
    details = yd.audio_details_from_logs([log, tmp_path / "missing.log"])
    assert details[CLINTON_TWP] == "no usable audio/video source on re-resolve"
    assert details[COUNCIL] == "transcription produced no usable segments"
    assert details[OTHER].startswith("re-resolve failed")


def test_reset_takes_only_pre_download_skips_the_archive_still_wants(tmp_path):
    log = tmp_path / "drip.log"
    log.write_text(LOG_LINES)
    details = yd.audio_details_from_logs([log])
    data = _data()
    pages = [_page(CLINTON_TWP), _page(COUNCIL), _page(OTHER, video_format="vimeo")]
    reset = yd.reset_for_audio_retry(data, pages, details)
    # COUNCIL really ran Whisper (no segments): left alone.
    # OTHER is not a YouTube page: left alone.
    assert reset == [CLINTON_TWP]
    assert CLINTON_TWP not in data["audio_done"]
    assert data["audio_done"][COUNCIL] == "skipped"
    assert data["audio_done"][OTHER] == "skipped"
    assert data["audio_done"]["done-ok"] == "ingested"
    # queued at the front, ahead of what was already waiting
    assert [p["slug"] for p in data["audio_queue"]] == [CLINTON_TWP, "already-queued"]
    assert data["audio_prefix_retried"] == [CLINTON_TWP]


def test_page_the_archive_no_longer_wants_is_left_alone(tmp_path):
    log = tmp_path / "drip.log"
    log.write_text(LOG_LINES)
    data = _data()
    assert yd.reset_for_audio_retry(data, [], yd.audio_details_from_logs([log])) == []
    assert data["audio_done"][CLINTON_TWP] == "skipped"
    assert "audio_prefix_retried" in data and data["audio_prefix_retried"] == []


def test_reset_happens_once_per_page(tmp_path):
    log = tmp_path / "drip.log"
    log.write_text(LOG_LINES)
    details = yd.audio_details_from_logs([log])
    data = _data()
    pages = [_page(CLINTON_TWP)]
    assert yd.reset_for_audio_retry(data, pages, details) == [CLINTON_TWP]
    # the lane tries again and is skipped the same way: not reset again
    data["audio_queue"] = []
    data["audio_done"][CLINTON_TWP] = "skipped"
    assert yd.reset_for_audio_retry(data, pages, details) == []
    assert data["audio_done"][CLINTON_TWP] == "skipped"
    assert data["audio_queue"] == []


def test_page_already_in_the_queue_is_not_queued_twice(tmp_path):
    log = tmp_path / "drip.log"
    log.write_text(LOG_LINES)
    data = _data()
    data["audio_queue"].append({"slug": CLINTON_TWP})
    reset = yd.reset_for_audio_retry(
        data, [_page(CLINTON_TWP)], yd.audio_details_from_logs([log])
    )
    assert reset == [CLINTON_TWP]
    assert [p["slug"] for p in data["audio_queue"]].count(CLINTON_TWP) == 1


class _Resp:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self.body


class _Session:
    def __init__(self, body):
        self.body = body

    def get(self, url, **kw):
        return _Resp(self.body)


def test_start_up_helper_resets_and_saves(tmp_path, monkeypatch):
    from scripts import fetch_youtube_transcripts as fetch

    (tmp_path / "drip.log").write_text(LOG_LINES)
    state = yd.State(tmp_path / "state.json")
    state.data["audio_done"] = {CLINTON_TWP: "skipped", COUNCIL: "skipped"}

    async def wanted(session):
        return [_page(CLINTON_TWP), _page(COUNCIL)]

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    asyncio.run(
        yd.requeue_stuck_audio_on_start(_Session({"pages": []}), state, tmp_path)
    )
    saved = yd.State(tmp_path / "state.json").data
    assert saved["audio_done"] == {COUNCIL: "skipped"}
    assert [p["slug"] for p in saved["audio_queue"]] == [CLINTON_TWP]
    assert saved["audio_prefix_retried"] == [CLINTON_TWP]

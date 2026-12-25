"""WO-2048: the resting lane. Archive pages resting after failed Render jobs
are transcribed by Whisper on this Mac, one page per government and none for
a government the Archive already covers (Ryan's rule).

Real data: every row below except the two marked synthetic is a real row of
GET /internal/transcription-backlog?include_resting=true on 2026-12-24
(slug, platform, URLs, gov_id and resting rule as the Archive sent them).
That day 81 pages rested; this rule queued 42 of them. Synthetic: the second
Northbridge page (no real government had two resting pages that day), the
covering page, and the process_one() results (process_one()'s own result
shape). The lane tests run through tick(), as WO-2026 asks."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402


def _row(slug, platform, source, video, fmt, gov, rule="job_history"):
    return {
        "slug": slug,
        "platform": platform,
        "external_id": None,
        "source_url_normalized": source,
        "video_url": video,
        "video_format": fmt,
        "gov_id": gov,
        "resting": {"rule": rule, "newest_job_status": "failed"},
    }


TUCSON = _row(
    "tucson-az-2026-08-05-regular-meeting",
    "hyland",
    "https://tucsonaz.hylandcloud.com/221agendaonline/Meetings/ViewMeeting?doctype=2&id=1956",
    None,
    None,
    "us:place:0477000",
)
NORTHBRIDGE = _row(
    "northbridge-ma-2026-09-28-board-of-selectmen-meeting-09-28-2026",
    "cablecast",
    "https://northbridgetv.org/CablecastPublicSite/show/5278?channel=1",
    "https://northbridgetv.org/vod/5278-Board-of-Selectmen-Meeting-09-28-2026-v1/vod.mp4",
    "mp4",
    "us:cousub:2502746925",
)
NORTHBRIDGE_TWO = _row(  # synthetic
    "northbridge-ma-2026-10-05-board-of-selectmen-meeting",
    "cablecast",
    "https://northbridgetv.org/CablecastPublicSite/show/5300?channel=1",
    "https://northbridgetv.org/vod/5300-Board-of-Selectmen/vod.mp4",
    "mp4",
    "us:cousub:2502746925",
)
WHITEHORSE = _row(
    "whitehorse-yt",
    "direct_file",
    "https://video.isilive.ca/whitehorse/2026-09-14.mp4.html",
    "https://video.isilive.ca/download/whitehorse/2026-09-14.mp4",
    "mp4",
    "ca:csd:6001009",
)
RINGWOOD_VIEBIT = _row(
    "ringwood-nj-2026-08-19-8-18-26-council-meeting-mp4",
    "viebit",
    "https://ringwoodtv.viebit.com/watch?hash=Qb9n3sr6XRM44mOD",
    "https://ringwoodtv.viebit.com/embed/vod?v=Qb9n3sr6XRM44mOD",
    "viebit",
    "us:place:3463150",
)
ROCKLAND_VIMEO = _row(
    "rockland-me-2024-12-09-2024-12-09-city-council-meeting",
    "vimeo",
    "https://rocklandmaine.gov/AgendaCenter",
    "https://player.vimeo.com/video/1037615779",
    "vimeo",
    "us:place:2363590",
)
UVALDE_YOUTUBE = _row(
    "city-of-uvalde-tx-2025-09-09-regular-council-sep-09-2025",
    "youtube",
    "https://uvaldetx.civicweb.net/Portal/MeetingInformation.aspx?Id=7399",
    "https://www.youtube.com/embed/XNKf6W1BeQA",
    "youtube",
    "us:place:4874588",
)
SAN_JON_LOCAL = _row(
    "san-jon-municipal-schools-nm",
    "direct_file",
    "https://www.sanjonschools.com/august-14th-meeting-recording",
    "https://files.smartsites.parentsquare.com/7467/aug_14_2024.mp4",
    "mp4",
    "us:sd:3502340",
    rule="local_transcript",
)
LAKELAND_PLACEHOLDER = {**WHITEHORSE, "slug": "lakeland-x", "gov_id": "rtr:unknown:x"}
NOT_RESTING = {**TUCSON, "slug": "a-page-render-can-take", "resting": None}

ROWS = [
    TUCSON,
    NORTHBRIDGE,
    NORTHBRIDGE_TWO,
    WHITEHORSE,
    RINGWOOD_VIEBIT,
    ROCKLAND_VIMEO,
    UVALDE_YOUTUBE,
    SAN_JON_LOCAL,
    LAKELAND_PLACEHOLDER,
    NOT_RESTING,
]


def test_picks_follow_the_one_page_per_uncovered_government_rule():
    covered = {"ca:csd:6001009": ["whitehorse-yt-covering-page"]}  # synthetic
    done = {TUCSON["slug"]: "skipped"}
    queue, counts = yd.resting_lane_picks(ROWS, covered, done)
    assert [p["slug"] for p in queue] == [NORTHBRIDGE["slug"]]
    assert queue[0]["gov_id"] == "us:cousub:2502746925"
    assert queue[0]["video_url"] == NORTHBRIDGE["video_url"]
    assert "resting" not in queue[0]
    assert counts == {
        "tried by this lane": 1,
        "second page of a government": 1,
        "government covered": 1,
        "another lane's host": 3,
        "already tried on a Mac": 1,
        "no government": 1,
    }


def test_lane_mix():
    yd.check_lane_mix(("direct", "resting"))
    yd.check_lane_mix(("direct",))
    with pytest.raises(SystemExit):
        yd.check_lane_mix(("resting",))
    with pytest.raises(SystemExit):
        yd.check_lane_mix(("direct", "resting", "captions"))
    assert yd.process_kind(("direct", "resting")) == "direct"


# ---- the lane, through tick() ---------------------------------------------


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
    """Answers the backlog read; counts reads. down=True raises."""

    def __init__(self, rows, down=False):
        self.rows, self.down, self.reads = rows, down, 0

    def get(self, url, **kw):
        assert url.endswith("/internal/transcription-backlog")
        assert kw["params"]["include_resting"] == "true"
        self.reads += 1
        if self.down:
            raise OSError("Archive down")
        return _Resp({"pages": self.rows})


def _drip(tmp_path, monkeypatch, results, covered=None):
    from scripts import fetch_youtube_transcripts as fetch
    from scripts import transcribe_backlog_locally as tbl

    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=False,
        lanes=("resting",),
        audio_per_day=6,
        spacing=0.0,
        model_size=None,
        cpu_threads=None,
        resting_per_day=2,
    )
    drip.jitter = 0.0
    drip._get_engine = lambda: None
    calls = []

    async def process_one(session, engine, page, **kw):
        calls.append(page["slug"])
        assert "allow_youtube_fallback" not in kw  # never YouTube from here
        await asyncio.sleep(0.01)
        out = results.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    async def fetch_covered(session, **kw):
        return dict(covered or {})

    monkeypatch.setattr(tbl, "process_one", process_one)
    monkeypatch.setattr(yd, "fetch_covered_gov_pages", fetch_covered)
    monkeypatch.setattr(fetch, "_base_url", lambda: "https://archive.test")
    monkeypatch.setattr(fetch, "_headers", lambda: {})
    return drip, calls


def _ticks(drip, session, tmp_path, n=3):
    async def go():
        for _ in range(n):
            await drip.tick(session, tmp_path / "daily.csv")
            await asyncio.sleep(0.03)
        if drip._audio_task is not None:
            await asyncio.wait({drip._audio_task})
            drip._reap_audio()

    asyncio.run(go())


def test_lane_transcribes_resting_pages_up_to_its_daily_cap(tmp_path, monkeypatch):
    rows = [TUCSON, NORTHBRIDGE, NORTHBRIDGE_TWO, WHITEHORSE, RINGWOOD_VIEBIT]
    results = [
        {"slug": TUCSON["slug"], "status": "ingested", "detail": "812 segments"},
        {"slug": NORTHBRIDGE["slug"], "status": "skipped", "detail": "no speech"},
    ]
    drip, calls = _drip(tmp_path, monkeypatch, results)
    session = _Session(rows)
    _ticks(drip, session, tmp_path, n=4)
    d = drip.state.data
    # Two a day: Whitehorse waits for tomorrow; Viebit and the second
    # Northbridge page were never queued.
    assert calls == [TUCSON["slug"], NORTHBRIDGE["slug"]]
    assert d["resting_done"] == {
        TUCSON["slug"]: "ingested",
        NORTHBRIDGE["slug"]: "skipped",
    }
    assert [p["slug"] for p in d["resting_queue"]] == [WHITEHORSE["slug"]]
    assert d["today"]["resting_downloads"] == 2
    assert d["today"]["resting_ingested"] == 1
    assert session.reads == 1  # read once per RESTING_REFRESH_SECONDS


def test_a_job_that_keeps_raising_is_recorded_as_failed(tmp_path, monkeypatch):
    results = [RuntimeError("ffmpeg exited 1"), RuntimeError("ffmpeg exited 1")]
    drip, calls = _drip(tmp_path, monkeypatch, results)
    drip.resting_per_day = 1
    session = _Session([WHITEHORSE])
    _ticks(drip, session, tmp_path, n=2)
    d = drip.state.data
    assert calls == [WHITEHORSE["slug"]]
    assert WHITEHORSE["slug"] not in d["resting_done"]
    # The next day it gets its second and last try.
    d["today"] = {}
    d["audio_picked_today"] = []
    _ticks(drip, session, tmp_path, n=2)
    assert calls == [WHITEHORSE["slug"]] * 2
    assert d["resting_done"][WHITEHORSE["slug"]] == "failed"


def test_no_job_while_the_archive_cannot_be_read(tmp_path, monkeypatch):
    drip, calls = _drip(tmp_path, monkeypatch, [])
    session = _Session([TUCSON], down=True)
    _ticks(drip, session, tmp_path, n=2)
    assert calls == []
    assert "could not be read" in drip._wait_notes["resting"]
    assert session.reads == 1  # waits 15 minutes before reading again


def test_the_list_is_read_again_before_a_job_after_an_hour(tmp_path, monkeypatch):
    """WO-2050's extra-try round gives the same resting pages to Render. A
    page Render took up again is no longer resting, so it leaves the queue
    before this Mac starts on it."""
    results = [
        {"slug": NORTHBRIDGE["slug"], "status": "ingested", "detail": "1 segment"}
    ]
    drip, calls = _drip(tmp_path, monkeypatch, results)
    drip.resting_per_day = 0  # read the list, start nothing
    session = _Session([TUCSON, NORTHBRIDGE])
    _ticks(drip, session, tmp_path, n=1)
    d = drip.state.data
    assert session.reads == 0  # the cap is checked before any read
    drip.resting_per_day = 1
    d["resting_queue"] = yd.resting_lane_picks([TUCSON, NORTHBRIDGE], {}, {})[0]
    d["resting_checked_at"] = 1.0  # long ago
    session.rows = [NORTHBRIDGE]  # Render took Tucson up again
    _ticks(drip, session, tmp_path, n=1)
    assert session.reads == 1
    assert calls == [NORTHBRIDGE["slug"]]


def test_wo2052_a_skip_before_whisper_gives_the_slot_back(tmp_path, monkeypatch):
    """Real details of 2026-12-24/25 (~/.rtr/direct_drip/drip.log): Tucson's
    "no usable audio/video source on re-resolve" and Fort Myers Beach's
    "ffprobe couldn't read the media ..." skips took 3 minutes each and
    never ran Whisper. Osage Nation's "transcription produced no usable
    segments" did run Whisper, so it keeps its slot."""
    rows = [TUCSON, NORTHBRIDGE, WHITEHORSE]
    results = [
        {
            "slug": TUCSON["slug"],
            "status": "skipped",
            "detail": "no usable audio/video source on re-resolve",
        },
        {
            "slug": NORTHBRIDGE["slug"],
            "status": "skipped",
            "detail": "ffprobe couldn't read the media (unreachable, or not real"
            " media)",
        },
        {
            "slug": WHITEHORSE["slug"],
            "status": "skipped",
            "detail": "transcription produced no usable segments",
        },
    ]
    drip, calls = _drip(tmp_path, monkeypatch, results)
    drip.resting_per_day = 1
    session = _Session(rows)
    _ticks(drip, session, tmp_path, n=6)
    d = drip.state.data
    assert calls == [TUCSON["slug"], NORTHBRIDGE["slug"], WHITEHORSE["slug"]]
    assert d["today"]["resting_downloads"] == 1
    assert set(d["resting_done"]) == {s["slug"] for s in rows}


def test_wo2052_prefixes_include_the_youtube_lane_s():
    for p in yd.NO_DOWNLOAD_SKIP_PREFIXES:
        assert p in yd.RESTING_NO_WHISPER_SKIP_PREFIXES

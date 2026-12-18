"""WO-2005: the audio lane takes every captions failure Whisper can fix,
not only "captions are disabled", and pages already tried and stuck are
queued on start without a YouTube request. A page whose only captions are
not in English goes back to the captions lane (which now takes any
language), never to Whisper.

The detail strings come from the real drip log
(tests/fixtures/youtube_drip/wo2005_drip_log_excerpt.log, copied verbatim
from ~/.rtr/youtube_drip/drip.log on 2026-12-14). The log cuts each detail
at 140 characters, which is why some end mid-word; the rules only need the
start of the detail."""

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "youtube_drip"
LOG = FIXTURE / "wo2005_drip_log_excerpt.log"

PORT_HOPE = "port-hope-2026-08-25-community-advisory-committee-cac"
MIDDLETOWN = "middletown-oh-2024-01-23-citizen-advisory-board-01-17-2024"
ALBION = "city-of-albion-2022-11-07-city-council-special-meeting-07-nov-2022"
BOSSIER = "bossier-city-la-2026-07-07-regular-council-jul-07-2026"
GONE = "2026-05-19-agenda-center"
SAINT_FREDERIC = "saint-fr-d-ric-qc"
HAM_NORD = "ham-nord-qc"

# slug in the fixture log -> (reason, send to Whisper)
EXPECTED = {
    BOSSIER: ("video_unplayable", False),
    PORT_HOPE: ("other_language_captions", False),
    MIDDLETOWN: ("captions_disabled", True),
    ALBION: ("captions_disabled", True),
    GONE: ("video_gone", False),
    HAM_NORD: ("other", False),
    SAINT_FREDERIC: ("other_language_captions", False),
}


def _details():
    return yd.caption_details_from_logs([LOG])


def test_log_reader_finds_every_captions_line_and_skips_other_lanes():
    details = _details()
    assert set(details) == set(EXPECTED)
    assert details[HAM_NORD].startswith("ReadTimeout:")


@pytest.mark.parametrize("slug", sorted(EXPECTED))
def test_real_details_classify_as_expected(slug):
    assert yd.classify_caption_detail(_details()[slug]) == EXPECTED[slug]


def test_full_untruncated_details_classify_the_same():
    # Synthetic: the lane sees the detail before the log cuts it. These are
    # the shapes fetch_youtube_transcripts.process_one() builds (its own
    # f-strings) with youtube-transcript-api's message text; not copied
    # from one live page.
    full_no_en = (
        "NoTranscriptFound: Could not retrieve a transcript for the video "
        "https://www.youtube.com/watch?v=em932qgjLI8! This is most likely "
        "caused by: No transcripts were found for any of the requested "
        "language codes: ('en',)"
    )
    assert yd.classify_caption_detail(full_no_en) == (
        "other_language_captions",
        False,
    )
    # No real page in the 84 had this result; the string is process_one's own.
    assert yd.classify_caption_detail(
        "transcript fetch returned no usable segments"
    ) == ("empty_captions", True)
    assert yd.classify_caption_detail("") == ("other", False)


def _page(slug, **kw):
    return {
        "slug": slug,
        "platform": "youtube",
        "external_id": None,
        "source_url_normalized": f"https://www.youtube.com/watch?v={slug}",
        "video_url": f"https://www.youtube.com/watch?v={slug}",
        **kw,
    }


def test_requeue_takes_only_whisper_fixable_untried_pages():
    details = _details()
    data = yd._empty_state()
    for slug in EXPECTED:
        data["captions_done"][slug] = "failed"
    data["captions_done"][SAINT_FREDERIC] = "ingested"  # done since
    data["audio_done"][MIDDLETOWN] = "skipped"  # Whisper already tried it
    pages = [_page(s) for s in EXPECTED]
    # a non-YouTube backlog page is not this lane's
    pages.append(_page("direct-one", video_format="mp4"))
    data["captions_done"]["direct-one"] = "failed"
    details["direct-one"] = details[ALBION]
    added = yd.requeue_stuck_for_audio(data, pages, details)
    assert added == [(ALBION, "captions_disabled")]
    assert [p["video_format"] for p in data["audio_queue"]] == ["youtube"]
    # running it again adds nothing (safe on every start)
    assert yd.requeue_stuck_for_audio(data, pages, details) == []


def test_requeue_keeps_gov_id_and_accepts_wanted_pages_without_video_format():
    # transcript-wanted sends no video_format, and its platform can be
    # "escribe" for a YouTube video (seen live 2026-12-14). Synthetic slug.
    data = yd._empty_state()
    data["captions_done"]["e1"] = "skipped"
    page = _page("e1", platform="escribe", gov_id="ca:csd:2466023")
    added = yd.requeue_stuck_for_audio(data, [page], {"e1": _details()[ALBION]})
    assert added == [("e1", "captions_disabled")]
    assert data["audio_queue"][0]["gov_id"] == "ca:csd:2466023"
    assert data["audio_queue"][0]["platform"] == "escribe"


def _drip(tmp_path, lanes=("captions", "audio")):
    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=True,
        lanes=lanes,
        audio_per_day=3,
        spacing=100.0,
        model_size=None,
        cpu_threads=None,
    )
    drip._audio_coverage = (time.time(), {}, {})  # WO-2037: no Archive here
    return drip


def _run_captions(tmp_path, monkeypatch, result, lanes=("captions", "audio")):
    from scripts import fetch_youtube_transcripts as fetch

    drip = _drip(tmp_path, lanes)
    page = _page("p1")

    async def wanted(session):
        return [page]

    async def process_one(session, p, *, dry_run):
        return {"slug": p["slug"], **result}

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    monkeypatch.setattr(fetch, "process_one", process_one)
    asyncio.run(drip.lane_captions(None))
    return drip.state.data


@pytest.mark.parametrize(
    "slug,status",
    [(ALBION, "skipped"), (MIDDLETOWN, "skipped")],
)
def test_lane_captions_queues_whisper_fixable_results(
    tmp_path, monkeypatch, slug, status
):
    detail = _details()[slug]
    data = _run_captions(tmp_path, monkeypatch, {"status": status, "detail": detail})
    assert [p["slug"] for p in data["audio_queue"]] == ["p1"]
    assert data["captions_detail"]["p1"] == detail
    assert data["captions_done"]["p1"] == status


@pytest.mark.parametrize("slug", [BOSSIER, HAM_NORD, PORT_HOPE])
def test_lane_captions_does_not_queue_other_failures(tmp_path, monkeypatch, slug):
    data = _run_captions(
        tmp_path, monkeypatch, {"status": "failed", "detail": _details()[slug]}
    )
    assert data["audio_queue"] == []


def test_lane_captions_queues_nothing_without_the_audio_lane(tmp_path, monkeypatch):
    data = _run_captions(
        tmp_path,
        monkeypatch,
        {"status": "failed", "detail": _details()[SAINT_FREDERIC]},
        lanes=("captions",),
    )
    assert data["audio_queue"] == []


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
        self.urls = []

    def get(self, url, **kw):
        self.urls.append(url)
        return _Resp(self.body)


def test_requeue_on_start_reads_archive_and_logs_only(tmp_path, monkeypatch):
    from scripts import fetch_youtube_transcripts as fetch

    state = yd.State(tmp_path / "state.json")
    (tmp_path / "drip.log").write_text(LOG.read_text())
    for slug in EXPECTED:
        state.data["captions_done"][slug] = "failed"

    async def wanted(session):
        return [_page(SAINT_FREDERIC)]

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    session = _Session(
        {
            "pages": [
                _page(GONE, video_format="youtube"),
                _page(MIDDLETOWN, video_format="youtube"),
            ]
        }
    )
    added, retry = asyncio.run(
        yd.requeue_stuck_audio_on_start(session, state, tmp_path)
    )
    assert added == [(MIDDLETOWN, "captions_disabled")]
    assert retry == [PORT_HOPE, SAINT_FREDERIC]
    assert session.urls and all("youtube.com" not in u for u in session.urls)
    saved = yd.State(tmp_path / "state.json").data
    assert [p["slug"] for p in saved["audio_queue"]] == [MIDDLETOWN]
    # back on the captions lane's list, and remembered
    assert SAINT_FREDERIC not in saved["captions_done"]
    assert saved["captions_language_retried"] == [PORT_HOPE, SAINT_FREDERIC]


def test_reset_for_caption_retry_happens_once_per_page():
    details = _details()
    data = yd._empty_state()
    for slug in EXPECTED:
        data["captions_done"][slug] = "failed"
    assert yd.reset_for_caption_retry(data, details) == [PORT_HOPE, SAINT_FREDERIC]
    assert set(data["captions_done"]) == set(EXPECTED) - {PORT_HOPE, SAINT_FREDERIC}
    # the lane tries again and fails the same way: not reset a second time
    data["captions_done"][PORT_HOPE] = "failed"
    assert yd.reset_for_caption_retry(data, details) == []
    assert data["captions_done"][PORT_HOPE] == "failed"


def test_audio_job_that_keeps_timing_out_is_given_up(tmp_path, monkeypatch):
    # Synthetic: a job that never finishes, as in WO-1188's own test.
    from scripts import transcribe_backlog_locally as tbl

    drip = _drip(tmp_path, lanes=("audio",))
    drip.audio_per_day = 10
    drip.state.data["audio_queue"] = [{"slug": "slow"}]
    drip.audio_job_timeout = 0.01
    monkeypatch.setattr(drip, "_get_engine", lambda: None)

    async def never_finishes(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(tbl, "process_one", never_finishes)
    for n in range(1, yd.AUDIO_MAX_STRIKES + 1):
        drip.state.data["deferred_until"] = {}  # let it retry now
        drip.state.data["audio_picked_today"] = []  # a new day (WO-2026)
        assert asyncio.run(drip.lane_audio(None)) == (True, None)
        if n < yd.AUDIO_MAX_STRIKES:
            assert drip.state.data["audio_queue"] == [{"slug": "slow"}]
    assert drip.state.data["audio_queue"] == []
    assert drip.state.data["audio_done"]["slow"] == "failed"
    # and it is not picked again
    assert asyncio.run(drip.lane_audio(None)) == (False, None)

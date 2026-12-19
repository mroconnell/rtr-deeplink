"""WO-2042: a media file that ends before its stated length.

Real numbers, measured 2026-12-18 (WO-2040, BACKLOG_DONE.md):

* Maywood CA youth commission 2026-09-09 (`cpmedia.azureedge.net` mp4):
  the file states 2,711 s, ffmpeg reports "partial file", and the audio
  stops near 2,147 s. Its job failed with "the output is only 347s of the
  450s asked for" on every try.
* Falls Church VA (Granicus HLS, 4,246 s): a 300 s window from 3,900 s
  decodes only 131 s.
* Moultonborough NH (TownHallStreams): the last chunk fails "isn't
  decodable" on all 8 runs.

The error strings below are the real ones from those jobs. ffmpeg is never
run: the volume sampler is replaced, so only the decision is under test.
"""

import pytest

from app.platforms import coverage_check
from app.platforms.coverage_check import is_source_end_failure, no_audio_after

_MAYWOOD_SHORT = (
    "ffmpeg reported success but the output is only 347s of the 450s asked for "
    "(likely truncated)"
)
_UNDECODABLE = (
    "ffmpeg reported success but the output file isn't decodable "
    "(likely truncated/corrupt)"
)
_CACHE_SHORT = "slicing cached audio: " + _MAYWOOD_SHORT
_CACHE_EMPTY = "slicing cached audio produced no output"


@pytest.mark.parametrize(
    "reason", [_MAYWOOD_SHORT, _UNDECODABLE, _CACHE_SHORT, _CACHE_EMPTY]
)
def test_short_or_undecodable_chunks_are_source_end_failures(reason):
    assert is_source_end_failure(reason)


@pytest.mark.parametrize(
    "reason",
    [
        "ffmpeg timed out after 120s (source likely slow or rate-limited)",
        "Found a media source but couldn't read it.",
        None,
        "",
    ],
)
def test_timeouts_and_unreadable_sources_are_not(reason):
    assert not is_source_end_failure(reason)


def _sampler(monkeypatch, readings: dict):
    calls = []

    async def _sample(media_url, *, start, source_page_url, duration=30.0):
        calls.append(start)
        return readings.get(start)

    monkeypatch.setattr(coverage_check.media_probe, "sample_mean_volume_db", _sample)
    return calls


async def test_maywood_nothing_after_the_chunk_decodes(monkeypatch):
    # Chunk 4 (1,800-2,250 s) of a 2,711 s file. Sampled at the chunk's end
    # and one minute before the stated end; neither can be read.
    calls = _sampler(monkeypatch, {})
    assert await no_audio_after(
        "file.mp4", after_seconds=2_250, duration_seconds=2_711, source_page_url="p"
    )
    assert calls == [2_250, 2_651]


async def test_audio_later_in_the_file_means_it_is_not_the_end(monkeypatch):
    # Even silence that decodes is audio: a real middle chunk that fails is
    # an ordinary failure, not the end of the file.
    _sampler(monkeypatch, {2_651: -88.0})
    assert not await no_audio_after(
        "file.mp4", after_seconds=2_250, duration_seconds=2_711, source_page_url="p"
    )


async def test_a_failed_last_chunk_has_nothing_after_it(monkeypatch):
    # Moultonborough's shape: the failing chunk already runs to the end.
    calls = _sampler(monkeypatch, {})
    assert await no_audio_after(
        "x.m3u8", after_seconds=4_080, duration_seconds=4_080, source_page_url="p"
    )
    assert calls == []


async def test_no_stated_length_is_no_finding(monkeypatch):
    _sampler(monkeypatch, {})
    assert not await no_audio_after(
        "x", after_seconds=100, duration_seconds=None, source_page_url="p"
    )


# --- The cloud worker ---------------------------------------------------------


class _Engine:
    def __init__(self):
        self.calls = 0

    async def transcribe_chunk(self, path):
        self.calls += 1
        return [{"start": 1.0, "end": 3.0, "text": "Meeting adjourned."}]


async def _run_maywood_chunk(monkeypatch, *, failures_before: int, no_audio: bool):
    """Chunk 4 of Maywood's 7 (450 s windows of a 2,711 s file). The chunk
    decodes only 347 s unless it may be short."""
    import worker.main as wm
    from app.platforms.base import UnsupportedPlatformError

    async def _claim():
        return {
            "job_id": 2042,
            "chunk_index": 4,
            "source_url": "https://maywoodca.portal.civicclerk.com/event/1/media",
            "platform": "civicclerk",
            "media_url": "https://cpmedia.azureedge.net/maywoodca/x.m3u8",
            "total_chunks": 7,
            "chunk_size_seconds": 450,
            "probed_duration_seconds": 2_711.0,
            "chunk_plan": None,
            "partial_segments": [],
            "consecutive_chunk_failures": failures_before,
        }

    def _no_finder(platform):
        raise UnsupportedPlatformError("not re-resolved in this test")

    extract_finals = []

    async def _extract(media_url, *, start, duration, source_page_url, out_path, **kw):
        extract_finals.append(kw.get("is_final_chunk"))
        if kw.get("is_final_chunk"):
            out_path.write_bytes(b"chunk")
            return True, None
        return False, _MAYWOOD_SHORT

    checked = []

    async def _no_audio_after(url, *, after_seconds, duration_seconds, source_page_url):
        checked.append((after_seconds, duration_seconds))
        return no_audio

    reports = []

    async def _report(job_id, **kwargs):
        reports.append(kwargs)
        return {"status": "completed" if kwargs.get("success") else "in_progress"}

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(wm.crud, "claim_next_chunk", _claim)
    monkeypatch.setattr(wm, "get_finder", _no_finder)
    monkeypatch.setattr(wm, "extract_chunk_audio", _extract)
    monkeypatch.setattr(wm, "no_audio_after", _no_audio_after)
    monkeypatch.setattr(wm.crud, "report_chunk_result", _report)
    monkeypatch.setattr(wm, "_send_completion_email", _noop)
    monkeypatch.setattr(wm, "_handle_job_failure_result", _noop)
    monkeypatch.setattr(wm, "_finished_transcript_warnings", _noop)

    engine = _Engine()
    assert await wm.process_next_chunk(engine) is True
    (report,) = reports
    return report, checked, extract_finals, engine


async def test_worker_finishes_when_a_repeat_short_chunk_is_the_end(monkeypatch):
    report, checked, finals, engine = await _run_maywood_chunk(
        monkeypatch, failures_before=1, no_audio=True
    )
    assert report["success"] is True and report["source_ended"] is True
    assert checked == [(2_250, 2_711.0)]
    # Asked strictly first, then allowed to come up short.
    assert finals == [False, True]
    assert engine.calls == 1


async def test_worker_first_failure_is_an_ordinary_failure(monkeypatch):
    # One failure could be a network blip, so the end is never assumed on it.
    report, checked, _finals, _engine = await _run_maywood_chunk(
        monkeypatch, failures_before=0, no_audio=True
    )
    assert report["success"] is False and checked == []


async def test_worker_audio_later_in_the_file_is_an_ordinary_failure(monkeypatch):
    report, _checked, _finals, _engine = await _run_maywood_chunk(
        monkeypatch, failures_before=1, no_audio=False
    )
    assert report["success"] is False


# --- The Archive side -----------------------------------------------------------


async def test_report_chunk_result_finishes_the_job_at_the_real_end():
    from archive.db import crud

    url = "https://maywoodca.portal.civicclerk.com/event/wo2042/media"
    job = await crud.create_transcription_job(
        payload={
            "platform": "civicclerk",
            "external_id": "civicclerk:wo2042",
            "source_url": url,
            "title": "Youth Commission Meeting",
            "date": "2026-09-09",
            "jurisdiction": "Maywood, CA",
            "video_url": "https://cpmedia.azureedge.net/maywoodca/x.mp4",
            "video_format": "mp4",
            "segments": [],
            "transcript_warnings": [],
            "agenda_items": [],
        },
        input_url_normalized=url,
        requester_email="wo2042@example.com",
        media_url="https://cpmedia.azureedge.net/maywoodca/x.mp4",
        media_kind="video",
        probed_duration_seconds=2_711,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    first = [{"start": 5.0, "end": 9.0, "text": "Call to order.", "speaker": None}]
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"] and claim["total_chunks"] == 4
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=first
    )
    assert result["status"] == "in_progress"

    claim = await crud.claim_next_chunk()
    assert claim["consecutive_chunk_failures"] == 0
    await crud.report_chunk_result(
        job["job_id"], success=False, chunk_index=1, error=_MAYWOOD_SHORT
    )
    claim = await crud.claim_next_chunk()
    assert claim["consecutive_chunk_failures"] == 1

    last = [{"start": 2_140.0, "end": 2_146.0, "text": "Adjourned.", "speaker": None}]
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=last, source_ended=True
    )
    assert result["status"] == "completed"
    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    assert [s["text"] for s in transcribed["segments"]] == [
        "Call to order.",
        "Adjourned.",
    ]
    assert transcribed["transcript_warnings"] == []

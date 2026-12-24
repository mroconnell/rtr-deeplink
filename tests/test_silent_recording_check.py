"""WO-2051: a recording with no sound is not transcribed, and its page says so.

The rule is `coverage_check.recording_is_silent()`, called by the cloud
worker (`worker/main.py`) and `scripts/transcribe_backlog_locally.py`.

Real volumes used below: job 15057 (a Yazoo City MS test clip, 2026-12-23)
read about -87 dB on all 24 chunks; Hamburg MI's silent recording about
-63 dB; Leon Valley TX speech -22 to -38 dB (BACKLOG_DONE.md, WO-2041 and
WO-935). ffmpeg is never run: the volume readers are replaced. URLs and cue
text are synthetic scaffolding.
"""

import sys
from pathlib import Path

import pytest

from app.platforms import coverage_check, media_probe
from app.platforms.coverage_check import recording_is_silent, silence_sample_points
from archive.db import crud

_SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import transcribe_backlog_locally as tbl  # noqa: E402

_MEDIA = "https://archive-stream.granicus.com/x/wo2051.mp4/playlist.m3u8"
_PAGE = "https://example.org/meeting/1"


@pytest.fixture(autouse=True)
def _check_on(monkeypatch):
    # tests/conftest.py switches the check off suite-wide.
    monkeypatch.setenv("RTR_SILENCE_CHECK", "1")


def _volumes(monkeypatch, *, at=lambda url, start: -87.0, first_chunk=-87.0):
    """`at(url, start)` answers each sample; `first_chunk` the local chunk."""
    calls = []

    async def _sample(media_url, *, start, source_page_url, duration=30.0):
        calls.append((media_url, start))
        return at(media_url, start)

    async def _chunk(path):
        return True, first_chunk

    monkeypatch.setattr(media_probe, "sample_mean_volume_db", _sample)
    monkeypatch.setattr(media_probe, "_mean_volume_db", _chunk)
    return calls


async def _check(duration=6_000.0, **kwargs):
    return await recording_is_silent(
        _MEDIA, duration_seconds=duration, source_page_url=_PAGE, **kwargs
    )


# --- where it samples ---------------------------------------------------------


@pytest.mark.parametrize("duration, count", [(600, 5), (1_500, 5), (14_400, 48)])
def test_at_least_five_samples_never_more_than_five_minutes_apart(duration, count):
    points = silence_sample_points(duration)
    assert len(points) == count
    ordered = [0.0, *sorted(points), float(duration)]
    assert max(b - a for a, b in zip(ordered, ordered[1:])) <= 300.0
    # The middle is read first.
    assert abs(points[0] - duration / 2) <= duration / count


# --- the rule -----------------------------------------------------------------


@pytest.mark.parametrize("db", [-87.0, -63.0])
async def test_silent_everywhere_is_silent(monkeypatch, db):
    calls = _volumes(monkeypatch, at=lambda u, s: db)
    assert await _check() is True
    assert len(calls) == 20


async def test_sound_ends_the_check_at_the_first_sample(monkeypatch):
    calls = _volumes(monkeypatch, at=lambda u, s: -38.0)
    assert await _check() is False
    assert len(calls) == 1


async def test_a_first_chunk_with_sound_costs_no_request(monkeypatch):
    calls = _volumes(monkeypatch, first_chunk=-38.0)
    assert await _check(first_chunk_path=Path("chunk_0.mp3")) is False
    assert calls == []


async def test_a_silent_wait_before_the_meeting_is_not_a_silent_recording(monkeypatch):
    _volumes(monkeypatch, at=lambda u, s: -87.0 if s < 5_500 else -30.0)
    assert await _check(first_chunk_path=Path("chunk_0.mp3")) is False


async def test_a_short_meeting_in_hours_of_dead_air_is_found(monkeypatch):
    # 20 minutes of speech in a 4-hour file. Five even samples (24, 72, 120,
    # 168 and 216 minutes) would all miss it.
    _volumes(monkeypatch, at=lambda u, s: -30.0 if 60 <= s <= 1_260 else -87.0)
    assert await _check(14_400.0) is False


async def test_one_unreadable_sample_is_not_silence(monkeypatch):
    _volumes(monkeypatch, at=lambda u, s: None if s > 5_500 else -87.0)
    assert await _check() is False


@pytest.mark.parametrize("duration", [None, 0, -1.0])
async def test_no_known_length_is_no_finding(monkeypatch, duration):
    calls = _volumes(monkeypatch)
    assert await _check(duration) is False
    assert calls == []


async def test_an_error_or_no_media_is_no_finding(monkeypatch):
    def _boom(url, start):
        raise RuntimeError("ffmpeg vanished")

    _volumes(monkeypatch, at=_boom)
    assert await _check() is False
    _volumes(monkeypatch)
    assert (
        await recording_is_silent(None, duration_seconds=600, source_page_url=_PAGE)
        is False
    )


async def test_the_switch_turns_it_off(monkeypatch):
    calls = _volumes(monkeypatch)
    monkeypatch.setenv("RTR_SILENCE_CHECK", "0")
    assert await _check() is False
    assert calls == []


async def test_a_multi_clip_meeting_samples_every_clip(monkeypatch):
    plan = [
        {"media_url": "a.mp4", "start": 0.0, "duration": 900.0},
        {"media_url": "b.mp4", "start": 900.0, "duration": 900.0},
    ]
    calls = _volumes(monkeypatch)
    assert await _check(1_800.0, chunk_plan=plan) is True
    assert {url for url, _ in calls} == {"a.mp4", "b.mp4"}
    # Offsets are inside each clip, not on the meeting's timeline.
    assert all(start < 900 for _, start in calls)
    # Sound in the second clip only.
    _volumes(monkeypatch, at=lambda u, s: -30.0 if u == "b.mp4" else -87.0)
    assert await _check(1_800.0, chunk_plan=plan) is False


def test_the_two_copies_of_the_note_match():
    assert coverage_check.NO_SOUND_WARNING == crud.NO_SOUND_WARNING


# --- the cloud worker ---------------------------------------------------------


class _Engine:
    def __init__(self, segments=()):
        self.calls = 0
        self._segments = list(segments)

    async def transcribe_chunk(self, path):
        self.calls += 1
        return self._segments


async def _run_worker(monkeypatch, engine, *, chunk_index=0, partial=(), plan=None):
    import worker.main as wm
    from app.platforms.base import UnsupportedPlatformError

    async def _claim():
        return {
            "job_id": 2051,
            "chunk_index": chunk_index,
            "source_url": _PAGE,
            "platform": "granicus",
            "media_url": _MEDIA,
            "total_chunks": 2,
            "chunk_size_seconds": 900,
            "probed_duration_seconds": 1_800.0,
            "chunk_plan": plan,
            "partial_segments": list(partial),
        }

    def _no_finder(platform):
        raise UnsupportedPlatformError("not re-resolved in this test")

    async def _extract(media_url, *, out_path, **kw):
        out_path.write_bytes(b"chunk")
        return True, None

    reports = []

    async def _report(job_id, **kwargs):
        reports.append(kwargs)
        return {"status": "completed", "transcript_version_id": 1}

    async def _noop(job_id):
        pass

    monkeypatch.setattr(wm.crud, "claim_next_chunk", _claim)
    monkeypatch.setattr(wm, "get_finder", _no_finder)
    monkeypatch.setattr(wm, "extract_chunk_audio", _extract)
    monkeypatch.setattr(wm.crud, "report_chunk_result", _report)
    monkeypatch.setattr(wm, "_send_completion_email", _noop)
    assert await wm.process_next_chunk(engine) is True
    (report,) = reports
    return report


async def test_worker_ends_a_silent_job_without_transcribing(monkeypatch):
    _volumes(monkeypatch)
    engine = _Engine()
    report = await _run_worker(monkeypatch, engine)
    assert report["success"] is True and report["recording_silent"] is True
    assert engine.calls == 0


async def test_worker_transcribes_when_there_is_sound(monkeypatch):
    calls = _volumes(monkeypatch, first_chunk=-38.0)
    engine = _Engine([{"start": 1.0, "end": 2.0, "text": "Call to order."}])
    report = await _run_worker(monkeypatch, engine)
    assert "recording_silent" not in report
    assert engine.calls == 1 and calls == []


async def test_worker_marks_a_finished_job_with_no_speech_only_when_silent(monkeypatch):
    _volumes(monkeypatch)
    report = await _run_worker(monkeypatch, _Engine(), chunk_index=1)
    assert report["recording_silent"] is True
    # Music, or a voice filter that is too strict: sound, but no words.
    _volumes(monkeypatch, at=lambda u, s: -25.0)
    report = await _run_worker(monkeypatch, _Engine(), chunk_index=1)
    assert "recording_silent" not in report


async def test_worker_never_checks_a_finished_job_that_has_speech(monkeypatch):
    calls = _volumes(monkeypatch)
    speech = [{"start": 1.0, "end": 2.0, "text": "Call to order."}]
    report = await _run_worker(monkeypatch, _Engine(), chunk_index=1, partial=speech)
    assert "recording_silent" not in report
    assert calls == []


# --- the Archive --------------------------------------------------------------


async def _job(name, duration=2_700, chunk_plan=None):
    url = f"https://wo2051{name}.granicus.com/MediaPlayer.php?clip_id=1"
    media = f"https://archive-stream.granicus.com/x/wo2051{name}.mp4"
    job = await crud.create_transcription_job(
        payload={
            "platform": "granicus",
            "external_id": f"granicus:wo2051{name}",
            "source_url": url,
            "title": "Regular Meeting",
            "date": "2026-12-01",
            "jurisdiction": "Yazoo City, MS",
            "video_url": media,
            "video_format": "mp4",
            "segments": [],
            "transcript_warnings": [],
            "agenda_items": [],
        },
        input_url_normalized=url,
        requester_email="wo2051@example.com",
        media_url=media,
        media_kind="video",
        probed_duration_seconds=duration,
        chunk_size_seconds=900,
        skip_confirmation=True,
        **({"chunk_plan": chunk_plan} if chunk_plan else {}),
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    return job


async def _default_version(job):
    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    return next(v for v in page["versions"] if v["is_default"])


async def test_a_silent_report_finishes_the_job_and_marks_the_page():
    job = await _job("a")
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=[], recording_silent=True
    )
    assert result["status"] == "completed"  # chunk 1 of 3
    version = await _default_version(job)
    assert version["segments"] == []
    assert version["transcript_warnings"] == [crud.NO_SOUND_WARNING]


async def test_a_silent_multi_clip_job_finishes_too():
    plan = [
        {"media_url": "a.mp4", "start": 0.0, "duration": 900.0},
        {"media_url": "b.mp4", "start": 900.0, "duration": 900.0},
    ]
    job = await _job("b", 1_800, plan)
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=[], recording_silent=True
    )
    assert result["status"] == "completed"


async def test_a_page_already_marked_keeps_one_note():
    job = await _job("c")
    await crud.record_youtube_video_status(
        slug=job["meeting_page_slug"], transcript_marker=crud.NO_SOUND_WARNING
    )
    await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=[], recording_silent=True
    )
    version = await _default_version(job)
    assert version["transcript_warnings"] == [crud.NO_SOUND_WARNING]


async def test_an_empty_job_that_was_not_silent_gets_no_note():
    job = await _job("d", 900)
    await crud.report_chunk_result(job["job_id"], success=True, shifted_segments=[])
    assert (await _default_version(job))["transcript_warnings"] == []


# --- the local script ---------------------------------------------------------


async def _run_script(monkeypatch, tmp_path, engine):
    from app.platforms.models import ResolvedMeeting

    class _Finder:
        async def resolve(self, url):
            return ResolvedMeeting(
                platform="granicus",
                source_url=_PAGE,
                video_url=_MEDIA,
                video_format="m3u8",
            )

    async def _probe(video_url, *, source_page_url):
        return 1_800.0

    async def _extract(*args, **kwargs):
        return True, None

    monkeypatch.setattr(tbl, "PARTIAL_PROGRESS_DIR", tmp_path / "partial")
    monkeypatch.setattr(tbl, "get_finder", lambda platform: _Finder())
    monkeypatch.setattr(tbl, "probe_duration", _probe)
    monkeypatch.setattr(tbl, "extract_chunk_audio", _extract)
    return await tbl.transcribe_meeting(
        engine, _PAGE, "granicus", chunk_size_seconds=900
    )


async def test_script_does_not_transcribe_a_silent_recording(monkeypatch, tmp_path):
    _volumes(monkeypatch)
    engine = _Engine()
    result = await _run_script(monkeypatch, tmp_path, engine)
    assert result["ok"] is False and result["silent"] is True
    assert engine.calls == 0


async def test_script_calls_no_speech_with_sound_an_ordinary_empty_result(
    monkeypatch, tmp_path
):
    _volumes(monkeypatch, first_chunk=-25.0, at=lambda u, s: -25.0)
    engine = _Engine()
    result = await _run_script(monkeypatch, tmp_path, engine)
    assert engine.calls == 2
    assert result == {
        "ok": False,
        "reason": "transcription produced no usable segments",
    }


@pytest.mark.parametrize("dry_run", [False, True])
async def test_script_marks_the_page_unless_dry_run(monkeypatch, dry_run):
    async def _silent(*args, **kwargs):
        return dict(tbl.SILENT_RECORDING_RESULT)

    posts = []

    async def _request(session, method, url, *, label, **kwargs):
        posts.append((method, url, kwargs["json"]))
        return {}

    monkeypatch.setenv("ARCHIVE_BASE_URL", "https://archive.example")
    monkeypatch.setattr(tbl, "transcribe_meeting", _silent)
    monkeypatch.setattr(tbl, "_request_json", _request)
    out = await tbl.process_one(
        None,
        _Engine(),
        {"slug": "yazoo-1", "source_url_normalized": _PAGE},
        dry_run=dry_run,
        chunk_seconds_override=900,
    )
    assert out["status"] == "skipped" and "no sound" in out["detail"]
    assert posts == (
        []
        if dry_run
        else [
            (
                "POST",
                "https://archive.example/internal/pages/yazoo-1/video-status",
                {"transcript_marker": crud.NO_SOUND_WARNING},
            )
        ]
    )


async def test_script_survives_a_page_that_does_not_exist(monkeypatch):
    async def _request(*args, **kwargs):
        raise RuntimeError("no-sound note failed (404)")

    monkeypatch.setattr(tbl, "_request_json", _request)
    assert "not marked" in await tbl._mark_no_sound(None, "https://example.org/x")

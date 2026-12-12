"""extract_chunk_audio_splitting_on_timeout(): a chunk that times out is
cut in half and retried as smaller pieces (job 14228, 2026-12-11).

The real case: Sandown NH's Cablecast file
(http://173.209.96.235/store-3/2486-Board-of-Selectmen-9-14-2026-v2/vod.mp4,
1.6 GB, 1080p, 4.62 Mbit/s) served at ~780 KB/s. A 450 s chunk took 283 s
to extract against a 120 s budget, so the cloud worker failed it 3 times;
90 s pieces all worked in a local re-run (measured from the office Mac,
2026-12-11). See the block comment above the function in media_probe.py.

These tests are SYNTHETIC: the extractor is a fake that "times out" for
any window longer than a set length, standing in for that slow server.
The timeout string is extract_chunk_audio()'s own real message. The one
test that joins pieces uses real ffmpeg on generated tone audio, only to
prove the concat step produces one decodable file of the right length.
"""

import shutil
import subprocess

import pytest

from app.platforms import media_probe
from app.platforms.media_probe import (
    extract_chunk_audio_splitting_on_timeout,
    is_timeout_reason,
)

TIMEOUT = "ffmpeg timed out after 120s (source likely slow or rate-limited)"


def _fake_extract(max_ok_seconds, calls, *, write=None, other_error=None):
    async def _extract(
        media_url, *, start, duration, source_page_url, out_path, is_final_chunk=False
    ):
        calls.append((start, duration, is_final_chunk))
        if other_error:
            return False, other_error
        if duration > max_ok_seconds:
            return False, TIMEOUT
        if write:
            write(out_path, duration)
        else:
            out_path.write_bytes(b"x")
        return True, None

    return _extract


def test_is_timeout_reason():
    assert is_timeout_reason(TIMEOUT)
    assert not is_timeout_reason(None)
    assert not is_timeout_reason("remote server returned HTTP 5xx")


async def test_success_first_time_makes_one_call(tmp_path):
    calls = []
    ok, reason = await extract_chunk_audio_splitting_on_timeout(
        "http://example.org/vod.mp4",
        start=900.0,
        duration=450.0,
        source_page_url="http://example.org/show/1",
        out_path=tmp_path / "c.mp3",
        extract=_fake_extract(1000, calls),
    )
    assert (ok, reason) == (True, None)
    assert calls == [(900.0, 450.0, False)]


async def test_timeout_halves_until_pieces_fit(tmp_path, monkeypatch):
    joined = []

    async def _concat(parts, out_path):
        joined.append([p.name for p in parts])
        out_path.write_bytes(b"joined")
        return True, None

    monkeypatch.setattr(media_probe, "_concat_audio", _concat)
    calls = []
    # Sandown's shape: a 450 s window that times out, pieces of ~112 s fit.
    ok, reason = await extract_chunk_audio_splitting_on_timeout(
        "http://example.org/vod.mp4",
        start=0.0,
        duration=450.0,
        source_page_url="http://example.org/show/1",
        out_path=tmp_path / "c.mp3",
        extract=_fake_extract(120, calls),
    )
    assert (ok, reason) == (True, None)
    windows = [(s, d) for s, d, _ in calls]
    assert windows == [
        (0.0, 450.0),
        (0.0, 225.0),
        (0.0, 112.5),
        (112.5, 112.5),
        (225.0, 225.0),
        (225.0, 112.5),
        (337.5, 112.5),
    ]
    # Pieces cover the window exactly, in order, with no gap or overlap.
    assert len(joined) == 3
    # Temporary piece files are removed.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["c.mp3"]


async def test_only_last_piece_of_final_chunk_is_final(tmp_path, monkeypatch):
    async def _concat(parts, out_path):
        out_path.write_bytes(b"joined")
        return True, None

    monkeypatch.setattr(media_probe, "_concat_audio", _concat)
    calls = []
    await extract_chunk_audio_splitting_on_timeout(
        "http://example.org/vod.mp4",
        start=2700.0,
        duration=200.0,
        source_page_url="http://example.org/show/1",
        out_path=tmp_path / "c.mp3",
        is_final_chunk=True,
        extract=_fake_extract(120, calls),
    )
    assert calls == [
        (2700.0, 200.0, True),
        (2700.0, 100.0, False),
        (2800.0, 100.0, True),
    ]


async def test_stops_at_the_floor_and_keeps_the_timeout_reason(tmp_path):
    calls = []
    ok, reason = await extract_chunk_audio_splitting_on_timeout(
        "http://example.org/vod.mp4",
        start=0.0,
        duration=450.0,
        source_page_url="http://example.org/show/1",
        out_path=tmp_path / "c.mp3",
        extract=_fake_extract(10, calls),  # nothing ever fits
    )
    assert not ok
    assert reason.startswith(TIMEOUT)
    assert "split into smaller pieces, still failed" in reason
    # Never asks for a piece shorter than the 60 s floor.
    assert min(d for _, d, _ in calls) >= 60
    assert sorted(p.name for p in tmp_path.iterdir()) == []


async def test_a_non_timeout_failure_is_not_split(tmp_path):
    calls = []
    ok, reason = await extract_chunk_audio_splitting_on_timeout(
        "http://example.org/vod.mp4",
        start=0.0,
        duration=450.0,
        source_page_url="http://example.org/show/1",
        out_path=tmp_path / "c.mp3",
        extract=_fake_extract(1000, calls, other_error="HTTP error 404 Not Found"),
    )
    assert (ok, reason) == (False, "HTTP error 404 Not Found")
    assert len(calls) == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_pieces_join_into_one_file_of_the_full_length(tmp_path):
    def _tone(out_path, duration):
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
                "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
                str(out_path),
            ],
            check=True,
        )  # fmt: skip

    calls = []
    out = tmp_path / "c.mp3"
    ok, reason = await extract_chunk_audio_splitting_on_timeout(
        "http://example.org/vod.mp4",
        start=0.0,
        duration=240.0,
        source_page_url="http://example.org/show/1",
        out_path=out,
        extract=_fake_extract(120, calls, write=_tone),
    )
    assert (ok, reason) == (True, None)
    decodable, _vol, seconds = await media_probe._decode_stats(out)
    assert decodable
    assert abs(seconds - 240.0) < 1.0

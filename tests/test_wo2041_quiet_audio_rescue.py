"""WO-2041: a quiet mono downmix gets rescued by the left channel or by
another audio track, in both the per-chunk path (extract_chunk_audio())
and the whole-file path (extract_full_audio()).

Two real fixtures, cut 2026-12-18 from the office Mac (8 s each, audio
only, re-encoded to small AAC; the volumes below were re-measured on the
cut files):

* tests/fixtures/quiet_audio/newberlin_phase_8s.m4a -- New Berlin WI
  board of appeals, cpmedia.azureedge.net/newberlinwi/983050c281.mp4 at
  600 s. Its two channels are phase-inverted: the averaged mono mix reads
  -90.3 dB, the left channel alone -29.0 dB.
* tests/fixtures/quiet_audio/chabot_two_tracks_8s.m4a -- Chabot-Las
  Positas CCD, reflect-chabot.cablecast.tv/store-5/18519-Clip0012-v2/
  vod.mp4 at 1,500 s, both audio tracks kept. Track 0 reads -91.0 dB
  (digital silence), track 1 -29.6 dB.

The real-ffmpeg tests skip where ffmpeg/ffprobe are missing. The mocked
tests are synthetic (a fake media_probe._run) and cover the branches the
real files do not: a loud source is never re-pulled, and a failed re-pull
keeps the first file.
"""

import json
import shutil
from pathlib import Path

import pytest

from app.platforms import media_probe

FIXTURES = Path(__file__).parent / "fixtures" / "quiet_audio"
NEW_BERLIN = FIXTURES / "newberlin_phase_8s.m4a"
CHABOT = FIXTURES / "chabot_two_tracks_8s.m4a"
PAGE = "https://example.org/meeting"

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed on this machine",
)


def _no_sample_offset(monkeypatch):
    # The fixtures are 8 s long, so the whole-file sample starts at 0 and
    # covers them; a third of the way in would leave under 6 s to read.
    monkeypatch.setattr(media_probe, "_VARIANT_SAMPLE_SECONDS", 8.0)

    async def _tracks(url, *, source_page_url, _real=media_probe.probe_audio_tracks):
        channels, _duration = await _real(url, source_page_url=source_page_url)
        return channels, None

    monkeypatch.setattr(media_probe, "probe_audio_tracks", _tracks)


# --- real ffmpeg on the real fixtures -------------------------------------


@needs_ffmpeg
async def test_real_tracks_are_counted():
    assert (await media_probe.probe_audio_tracks(str(CHABOT), source_page_url=PAGE))[
        0
    ] == [2, 2]
    assert (
        await media_probe.probe_audio_tracks(str(NEW_BERLIN), source_page_url=PAGE)
    )[0] == [2]


@needs_ffmpeg
@pytest.mark.parametrize("fixture", [NEW_BERLIN, CHABOT], ids=["phase", "track"])
async def test_real_chunk_is_rescued(fixture, tmp_path):
    out = tmp_path / "chunk.mp3"
    ok, reason = await media_probe.extract_chunk_audio(
        str(fixture),
        start=0,
        duration=8,
        source_page_url=PAGE,
        out_path=out,
        is_final_chunk=True,
    )
    assert (ok, reason) == (True, None)
    _decodable, volume, _seconds = await media_probe._decode_stats(out)
    assert volume > -40, volume


@needs_ffmpeg
@pytest.mark.parametrize("fixture", [NEW_BERLIN, CHABOT], ids=["phase", "track"])
async def test_real_full_audio_is_rescued(fixture, tmp_path, monkeypatch):
    _no_sample_offset(monkeypatch)
    out = tmp_path / "full.mp3"
    ok, reason = await media_probe.extract_full_audio(
        str(fixture), source_page_url=PAGE, out_path=out
    )
    assert (ok, reason) == (True, None)
    _decodable, volume, seconds = await media_probe._decode_stats(out)
    assert volume > -40, volume
    assert seconds and seconds > 7
    # the temporary files are gone; only the cache file is left
    assert [p.name for p in tmp_path.iterdir()] == ["full.mp3"]


# --- which choices are tried ----------------------------------------------


def test_variants_skip_the_track_ffmpeg_already_read():
    left = media_probe._LEFT_CHANNEL_ARGS
    assert media_probe._audio_variants([2], include_left=True) == [left]
    assert media_probe._audio_variants([2], include_left=False) == []
    # two stereo tracks: ffmpeg reads track 0, so only track 1 is tried
    assert media_probe._audio_variants([2, 2], include_left=False) == [
        media_probe._track_args(1),
        media_probe._track_args(1, left=True),
    ]
    # more channels wins ffmpeg's pick, so track 1 is the one skipped
    maps = [
        a[1]
        for a in media_probe._audio_variants([2, 6, 2], include_left=False)
        if a[0] == "-map"
    ]
    assert maps == ["0:a:0", "0:a:0", "0:a:2", "0:a:2"]


# --- synthetic: a fake _run ------------------------------------------------


class _FakeRun:
    """Extractions write a file holding their audio args; volumedetect
    answers from `volumes` keyed by a word in those args."""

    def __init__(self, volumes, *, tracks=(2,), fail_repull=False):
        self.volumes = volumes
        self.tracks = tracks
        self.fail_repull = fail_repull
        self.calls = []

    def _volume_for(self, args_text):
        for key, db in self.volumes.items():
            if key in args_text:
                return db
        return self.volumes["mono"]

    async def __call__(self, *args, timeout=None):
        self.calls.append(args)
        if args[0] == "ffprobe":
            body = {
                "streams": [
                    {"index": i, "channels": c} for i, c in enumerate(self.tracks)
                ],
                "format": {"duration": "2400.0"},
            }
            return 0, json.dumps(body).encode(), b""
        if "volumedetect" in args:
            text = Path(args[args.index("-i") + 1]).read_text()
            db = self._volume_for(text)
            return 0, b"", f"time=00:00:08.00\nmean_volume: {db} dB\n".encode()
        out = Path(args[-1])
        if self.fail_repull and out.name.endswith(".variant.mp3"):
            return 1, b"", b"Server returned 404 Not Found\n"
        out.write_text(" ".join(args[args.index("-vn") + 1 :]))
        return 0, b"", b""


async def test_loud_full_audio_is_not_sampled_or_re_pulled(monkeypatch, tmp_path):
    fake = _FakeRun({"mono": -22.0})
    monkeypatch.setattr(media_probe, "_run", fake)
    ok, _ = await media_probe.extract_full_audio(
        "https://cdn.example.org/a.mp4",
        source_page_url=PAGE,
        out_path=tmp_path / "f.mp3",
    )
    assert ok
    # the pull, then one local volume read: nothing else
    assert len(fake.calls) == 2 and "volumedetect" in fake.calls[1]


async def test_quiet_full_audio_re_pulls_with_the_left_channel(monkeypatch, tmp_path):
    fake = _FakeRun({"c0=c0": -30.0, "mono": -90.0})
    monkeypatch.setattr(media_probe, "_run", fake)
    out = tmp_path / "f.mp3"
    ok, _ = await media_probe.extract_full_audio(
        "https://cdn.example.org/a.mp4", source_page_url=PAGE, out_path=out
    )
    assert ok
    assert "pan=mono|c0=c0" in out.read_text()
    sample = next(c for c in fake.calls if "-ss" in c)
    assert sample[sample.index("-ss") + 1] == "800.0"  # a third of 2,400 s


async def test_failed_re_pull_keeps_the_first_file(monkeypatch, tmp_path):
    fake = _FakeRun({"c0=c0": -30.0, "mono": -90.0}, fail_repull=True)
    monkeypatch.setattr(media_probe, "_run", fake)
    out = tmp_path / "f.mp3"
    ok, reason = await media_probe.extract_full_audio(
        "https://cdn.example.org/a.mp4", source_page_url=PAGE, out_path=out
    )
    assert (ok, reason) == (True, None)
    assert "pan" not in out.read_text()
    assert not (tmp_path / "f.variant.mp3").exists()


async def test_genuinely_quiet_full_audio_stays_as_it_is(monkeypatch, tmp_path):
    fake = _FakeRun({"mono": -90.0}, tracks=(2,))
    monkeypatch.setattr(media_probe, "_run", fake)
    out = tmp_path / "f.mp3"
    ok, _ = await media_probe.extract_full_audio(
        "https://cdn.example.org/a.mp4", source_page_url=PAGE, out_path=out
    )
    assert ok
    assert "pan" not in out.read_text()
    # one sample (left channel) and no second full pull
    assert sum(1 for c in fake.calls if c[0] == "ffmpeg" and "-ss" not in c) == 3

"""WO-2089 (Ryan, 2026-12-30): "let's assume the vimeo page will human check
and skip straight to vimeo audio", for governments we add in depth.

A gov_id listed in the drip's depth_gov_ids.txt is never "covered" for the
Vimeo Whisper lanes, and its pages skip the caption read. Sebastopol CA and
its pages are real (read from the live Archive and the Vimeo drip log on
2026-12-30: its 2026-01-06 page has a good transcript, and the Vimeo lane
marked the 2026-12-01 and 2026-11-17 pages GATED, "its government is
covered"). The drip harness and its fakes are WO-2035's."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402
from tests.test_youtube_drip_wo2035 import (  # noqa: E402
    HAMBURG,
    HAMBURG_BOT,
    HAMBURG_COVER,
    WORKED,
    _item,
    _ok,
    _setup,
    _ticks,
)

SEBASTOPOL = "us:place:0670770"
SEB_COVER = "city-of-sebastopol-ca-2026-01-06-city-council-meeting-january-6-2026"
SEB_DEC = "sebastopol-ca-2026-12-01-city-council-meeting-december-1-2026"
SEB_NOV = "sebastopol-ca-2026-11-17-city-council-meeting-november-17-2026"


def _depth(tmp_path, *gov_ids):
    (tmp_path / yd.DEPTH_GOV_IDS_FILENAME).write_text(
        "# Bay Area depth\n" + "\n".join(gov_ids) + "\n"
    )


def test_load_depth_gov_ids_reads_lines_and_ignores_comments(tmp_path):
    path = tmp_path / yd.DEPTH_GOV_IDS_FILENAME
    assert yd.load_depth_gov_ids(path) == set()  # no file: none
    path.write_text(f"# depth\n\n{SEBASTOPOL}  # Sebastopol CA\n")
    assert yd.load_depth_gov_ids(path) == {SEBASTOPOL}


def test_depth_page_skips_captions_and_is_queued_despite_coverage(
    tmp_path, monkeypatch
):
    drip, clock, calls, results, fetches = _setup(
        tmp_path,
        monkeypatch,
        coverage={SEBASTOPOL: [SEB_COVER]},
        wanted=[_item(SEB_DEC, SEBASTOPOL)],
        captions=lambda p: ("needs_audio", "human check, no captions", WORKED),
    )
    _depth(tmp_path, SEBASTOPOL)
    d = drip.state.data
    _ticks(drip, clock, tmp_path, [clock.now])
    assert fetches["captions"] == 0  # no Vimeo request for the caption read
    assert d["vimeo_done"][SEB_DEC] == "needs_audio"
    assert [p["slug"] for p in d["vimeo_audio_queue"]] == [SEB_DEC]
    assert d["vimeo_audio_queue"][0]["whisper_only"] is True
    assert d.get("vimeo_audio_dropped", {}) == {}


def test_depth_pages_still_go_to_whisper_one_at_a_time(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(
        tmp_path, monkeypatch, coverage={SEBASTOPOL: [SEB_COVER]}
    )
    _depth(tmp_path, SEBASTOPOL)
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item(SEB_DEC, SEBASTOPOL), _item(SEB_NOV, SEBASTOPOL)]
    results[SEB_DEC] = [(_ok(SEB_DEC), WORKED)]
    results[SEB_NOV] = [(_ok(SEB_NOV), WORKED)]
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 300, t0 + 600])
    # Neither is dropped for the covered January page; the second waits
    # (held) until the first ends, then runs.
    assert calls == [SEB_DEC, SEB_NOV]
    assert d.get("vimeo_audio_dropped", {}) == {}


def test_other_governments_keep_the_covered_rule(tmp_path, monkeypatch):
    drip, clock, calls, results, fetches = _setup(
        tmp_path,
        monkeypatch,
        coverage={HAMBURG: [HAMBURG_COVER], SEBASTOPOL: [SEB_COVER]},
        wanted=[_item(HAMBURG_BOT, HAMBURG)],
        captions=lambda p: ("needs_audio", "human check, no captions", WORKED),
    )
    _depth(tmp_path, SEBASTOPOL)
    d = drip.state.data
    _ticks(drip, clock, tmp_path, [clock.now])
    assert fetches["captions"] == 1
    assert d["vimeo_audio_queue"] == []
    assert d["vimeo_audio_dropped"] == {HAMBURG_BOT: f"covered by {HAMBURG_COVER}"}


def test_a_page_whisper_already_tried_is_not_queued_again(tmp_path, monkeypatch):
    drip, clock, calls, results, fetches = _setup(
        tmp_path,
        monkeypatch,
        coverage={SEBASTOPOL: [SEB_COVER]},
        wanted=[_item(SEB_DEC, SEBASTOPOL)],
    )
    _depth(tmp_path, SEBASTOPOL)
    d = drip.state.data
    d["vimeo_audio_done"] = {SEB_DEC: "skipped"}
    _ticks(drip, clock, tmp_path, [clock.now])
    assert d["vimeo_done"][SEB_DEC] == "needs_audio"
    assert d["vimeo_audio_queue"] == []

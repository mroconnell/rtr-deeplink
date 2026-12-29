"""WO-2075: the captions lane never judges a page as "no gov_id" just
because the Archive's transcription-backlog read has not listed it yet.

Real case: on 2026-12-28 the feed lane made
carignan-qc-2026-08-05-s-ance-du-conseil-5-ao-t-2026 at 15:36:19
(fed_pages.csv: gov_id ca:csd:2457010, Carignan QC). The captions lane
checked it at 15:39:49, the cached backlog read did not list the new slug,
and its French track was rejected "(gov_id=None)" and sent to Whisper.

These tests are synthetic: the page rows, the backlog read and the caption
fetch are stubbed (no Archive, no YouTube). The slug, gov_id and video id
are Carignan's real values. They run the real fetch_youtube_transcripts
process_one() and page_gov_id()."""

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import fetch_youtube_transcripts as fetch  # noqa: E402
from scripts import youtube_drip as yd  # noqa: E402

CARIGNAN = "carignan-qc-2026-08-05-s-ance-du-conseil-5-ao-t-2026"
CARIGNAN_GOV = "ca:csd:2457010"
OTHER = "some-older-page"  # synthetic second page, already in the backlog


def _page(slug, video="2mJ_4cr-GaM"):
    return {
        "slug": slug,
        "platform": "youtube",
        "source_url_normalized": f"youtube.com/watch?v={video}",
        "video_url": f"https://www.youtube.com/watch?v={video}",
    }


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A drip with the captions lane, the Archive and YouTube stubbed.
    `w["backlog"]` is what the next backlog read returns; `w["fetched"]`
    records (video_id, expected languages) for each caption fetch."""
    w = {"backlog": {OTHER: None}, "reads": 0, "fetched": []}
    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=True,
        lanes=("captions", "audio"),
        audio_per_day=3,
        spacing=100.0,
        model_size=None,
        cpu_threads=None,
    )
    drip._audio_coverage = (time.time(), {}, {})
    drip.state.data["prefer"] = [CARIGNAN]
    w["drip"] = drip
    w["wanted"] = [_page(CARIGNAN), _page(OTHER, "AAAAAAAAAAA")]

    async def wanted(session):
        return w["wanted"]

    async def read_backlog(session):
        w["reads"] += 1
        return dict(w["backlog"])

    def fetch_transcript(video_id, expected_languages=frozenset()):
        w["fetched"].append((video_id, expected_languages))
        return [{"start": 0.0, "end": 2.0, "text": "Bonsoir."}], "fr"

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    monkeypatch.setattr(fetch, "_fetch_gov_ids", read_backlog)
    monkeypatch.setattr(fetch, "_gov_id_cache", {"at": 0.0, "by_slug": {}})
    monkeypatch.setattr(fetch, "_gov_id_waiting", {})
    monkeypatch.setattr(
        fetch.YouTubeAssetFinder, "check_permanent_failure", lambda v: (None, None)
    )
    monkeypatch.setattr(fetch, "fetch_transcript", fetch_transcript)
    return w


def _turn(w):
    return asyncio.run(w["drip"].lane_captions(None))


def test_a_page_not_in_the_backlog_yet_is_deferred_and_the_lane_moves_on(world):
    drip = world["drip"]
    touched, override = _turn(world)
    data = drip.state.data
    # Carignan: no YouTube request, no result, no strike, still preferred.
    assert CARIGNAN not in data["captions_done"]
    assert CARIGNAN not in data.get("captions_detail", {})
    assert f"captions|{CARIGNAN}" not in data["strikes"]
    assert data["prefer"] == [CARIGNAN]
    assert CARIGNAN in data["captions_gov_wait"]
    assert data["audio_queue"] == []
    # The lane went on to the next page in the same turn.
    assert world["fetched"] == [("AAAAAAAAAAA", frozenset())]
    assert data["captions_done"] == {OTHER: "skipped"}  # dry run
    assert touched is True and override is None
    assert world["reads"] == 1


def test_the_deferred_page_is_judged_as_quebec_once_the_backlog_lists_it(world):
    drip = world["drip"]
    world["wanted"] = [_page(CARIGNAN)]
    assert _turn(world) == (False, None)  # deferred; nothing else to do
    # Inside the minute: no new backlog read, still deferred.
    assert _turn(world) == (False, None)
    assert world["reads"] == 1
    assert world["fetched"] == []
    # A minute later the backlog lists it with its real gov_id.
    world["backlog"] = {CARIGNAN: CARIGNAN_GOV}
    fetch._gov_id_cache["at"] -= fetch.GOV_ID_MISS_REFRESH_SECONDS + 1
    assert _turn(world) == (True, None)
    assert world["reads"] == 2
    assert world["fetched"] == [("2mJ_4cr-GaM", frozenset({"fr"}))]
    data = drip.state.data
    assert data["captions_done"][CARIGNAN] == "skipped"  # dry run would push
    assert "language=fr" in data["captions_detail"][CARIGNAN]
    assert data["captions_gov_wait"] == {}
    assert data["prefer"] == []


def test_the_feed_lanes_gov_id_is_used_without_waiting(world):
    drip = world["drip"]
    world["wanted"] = [_page(CARIGNAN)]
    yd.remember_fed_gov_id(drip.state.data, CARIGNAN, CARIGNAN_GOV)
    assert _turn(world) == (True, None)
    assert world["fetched"] == [("2mJ_4cr-GaM", frozenset({"fr"}))]
    assert drip.state.data["fed_gov_ids"] == {}
    assert drip.state.data["captions_gov_wait"] == {}


def test_a_page_that_never_appears_is_judged_unknown_after_the_cap(world):
    drip = world["drip"]
    world["wanted"] = [_page(CARIGNAN)]
    _turn(world)
    assert world["fetched"] == []
    drip.state.data["captions_gov_wait"][CARIGNAN] -= fetch.GOV_ID_WAIT_MAX_SECONDS
    fetch._gov_id_cache["at"] -= fetch.GOV_ID_MISS_REFRESH_SECONDS + 1
    assert _turn(world) == (True, None)
    assert world["fetched"] == [("2mJ_4cr-GaM", frozenset())]
    assert CARIGNAN in drip.state.data["captions_done"]
    assert drip.state.data["captions_gov_wait"] == {}


def test_a_wait_for_a_page_no_longer_wanted_is_dropped(world):
    drip = world["drip"]
    drip.state.data["captions_gov_wait"] = {"gone-page": time.time()}
    _turn(world)
    assert "gone-page" not in drip.state.data["captions_gov_wait"]


def test_the_deferral_detail_matches_no_caption_reason_rule():
    # A deferral must never be read as a fact about the video.
    assert yd.classify_caption_detail(fetch.GOV_ID_PENDING_DETAIL) == ("other", False)


def test_remember_fed_gov_id_keeps_only_the_newest():
    data = {}
    for i in range(yd.FED_GOV_IDS_KEEP + 3):
        yd.remember_fed_gov_id(data, f"s{i}", "ca:csd:2457010")
    assert len(data["fed_gov_ids"]) == yd.FED_GOV_IDS_KEEP
    assert "s0" not in data["fed_gov_ids"]
    assert f"s{yd.FED_GOV_IDS_KEEP + 2}" in data["fed_gov_ids"]

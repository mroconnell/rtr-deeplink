"""WO-2084 (audio downloads spread over the day, Google-redirect tails on
lead addresses) and WO-2085 (title lookups as YouTube gate turns).

The Woodland JUSD address below is the real lead line that the drip read as
a block 12 times between 2026-12-17 and 2026-12-29. The yt-dlp payloads are
synthetic but use the field names yt-dlp returns (title, upload_date,
channel, channel_url)."""

import asyncio
import csv
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402
from scripts import youtube_leads_fetch as ylf  # noqa: E402

WOODLAND = (
    "https://www.youtube.com/user/WoodlandJUSD/videos&sa=D&source=docs"
    "&ust=1664844291026674&usg=AOvVaw219v72jVPXtL1ONhxNgeLt"
)


def test_clean_lead_url_drops_google_redirect_tail():
    assert (
        yd.clean_lead_url(WOODLAND)
        == "https://www.youtube.com/user/WoodlandJUSD/videos"
    )
    mv = (
        "https://www.youtube.com/channel/UC8AiQb2KFD1nCmR5rLoHj8Q/videos&sa=D"
        "&ust=1577115008169000&usg=AFQjCNE_mdCk3NOBYmOauowNrzBidI3I8w"
    )
    assert yd.clean_lead_url(mv) == (
        "https://www.youtube.com/channel/UC8AiQb2KFD1nCmR5rLoHj8Q/videos"
    )


def test_clean_lead_url_leaves_ordinary_addresses_alone():
    for url in (
        "https://www.youtube.com/@CityofPortsmouth/streams",
        "https://www.youtube.com/watch?v=Booh1JyLvSg&list=PL123",
        "https://youtu.be/vykvgMjsZlY",
    ):
        assert yd.clean_lead_url(url) == url


def test_audio_spread_wait():
    now = 1_000_000.0
    assert yd.audio_spread_wait(0.0, now, 6) == 0.0  # first download of a run
    assert yd.audio_spread_wait(now - 3600, now, 6) == 3 * 3600  # 4 h gap
    assert yd.audio_spread_wait(now - 5 * 3600, now, 6) == 0.0
    assert yd.audio_spread_wait(now, now, 0) == 0.0


def _drip(tmp_path, lanes=("captions", "feed", "audio", "leads"), spread=True):
    state = yd.State(tmp_path / "state.json")
    return yd.Drip(
        state,
        dry_run=False,
        lanes=lanes,
        audio_per_day=6,
        spacing=100.0,
        model_size=None,
        cpu_threads=None,
        audio_spread=spread,
    )


def test_audio_lane_waits_out_the_spread(tmp_path):
    drip = _drip(tmp_path)
    drip.state.data["audio_last_download_at"] = time.time() - 60
    touched, override = asyncio.run(drip.lane_audio(None))
    assert (touched, override) == (False, None)
    assert "spread out" in drip._wait_notes["audio"]
    assert drip._wake_at and drip._wake_at[0] > time.time() + 3 * 3600


def test_audio_spread_is_off_unless_asked(tmp_path):
    drip = _drip(tmp_path, spread=False)
    drip.state.data["audio_last_download_at"] = time.time() - 60
    asyncio.run(drip.lane_audio(None))
    assert "spread out" not in drip._wait_notes.get("audio", "")


def test_titles_todo_reads_ids_and_links_once_in_order():
    lines = [
        "# comment",
        "0PKMZYg9wGA",
        "https://www.youtube.com/watch?v=r977bdgqmC4",
        "",
        "0PKMZYg9wGA",
        "not-an-id",
        "https://youtu.be/IQkbjrVAFwo",
    ]
    assert yd.titles_todo(lines, {"r977bdgqmC4"}) == ["0PKMZYg9wGA", "IQkbjrVAFwo"]


def _titles_paths(tmp_path, monkeypatch, ids):
    q = tmp_path / "titles_queue.txt"
    q.write_text("\n".join(ids) + "\n")
    monkeypatch.setattr(yd, "TITLES_QUEUE_PATH", q)
    monkeypatch.setattr(yd, "TITLES_RESULTS_PATH", tmp_path / "titles_results.csv")
    return tmp_path / "titles_results.csv"


def test_titles_lane_writes_one_row_per_turn(tmp_path, monkeypatch):
    out = _titles_paths(tmp_path, monkeypatch, ["0PKMZYg9wGA", "aUwCUUKr4ck"])
    replies = {
        "0PKMZYg9wGA": (
            {
                "title": "Beavercreek Township Board of Zoning Appeals - 16 September 2026",
                "upload_date": "20260917",
                "channel": "Beavercreek Township",
                "channel_url": "https://www.youtube.com/channel/UCx",
            },
            None,
        ),
        "aUwCUUKr4ck": (None, "DEAD"),
    }
    calls = []

    def fake_dump(url, playlist_end=12):
        calls.append(url)
        return replies[url.rsplit("=", 1)[1]]

    monkeypatch.setattr(ylf, "yt_dump", fake_dump)
    drip = _drip(tmp_path)
    assert asyncio.run(drip.lane_titles(None)) == (True, None)
    assert len(calls) == 1  # one video per turn
    assert asyncio.run(drip.lane_titles(None)) == (True, None)
    assert asyncio.run(drip.lane_titles(None)) == (False, None)  # queue done
    rows = list(csv.DictReader(out.open()))
    assert [r["video_id"] for r in rows] == ["0PKMZYg9wGA", "aUwCUUKr4ck"]
    assert rows[0]["upload_date"] == "2026-09-17"
    assert rows[0]["channel"] == "Beavercreek Township"
    assert rows[1]["error"] == "DEAD"


def test_titles_lane_block_keeps_the_video_and_pauses(tmp_path, monkeypatch):
    out = _titles_paths(tmp_path, monkeypatch, ["rWRJ7DX0n-Y"])
    monkeypatch.setattr(ylf, "yt_dump", lambda url, playlist_end=12: (None, "BLOCK"))
    drip = _drip(tmp_path)
    touched, override = asyncio.run(drip.lane_titles(None))
    assert touched and override and override > 0
    assert drip.state.data["blocked_until"] > time.time()
    assert not out.exists()  # not consumed: tried again after the block


def test_titles_lane_runs_before_leads_and_only_in_the_youtube_process(tmp_path):
    drip = _drip(tmp_path)
    names = []

    async def fake(name):
        names.append(name)
        return False, None

    for name in (
        "lane_captions",
        "lane_feed",
        "lane_audio",
        "lane_titles",
        "lane_leads",
    ):
        setattr(drip, name, lambda s, n=name: fake(n))
    asyncio.run(drip.tick(None, tmp_path / "daily.csv"))
    assert names.index("lane_titles") < names.index("lane_leads")

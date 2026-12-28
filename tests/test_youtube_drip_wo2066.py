"""WO-2066: leads that lost their page get one more read, from a list in the
repo (scripts/youtube_leads_retry.csv). No network."""

import json

import pytest

import scripts.youtube_drip as yd
import scripts.youtube_leads_fetch as leads
from tests.test_youtube_drip_wo2063 import GOV, OLD, RECENT, VID, VID2, _Lane, _page

ONE = "https://www.youtube.com/@one"
TWO = "https://www.youtube.com/@two"
NO_OWNER = "[NO-OWNER] www.youtube.com is a shared, multi-government host"


def _retry_lane(tmp_path, monkeypatch, lines, **kw):
    """Both ordinary leads are done; `lines` are (gov_id, lead_url, read_url)."""
    lane = _Lane(tmp_path, monkeypatch, **kw)
    lane.progress.write_text(json.dumps({"done_urls": [ONE, TWO], "passed_govs": []}))
    path = tmp_path / "retry.csv"
    path.write_text(
        "# a comment\ngov_id,lead_url,read_url,why\n"
        + "".join(f"{','.join(x)},because\n" for x in lines)
    )
    monkeypatch.setattr(yd, "LEADS_RETRY_CSV", path)
    lane.rows, lane.skips = [], []
    lane.picks = {"streams": VID, "videos": VID2, "@one": VID, "@two": VID2}
    process = leads.process_row

    def spy(row, wait, owners, skip_video=None):
        lane.rows.append(row)
        lane.skips.append(skip_video)
        return process(row, wait, owners)

    monkeypatch.setattr(leads, "process_row", spy)
    return lane


def test_a_retry_reads_its_own_address_once(tmp_path, monkeypatch):
    lane = _retry_lane(
        tmp_path, monkeypatch, [(GOV, ONE, f"{ONE}/streams")], page=_page(day=OLD)
    )
    assert lane.turn() is True
    assert lane.rows[0]["channel_url"] == f"{ONE}/streams"
    assert lane.rows[0]["kind"] == "channel"  # from the lead itself
    assert lane.turn() is False
    progress = json.loads(lane.progress.read_text())
    assert progress["done_retries"] == [f"{GOV}|{ONE}/streams"]
    assert progress["done_urls"] == [ONE, TWO]
    assert json.loads(lane.results.read_text())["retry"] is True


def test_new_leads_go_before_retries(tmp_path, monkeypatch):
    lane = _retry_lane(
        tmp_path, monkeypatch, [(GOV, ONE, f"{ONE}/streams")], page=_page(day=OLD)
    )
    lane.progress.write_text(json.dumps({"done_urls": [ONE], "passed_govs": []}))
    lane.turn(), lane.turn()
    assert lane.checked == ["@two", "streams"]
    assert lane.skips[0] is None and lane.skips[1] is not None


def test_the_second_address_is_left_once_the_first_gave_a_page(tmp_path, monkeypatch):
    lines = [(GOV, ONE, f"{ONE}/streams"), (GOV, ONE, f"{ONE}/videos")]
    lane = _retry_lane(tmp_path, monkeypatch, lines, page=_page(day=RECENT))
    assert lane.turn() is True
    assert lane.turn() is False
    assert lane.checked == ["streams"]


def test_a_covered_government_and_a_removed_lead_are_not_retried(tmp_path, monkeypatch):
    lines = [(GOV, "https://www.youtube.com/@gone", ONE)]
    assert _retry_lane(tmp_path, monkeypatch, lines).turn() is False
    lines = [(GOV, ONE, f"{ONE}/streams")]
    assert _retry_lane(tmp_path, monkeypatch, lines, archive=[_page()]).turn() is False


@pytest.mark.parametrize(
    "result, again",
    [
        (NO_OWNER, True),
        ("[FAIL] ingest failed: x (ingest failed (502): <!DOCTYPE html>\n", True),
        ("[FAIL] ingest failed: x (ingest failed (409): gov_id mismatch", False),
        ('[FAIL] x (ingest failed (400): {"detail":"unknown gov_id"', True),
        ("[FAIL] ingest failed: x (ingest failed (400): bad url", False),
        ("[SKIP] resolve raised: x is gone", False),
        ("[OK] x -> /m/x", False),
        (None, False),
    ],
)
def test_a_video_the_site_never_judged_is_added_again(
    tmp_path, monkeypatch, result, again
):
    assert yd.worth_another_try(result) is again
    lane = _retry_lane(
        tmp_path, monkeypatch, [(GOV, ONE, f"{ONE}/streams")], page=_page()
    )
    lane.drip.state.data["fed"][f"https://youtu.be/{VID}"] = result
    lane.turn()
    assert lane.added == ([leads.watch_url(VID)] if again else [])


def test_a_retry_passes_over_old_and_tried_videos(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch)
    lane.drip.state.data["fed"].update(
        {f"https://youtu.be/{VID}": "[OK] x", f"https://youtu.be/{VID2}": NO_OWNER}
    )
    skip = lane.drip._retry_skips()
    assert skip(VID, "Council Meeting")
    assert not skip(VID2, "Council Meeting")
    assert skip(VID2, f"Council Meeting {OLD}")
    assert not skip(VID2, f"Council Meeting {RECENT}")


def test_skip_video_gives_the_next_meeting_of_the_channel(monkeypatch):
    dump = {
        "channel": "Village of Lakemore",
        "entries": [
            {"id": VID, "title": "Lakemore Village Council Meeting 3/4/2020"},
            {"id": VID2, "title": "Lakemore Village Council Meeting"},
        ],
    }
    monkeypatch.setattr(leads, "yt_dump", lambda *a, **k: (dump, None))
    row = {
        "channel_url": f"{ONE}/streams",
        "gov_id": GOV,
        "government": "Lakemore village",
        "state": "OH",
        "kind": "channel",
    }
    v = leads.process_row(row, skip_video=lambda vid, title: vid == VID)
    assert v.picked_video_url == leads.watch_url(VID2)
    v = leads.process_row(row, skip_video=lambda vid, title: True)
    assert (v.verdict, v.picked_video_url) == ("no-meetings-on-channel", None)


def test_a_playlist_filed_as_a_channel_is_read_as_a_playlist(monkeypatch):
    read = []
    monkeypatch.setattr(
        leads, "yt_dump", lambda url, **k: (read.append(url), (None, "x"))[1]
    )
    url = "https://www.youtube.com/playlist?list=PLO7Mqfvx9dEJU5zoFIglhQvs7HyimlMfn"
    leads.process_row({"channel_url": url, "gov_id": GOV, "kind": "channel"})
    leads.process_row({"channel_url": ONE, "gov_id": GOV, "kind": "channel"})
    assert read == [url, f"{ONE}/videos"]


@pytest.mark.parametrize(
    "title, day",
    [
        ("CHS School Committee Meeting 12.14.26", "2026-12-14"),
        ("09 09 26 Council Meeting", "2026-09-09"),
        ("Séance Conseil de ville Lac Sergent 20211018", "2021-10-18"),
        ("Meeting 45.99.26", None),
    ],
)
def test_title_day_reads_dots_spaces_and_run_together_dates(title, day):
    assert yd.title_day(title) == day


SECOND_BATCH = (
    yd.LEADS_RETRY_CSV.parent.parent
    / "reports/wo2066_leads_retry/live_tab_second_batch.csv"
)


@pytest.mark.parametrize("path", [yd.LEADS_RETRY_CSV, SECOND_BATCH])
def test_the_lists_in_the_repo_are_well_formed(path):
    import csv

    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(x for x in f if not x.startswith("#")))
    assert rows
    assert len({(r["gov_id"], r["read_url"]) for r in rows}) == len(rows)
    for r in rows:
        assert r["gov_id"] and r["lead_url"]
        assert leads.single_video_id(r["read_url"]) or leads.listing_kind(r["read_url"])

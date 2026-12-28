"""WO-2063: a lead's meeting must be one real video that belongs to the lead's
own government, and a government is passed only when the Archive has a page.

Synthetic: no network and no YouTube. Titles, channel names and addresses are
real ones from the drip's own leads results of 2026-09-25 to 2026-12-28
(reports/drip_handoff_2026-12-28_lead-owner-check on PR #2368); the yt-dlp
dumps are cut down to the fields the code reads."""

import asyncio
import json
from datetime import date, timedelta

import pytest

import scripts.feed_tier3_auto_transcription as feed_mod
import scripts.youtube_drip as yd
import scripts.youtube_leads_fetch as leads
from app.utils.gov_registry.registry import Government, government_for_id
from scripts.youtube_leads_judge import assess_candidate
from scripts.youtube_leads_owner import (
    kind_conflict,
    pick_problem,
    title_names_government,
)

VID = "dQw4w9WgXcQ"
VID2 = "s9svHSOKhNM"
WATCH = f"https://www.youtube.com/watch?v={VID}"


def _gov(name, gov_type="municipality", state="OH", gov_id="us:place:9999999"):
    return Government(gov_id=gov_id, gov_name=name, gov_type=gov_type, state=state)


VILLAGE = _gov("Lakemore village")
TOWN = _gov("Fort White town", state="FL")
COUNTY = _gov("Becker County", "county", "MN", "us:county:27005")
DISTRICT = _gov(
    "Pearland Independent School District", "school_district", "TX", "us:sd:4834440"
)


# -- which government a title names -------------------------------------------


@pytest.mark.parametrize(
    "title,gov",
    [
        ("Village of Lakemore Council Meeting     AUGUST    3   2026", VILLAGE),
        ("Part 2 = Town of Fort White Town Council Meeting April 20th, 2026", TOWN),
        ("Pearland ISD Board Meeting - September 8th, 2026", DISTRICT),
        ("Becker County Board of Commissioners 9/1/2026", COUNTY),
        (
            "Séance extraordinaire - 17 février 2022 - Municipalité de "
            "Mont-Saint-Michel",
            _gov("Mont-Saint-Michel", state="QC", gov_id="ca:csd:2479000"),
        ),
        ("Kansas City City Council 9/1/2026", _gov("Kansas City city", state="MO")),
    ],
)
def test_title_names_the_government_and_its_kind(title, gov):
    assert title_names_government(title, gov)


@pytest.mark.parametrize(
    "title,gov",
    [
        ("Town Council April Meeting", TOWN),  # no name
        ("Lakemore Meeting 8/3/2026", VILLAGE),  # no kind
        ("Becker City Council 9/1/2026", COUNTY),  # the city, not the county
        ("Becker County Board 9/1/2026", _gov("Becker city", state="MN")),
        ("Louisville City Council", _gov("St. Louisville village")),
        ("St. Louisville City Council", _gov("Louisville city")),
        ("North Andover Town Meeting, Town of North Andover", _gov("Andover town")),
        ("Union Council 9/1/2026 City Council", _gov("Union city")),
        # the council is named first, so it is the council's meeting
        (
            "7/6/26 City Council Joint Work Session with the Dallas School Board",
            _gov("Dallas School District 2", "school_district", "OR", "us:sd:4103860"),
        ),
        # Texas has two districts of this name
        (
            "Edgewood ISD- Regular Board Meeting: 9-15-2026",
            _gov(
                "Edgewood Independent School District",
                "school_district",
                "TX",
                "us:sd:4818150",
            ),
        ),
    ],
)
def test_title_does_not_name_the_government(title, gov):
    assert not title_names_government(title, gov)


@pytest.mark.parametrize(
    "title,gov",
    [
        ("Town of Aurora Town Board Live Stream", _gov("Aurora village", state="NY")),
        ("Conneaut School Board, Sept  16, 2026", _gov("Conneaut city")),
        ("Westborough School Committee Meeting", _gov("Westborough town", state="MA")),
        ("Board of Supervisors Meeting - March 8, 2018", DISTRICT),
        ("Spring Hill, TN Planning Commission", _gov("Spring Hill city", state="MN")),
    ],
)
def test_a_title_naming_another_kind_or_state_is_a_conflict(title, gov):
    assert kind_conflict(title, gov)


def test_no_conflict_when_the_kind_is_its_own_or_only_a_place_word():
    assert kind_conflict("Amenia Town Hall, Regular Meeting", VILLAGE) is None
    assert kind_conflict("City Council and County Commission", COUNTY) is None
    assert kind_conflict("City Council 9/1/2026", _gov("Union city")) is None


# -- pick_problem --------------------------------------------------------------


def _problem(title, channel, gov, tier="medium", owners=(), confirmed=False):
    return pick_problem(
        title=title,
        channel_title=channel,
        gov=gov,
        identity_tier=tier,
        other_owners=owners,
        confirmed_by_person=confirmed,
    )


@pytest.mark.parametrize(
    "title,channel,gov_id",
    [
        # the four wrong pages of 2026-12-28 that started this
        ("Senate Floor Session", "Minnesota Senate Media", "us:county:27005"),
        ("Board of Adjustment - 10 Sep 2026", "Stearns County MN", "us:place:2761888"),
        ("Metro Council Meeting", "Louisville Metro Council", "us:place:3969526"),
        (
            "October 29, 2025 - Indiana Bail And Release Commission Meeting",
            "Indiana Department of Insurance",
            "us:place:1813492",
        ),
    ],
)
def test_an_unrecognised_channel_does_not_pass_on_its_own(title, channel, gov_id):
    gov = government_for_id(gov_id)
    assert gov is not None
    assert _problem(title, channel, gov, tier="needs-human")


def test_a_recognised_channel_of_another_kind_is_refused():
    victor = _gov("Victor village", state="NY")
    title = "Board Meeting 9/14/2026"
    assert "town" in _problem(title, "Town of Victor", victor, "strong")
    assert _problem(title, "Meetings @TownofVictorNY", victor, "strong")
    assert _problem(title, "Village of Victor", victor, "strong") is None


def test_a_channel_the_archive_files_elsewhere_is_refused_unless_the_title_names_us():
    owners = {"us:place:3900001"}
    assert "us:place:3900001" in _problem(
        "Council Meeting 8/3/2026", "Lakemore", VILLAGE, "strong", owners
    )
    named = "Village of Lakemore Council Meeting 8/3/2026"
    assert _problem(named, "Shared TV", VILLAGE, "needs-human", owners) is None


def test_a_person_confirmed_channel_passes_but_not_another_bodys_meeting():
    assert _problem("Meeting 8/3", "Shared", VILLAGE, "strong", {"x"}, True) is None
    assert _problem("School Board 8/3", "Shared", VILLAGE, "strong", (), True)


# -- one real video ------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=None",
        "https://www.youtube.com/watch?v=PL0tZR4I3AOK8D8Lj5T3p76KE7-54ImQDJ",
        "https://www.youtube.com/watch?v=PLZAs7LAMr4Xo",
        "https://www.youtube.com/playlist?list=PLSrO_bBGRF8W6M3cnDkzOjS485Cx6VTz4",
        "https://www.youtube.com/embed/videoseries?list=PLSrO_bBGRF8W6M3cnDk",
        "https://youtube.com/@townofnewburghboardmeetings?si=pafSP4F81fVDEyXE",
        "http://www.youtube.com/TxHist",
        "https://www.youtube.com/channel/UC7X7aBKcMKGq04z6JAc3f1w",
        "",
    ],
)
def test_addresses_that_are_not_one_video(url):
    assert leads.single_video_id(url) is None


def test_real_video_addresses():
    # an 11-character id may start like a playlist's
    assert leads.single_video_id("https://www.youtube.com/watch?v=UUH4FYztke8")
    assert leads.single_video_id(f"https://www.YouTube.com/embed/{VID}?si=x") == VID
    assert leads.watch_url(VID) == WATCH
    assert leads.watch_url(None) is None


def test_featured_and_playlists_tabs_are_read_as_the_videos_tab():
    base = "https://www.youtube.com/@TownOfJewettNY"
    for tab in ("", "/featured", "/playlists", "/videos"):
        assert leads.channel_videos_url(base + tab) == base + "/videos"


# -- process_row ---------------------------------------------------------------


def _row(kind, url, gov_id="us:place:3941454", name="Lakemore village"):
    return {
        "channel_url": url,
        "gov_id": gov_id,
        "government": name,
        "state": "OH",
        "kind": kind,
        "source_wo": "WO-281",
    }


def _process(monkeypatch, row, dump, owners=None):
    asked = []

    def fake_dump(url, playlist_end=12):
        asked.append(url)
        return dump, None

    monkeypatch.setattr(leads, "yt_dump", fake_dump)
    return leads.process_row(row, None, owners), asked


def _listing(channel, *entries, **kw):
    return {
        "channel": channel,
        "channel_id": "UC7X7aBKcMKGq04z6JAc3f1w",
        "entries": [{"id": i, "title": t} for i, t in entries],
        **kw,
    }


def test_a_weak_single_video_needs_a_human(monkeypatch):
    dump = {"id": VID, "title": "Town Council 9/1/2026", "channel": "WCTV"}
    v, _ = _process(monkeypatch, _row("single_video", WATCH), dump)
    assert (v.verdict, v.picked_video_url) == ("needs-human", None)


def test_a_weak_single_video_passes_when_its_title_names_the_government(monkeypatch):
    dump = {
        "id": VID,
        "title": "Village of Lakemore Council Meeting AUGUST 3 2026",
        "channel": "WCTV",
    }
    url = f"https://www.youtube.com/watch?v={VID}&list=PLHHeq0HaZOSfEhCYytkhAng"
    v, asked = _process(monkeypatch, _row("single_video", url), dump)
    assert (v.verdict, v.picked_video_url) == ("pass", WATCH)
    assert asked == [WATCH]  # without the list, which yt-dlp would read instead


def test_a_playlist_filed_as_a_video_is_looked_into(monkeypatch):
    url = "https://www.youtube.com/playlist?list=PLSrO_bBGRF8W6M3cnDkzOjS485Cx6VTz4"
    dump = _listing(
        "Village of Lakemore",
        (VID, "Council Meeting 9/1/2026"),
        title="Council Meetings",
        id="PLSrO_bBGRF8W6M3cnDkzOjS485Cx6VTz4",
    )
    v, asked = _process(monkeypatch, _row("single_video", url), dump)
    assert asked == [url]
    assert (v.verdict, v.picked_video_url) == ("pass", WATCH)


def test_a_listing_of_playlists_gives_no_pick(monkeypatch):
    dump = _listing(
        "Village of Lakemore",
        (None, "Council Meetings"),
        ("PL0tZR4I3AOK8D8Lj5T3p76KE7-54ImQDJ", "2026 Council Meetings"),
    )
    url = "https://www.youtube.com/@villageoflakemore/playlists"
    v, _ = _process(monkeypatch, _row("channel", url), dump)
    assert (v.verdict, v.picked_video_url) == ("needs-human", None)


def test_a_shared_channel_gives_only_the_video_that_names_the_government(monkeypatch):
    dump = _listing(
        "Neighborhood TV",
        (VID, "City Council Meeting 9/1/2026"),
        (VID2, "Village of Lakemore Council Meeting AUGUST 3 2026"),
    )
    v, _ = _process(monkeypatch, _row("channel", "https://www.youtube.com/@tv"), dump)
    assert v.verdict == "pass"
    assert v.picked_video_url.endswith(VID2)


def test_a_channel_filed_under_another_government_needs_a_human(monkeypatch):
    seen = []

    def owners(channel_id, handle):
        seen.append((channel_id, handle))
        return {"us:cousub:3915341440"}

    dump = _listing(
        "Village of Lakemore",
        (VID, "Council Meeting 9/1/2026"),
        uploader_id="@LakemoreTV",
    )
    row = _row("channel", "https://www.youtube.com/@LakemoreTV")
    v, _ = _process(monkeypatch, row, dump, owners)
    assert v.verdict == "needs-human"
    assert "us:cousub:3915341440" in v.reason
    assert seen == [("UC7X7aBKcMKGq04z6JAc3f1w", "@LakemoreTV")]
    v, _ = _process(monkeypatch, row, dump, lambda *a: set())
    assert v.verdict == "pass"


# -- not a meeting -------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Veterans Day Assembly 11-11-2026",
        "OVMS 8th Grade Awards Assembly 2026",
        "CHS School Board Tour",
        "D64 Board Profile: Rachel Georgakis",
        "School Board Appreciation 2023",
        "OSD Board Meeting Recap: September 10, 2026",
        "Running for School Board",
        "Get On Board",
        "HALO WEEK 2026 - DHS Student Council",
    ],
)
def test_clear_non_meetings(title):
    for kind in ("school_district", "municipality"):
        assert assess_candidate(title, gov_kind=kind).bucket == "not-a-meeting"


@pytest.mark.parametrize(
    "title",
    [
        "March 12, 2025 Assembly Meeting",
        "Town Council Meeting 5/20/25 (Full Video)",
        "2026 Village Council Retreat - Village Vision 2040",
        "Carbon County Commissioners' Meeting with Election and Retirement Board",
    ],
)
def test_real_meetings_still_count(title):
    assert assess_candidate(title, gov_kind="municipality").bucket == "meeting"


# -- the lane ------------------------------------------------------------------

NOW = date.today()
RECENT = (NOW - timedelta(days=30)).isoformat()
OLD = (NOW - timedelta(days=800)).isoformat()
GOV = "us:place:3941454"


def _page(gov=GOV, day=RECENT, **kw):
    return {"slug": "x", "gov_id": gov, "date": day, **kw}


class _Lane:
    """The lane with two leads of one government, a faked add and Archive."""

    def __init__(self, tmp_path, monkeypatch, *, archive=(), add="[OK]", page=None):
        self.queue = tmp_path / "queue.txt"
        self.buffer = tmp_path / "buffer.txt"
        self.progress = tmp_path / "progress.json"
        self.results = tmp_path / "results.jsonl"
        leads_csv = tmp_path / "leads.csv"
        leads_csv.write_text(
            "channel_url,gov_id,government,state,kind\n"
            f"https://www.youtube.com/@one,{GOV},Lakemore village,OH,channel\n"
            f"https://www.youtube.com/@two,{GOV},Lakemore village,OH,channel\n"
        )
        for name, value in {
            "LEADS_QUEUE_CSV": leads_csv,
            "LEADS_PROGRESS_PATH": self.progress,
            "LEADS_RESULTS_PATH": self.results,
            "LOCAL_LEADS_QUEUE_BUFFER": self.buffer,
            "QUEUE_FILE": self.queue,
        }.items():
            monkeypatch.setattr(yd, name, value)
        self.archive, self.checked, self.added = list(archive), [], []
        self.picks = {"@one": VID, "@two": VID2}
        self.pick_url = None

        async def fake_index(session, **kw):
            index = yd.LeadsIndex()
            for p in self.archive:
                index.note_page(p)
            return index

        async def fake_lookup(session, slug):
            return page

        async def fake_push(session, url, src, gov_id, **kw):
            self.added.append(url)
            return f"{add} {url} -> /m/x"

        def fake_process(row, wait, owners):
            name = row["channel_url"].rsplit("/", 1)[-1]
            self.checked.append(name)
            return leads.Verdict(
                row["channel_url"],
                GOV,
                "Lakemore village",
                "channel",
                "pass",
                "ok",
                picked_video_url=self.pick_url or leads.watch_url(self.picks[name]),
            )

        monkeypatch.setattr(yd, "fetch_leads_index", fake_index)
        monkeypatch.setattr(yd, "lookup_recent_page", fake_lookup)
        monkeypatch.setattr(feed_mod, "_push_if_has_video", fake_push)
        monkeypatch.setattr(leads, "process_row", fake_process)
        self.drip = yd.Drip(
            yd.State(tmp_path / "state.json"),
            dry_run=False,
            lanes=("leads",),
            audio_per_day=3,
            spacing=0.0,
            model_size=None,
            cpu_threads=None,
            jitter=0.0,
        )

    def turn(self):
        return asyncio.run(self.drip.lane_leads(None))[0]

    def passed(self):
        return json.loads(self.progress.read_text())["passed_govs"]


def test_a_page_with_a_recent_meeting_passes_the_government(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch, page=_page())
    assert lane.turn() is True
    assert lane.passed() == [GOV]
    assert lane.turn() is False  # the second lead is not needed
    assert lane.checked == ["@one"]


@pytest.mark.parametrize(
    "add,page",
    [
        ("[SKIP] reject-short: 40s", None),  # refused
        ("[OK]", _page(day=OLD)),  # a meeting over 2 years old
        ("[OK]", _page(day=None)),  # a page with no date
        ("[OK]", _page(gov="us:place:0000001")),  # filed under someone else
    ],
)
def test_without_a_recent_page_the_next_lead_is_tried(tmp_path, monkeypatch, add, page):
    lane = _Lane(tmp_path, monkeypatch, add=add, page=page)
    assert lane.turn() is True
    assert lane.passed() == []
    assert lane.turn() is True
    assert lane.checked == ["@one", "@two"]
    assert lane.turn() is False  # each lead once


def test_an_old_passed_entry_reopens_by_itself(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch, archive=[_page(day=OLD)], page=_page())
    lane.progress.write_text(json.dumps({"done_urls": [], "passed_govs": [GOV]}))
    assert lane.turn() is True
    assert lane.checked == ["@one"]


def test_a_government_the_archive_covers_is_skipped(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch, archive=[_page()])
    assert lane.turn() is False
    assert lane.checked == []


def test_a_failed_add_waits_in_the_buffer_and_is_not_added_twice(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch, add="[FAIL] ingest 500")
    assert lane.turn() is True
    assert lane.passed() == []
    assert lane.buffer.read_text().startswith(leads.watch_url(VID))
    assert lane.turn() is False  # it waits, so no other lead is tried
    # `advance` moves the line to the queue: still waiting
    lane.queue.write_text(lane.buffer.read_text())
    lane.buffer.unlink()
    assert lane.turn() is False
    # the feed lane tried it and it was refused: the next lead gets its turn
    lane.drip.state.data["fed"][leads.watch_url(VID)] = "[SKIP] reject-dead"
    assert lane.turn() is True
    assert lane.checked == ["@one", "@two"]


def test_a_video_already_tried_or_waiting_is_not_added_again(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch)
    lane.drip.state.data["fed"][f"https://youtu.be/{VID}?si=x"] = "[SKIP] dead"
    lane.queue.write_text(f"https://www.youtube.com/embed/{VID2}\t\tus:place:0000001\n")
    lane.turn()
    lane.turn()
    assert lane.added == []
    said = [json.loads(x)["add_result"] for x in lane.results.read_text().splitlines()]
    assert said == ["already tried", "already waiting"]


def test_the_lane_never_adds_an_address_that_is_not_a_video(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch)
    lane.pick_url = "https://www.youtube.com/watch?v=None"
    assert lane.turn() is True
    assert lane.added == [] and not lane.buffer.exists()
    assert lane.passed() == []


def test_a_page_that_cannot_be_read_back_makes_the_list_read_again(
    tmp_path, monkeypatch
):
    lane = _Lane(tmp_path, monkeypatch, page=None)
    assert lane.turn() is True
    assert lane.drip._leads_index is None
    lane.archive.append(_page())
    assert lane.turn() is False


def test_no_archive_list_means_the_lane_waits(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch)

    async def down(session, **kw):
        raise OSError("down")

    monkeypatch.setattr(yd, "fetch_leads_index", down)
    assert lane.turn() is False
    assert lane.checked == []


def test_leads_index_owners_and_consolidated_ids():
    index = yd.LeadsIndex()
    index.note_page(_page(video_channel_id="UC1", video_channel="@LakemoreTV"))
    index.note_page(_page(gov="rtr:unknown:www.youtube.com", video_channel_id="UC1"))
    assert index.other_owners("us:place:1", "UC1", None) == {GOV}
    assert index.other_owners("us:place:1", None, "@lakemoretv") == {GOV}
    assert index.other_owners(GOV, "UC1", "@LakemoreTV") == set()
    # Davidson County and Nashville are one government
    index.note_page(_page(gov="us:place:4752006"))
    assert index.covered("us:county:47037")


def test_fetch_leads_index_reads_every_page_of_the_list(monkeypatch):
    from scripts import fetch_youtube_transcripts as fetch

    monkeypatch.setattr(fetch, "_base_url", lambda: "http://archive.test")
    monkeypatch.setattr(fetch, "_headers", lambda: {})
    bodies = {
        0: {"pages": [_page()], "next_after_id": 7},
        7: {"pages": [_page(gov="us:place:2")], "next_after_id": None},
    }

    class Reply:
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

    class Session:
        def get(self, url, params, **kw):
            assert "has_transcript" not in params
            return Reply(bodies[params["after_id"]])

    index = asyncio.run(yd.fetch_leads_index(Session()))
    assert index.covered(GOV) and index.covered("us:place:2")


def test_an_undated_page_is_dated_from_the_picked_title(tmp_path, monkeypatch):
    """213 real pages of 2026-12-28 had no date and no title of their own."""
    lane = _Lane(tmp_path, monkeypatch, archive=[_page(day=None, video_url=WATCH)])
    pick = {"picked_video_url": f"https://youtu.be/{VID}?si=x"}

    def log(title):
        lane.drip._leads_index = None
        lane.results.write_text(
            json.dumps({**pick, "picked_title": title}) + "\n{cut short"
        )

    log(f"Board of Selectmen Meeting {NOW.isoformat()}")
    assert lane.turn() is False
    log("assemblée 5 mai 2020")
    assert lane.turn() is True
    assert lane.checked == ["@one"]


def test_title_day():
    assert yd.title_day("Board of Selectmen Meeting 9/21/26") == "2026-09-21"
    assert yd.title_day("Séance ordinaire du 14 février 2022") == "2022-02-14"
    assert yd.title_day("Séance ordinaire de février 2022") == "2022-12-31"
    assert yd.title_day("Township Of Assiginack Council Meeting") is None

"""app/utils/meeting_dates.py. Titles marked "real" are Archive titles; the
transcript lines are synthetic wording unless marked real."""

from datetime import date

import pytest

from app.utils.meeting_dates import (
    best_meeting_date,
    file_name_date,
    spoken_date,
    title_date,
)

TODAY = date(2026, 12, 28)


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Oklahoma City Council Meeting - August 4, 2026", "2026-08-04"),  # real
        ("Finance committee meeting 8-24-26", "2026-08-24"),  # real, Harvey IL
        ("Pacifica City Council 8-24-26", "2026-08-24"),  # real, Pacifica CA
        ("8/17/26 City Council Meeting", "2026-08-17"),  # real, Dallas OR
        ("2024-03-19 Town Board Meeting", "2024-03-19"),  # real, TelVue
        ("2020 3 16", "2020-03-16"),  # real, WO-277
        ("City Council - 5.6.2025", "2025-05-06"),  # real, TelVue
        ("Council Aug. 25th, 2026", "2026-08-25"),
        ("Council 25 August 2026", "2026-08-25"),
        ("City Council Meeting", None),
        ("Council February 30, 2026", None),
        ("Workshop August 4, 2026 and August 5, 2026", None),
        ("Fiscal Year 2026-27 Budget", None),
        ("Resolution 12-34-56", None),
        ("Council May 4, 2099", None),
        # All real, from the 2026-12-28 Archive check.
        ("20180517 SRC Meeting", "2018-05-17"),
        ("Planning Board Meeting 9\u221523\u221526", "2026-09-23"),
        ("MI Board of State Canvassers 26-09-25", "2026-09-25"),
        ("Boone Town Council Meeting - Sept. 23_ 2026", "2026-09-23"),
        ("cm011226", "2026-01-12"),
        ("Electoral Board Hearing 011723", "2023-01-17"),
        ("171205", "2017-12-05"),
        ("City of Covington_City Council_7-7-26", "2026-07-07"),
        ("2021-04-21 CCM REG.mp4", "2021-04-21"),
        ("City Council 2025 09 16", "2025-09-16"),
        ("citycommission060909", None),  # June 9 or September 9
        ("Planning Commission Meeting - RESCHEDULED FROM JUNE 3, 2025", None),
        ("Council Meetings Archive 2006 \u2013 May 18, 2021", None),
        # A Fremont CA Granicus feed item, 2026: the same date twice.
        ("CCMeeting7/28/2026 - Jul 28, 2026", "2026-07-28"),
        ("Jul 28 2026 - Jul 28, 2026", "2026-07-28"),
        ("7/28/2026 - Aug 4, 2026", None),
        ("Planning Commission - 8/12/2026 1:00:00 AM", None),
        ("First Ward Community Resource Mtg: February 2026", None),
        ("Resolution No. 011226", None),
        ("Town Council Meeting 02 23 21", "2021-02-23"),  # real, 2026-12-28
        ("Town Council Meeting 02 23 2021", "2021-02-23"),
        ("Emergency Board Meeting 1 11 2021", "2021-01-11"),  # real
        # Synthetic: numbers that are not a date.
        ("Lots 1 11 2021", None),
        ("Board Meeting 1 11 21", None),
        ("Meeting 10 11 12", None),
        ("Districts 02 05 09", None),
        ("Items 02 23 21", None),
        ("Council 02 23 21 07", None),
        ("Council 21 02 23", None),
    ],
)
def test_title_date(title, expected):
    assert title_date(title, today=TODAY) == expected


def test_title_without_a_year_uses_the_known_date_only_for_the_year():
    # Real: Tiburon CA, stored 2026-08-26, title says Aug 25th.
    assert title_date("Town Council Aug 25th", near="2026-08-26") == "2026-08-25"
    assert title_date("Town Council Aug 25th") is None
    assert title_date("Town Council Aug 25th", near="2026-02-01") is None
    assert title_date("Council December 31", near="2026-01-01") == "2025-12-31"


def _segs(*lines):
    return [
        {"start": i * 5.0, "end": i * 5.0 + 5, "text": t} for i, t in enumerate(lines)
    ]


@pytest.mark.parametrize(
    "lines,expected",
    [
        (["Good evening. Today is Tuesday,", "May 6th, 2025."], "2025-05-06"),
        (
            ["It's 7:00.", "Welcome to the City Council meeting of May 6, 2025."],
            "2025-05-06",
        ),
        (
            [
                "I'd like to call to order the regular meeting of the planning commission for Monday, May 5, 2025"
            ],
            "2025-05-05",
        ),
        (["Welcome to the May 6, 2025 City Council meeting."], "2025-05-06"),
        (["Approval of the minutes of the April 15, 2025 meeting."], None),
        (["Today we will approve minutes from April 15, 2025"], None),
        (["The project was approved on April 15, 2025."], None),
        (["Today is May 6, 2025.", "I mean, today is May 7, 2025."], None),
        (["Today is May 6, 2035."], None),
        # The rest are real openings from the 2026-12-28 check.
        (["Today is Monday, December 27th, 2024. Please join me"], None),
        (
            ["joining us here today. On JULY 16th, 2020. Excuse me. JULY 16th, 2026."],
            None,
        ),
        (
            ["we're on welcome to our Thursday, September 24th, 2020, agenda meeting"],
            None,
        ),
        (["order for Monday, September 23rd, 2026, at 6:00 PM"], None),
        (["public meeting minutes for August 20th, 2026"], None),
        (
            ["approve our minutes from the special call meeting on July 14th, 2026"],
            None,
        ),
        (
            [
                "I called to order the Avon Town Council meeting for Tuesday, July 28th, 2026. A roll call"
            ],
            "2026-07-28",
        ),
        (
            [
                "Good morning, everyone. Thursday, September 17th, 2026, for our agenda meeting"
            ],
            "2026-09-17",
        ),
        (
            ["police officers who on Sunday, April 29, 2018 was involved in an event"],
            None,
        ),
        (["I received a call on Wednesday, February 18th, 2026 from Miss Afo"], None),
        (
            ["a resolution calling for a public hearing on June 24th 2024 regarding"],
            None,
        ),
        (["The vote on the budget is on Tuesday, May 19th, 2026, in the gym"], None),
        (
            [
                "Monday, April 13th, 2026, Tuesday, April 14, 2026, Wednesday, April 15th, 2026"
            ],
            None,
        ),
        (
            [
                "meet at the town hall in Underhill Vermont on Tuesday, November 3rd, 2026"
            ],
            None,
        ),
        (
            [
                "I'd like to call the January 20th, 2021 Board of Education Meeting to order."
            ],
            "2021-01-20",
        ),
        (["welcome to our december 16th, 2025, regular meeting"], "2025-12-16"),
        (
            ["I'm calling the meeting. Thursday, August 13, 2026, to order at 10 a.m."],
            "2026-08-13",
        ),
        (
            ["This is the planning board meeting of August 25th, 2026. I have here"],
            "2026-08-25",
        ),
        (
            ["This is a special meeting for April 9th, 2025, convening at 2.12 p.m."],
            "2025-04-09",
        ),
        ([], None),
    ],
)
def test_spoken_date(lines, expected):
    assert spoken_date(_segs(*lines), latest="2026-12-28") == expected


def test_spoken_date_reads_only_the_opening():
    late = [
        {"start": 0, "text": "Roll call."},
        {"start": 7200, "text": "Today is May 6, 2025."},
    ]
    assert spoken_date(late, latest="2026-12-28") is None


@pytest.mark.parametrize(
    "url,expected",
    [
        # Real links of undated Archive pages.
        ("https://www.townoflaurel.net/pdfs/M&C_Meeting_7-20-26.mp4", "2026-07-20"),
        (
            "https://hudsonco.gov/DocumentCenter/View/6698/PC-Recording-09092026",
            "2026-09-09",
        ),
        (
            "https://morrisonco.us/DocumentCenter/View/3046/9-1-26-Recording-1",
            "2026-09-01",
        ),
        (
            "https://townoflakeview.org/wp-content/uploads/2026/05/"
            "Regular-Session-Agenda-Recording-small.mp4",
            None,
        ),
        ("https://dublin.granicus.com/MediaPlayer.php?clip_id=2224&view_id=1", None),
        ("https://example.gov/video/20260908", None),
        (None, None),
    ],
)
def test_file_name_date(url, expected):
    assert file_name_date(url) == expected


@pytest.mark.parametrize(
    "platform,found,title,expected",
    [
        # Real pages: stored date, title, and the date that is right.
        (
            "archiveorg",
            "2026-10-02",
            "Berlin Selectboard - September 28, 2026",
            "2026-09-28",
        ),
        ("viebit", "2026-08-19", "8-18-26_Council-Meeting.mp4", "2026-08-18"),
        ("cablecast", "2026-08-03", "Planning Commssion Meeting 8-5-26", "2026-08-05"),
        (
            "vimeo",
            "2026-07-07",
            "Commissioner's Meeting - July 21st, 2026",
            "2026-07-07",
        ),
        ("civicclerk", "2026-01-15", "City Council January 15, 2025", "2026-01-15"),
        (
            "youtube",
            "2026-08-11",
            "Planning Commission - 8/12/2026 1:00:00 AM",
            "2026-08-11",
        ),
        ("telvue", None, "Pacifica City Council 8-24-26", "2026-08-24"),
        ("escribe", None, "Council May 4, 2026", "2026-05-04"),
        ("granicus", "2026-05-04", "City Council", "2026-05-04"),
        ("granicus", None, "City Council", None),
    ],
)
def test_best_meeting_date(platform, found, title, expected):
    assert best_meeting_date(platform=platform, found=found, title=title) == expected


def test_best_meeting_date_refuses_a_title_date_after_the_page_was_made():
    # Real shape, 2026-12-28 dry run: the title said 2027, the speaker 2026.
    typo = dict(platform="youtube", title="Council July 13 2027", latest="2026-08-01")
    assert best_meeting_date(found="2026-07-15", **typo) == "2026-07-15"
    assert best_meeting_date(found=None, **typo) is None
    said = _segs("Today is Monday, July 13th, 2026.")
    assert best_meeting_date(found=None, segments=said, **typo) == "2026-07-13"
    # A file name is held to the same day.
    link = "https://example.gov/v/Council_7-13-27.mp4"
    name = dict(platform="direct_file", found=None, video_url=link)
    assert best_meeting_date(latest="2026-08-01", **name) is None
    assert best_meeting_date(latest="2027-07-13", **name) == "2027-07-13"


def test_best_meeting_date_uses_the_transcript_last():
    # Real: Dixon CA, Granicus clip 1821, no date on the page.
    segments = _segs("Today is Tuesday, May 6th, 2025.")
    args = dict(platform="granicus", segments=segments, latest="2026-12-28")
    assert (
        best_meeting_date(found=None, title="City Council Meeting", **args)
        == "2025-05-06"
    )
    assert best_meeting_date(found="2025-05-05", title=None, **args) == "2025-05-05"


# --- The Archive: ingest, and the backfill of stored pages.


def _payload(external_id, **over):
    return {
        "platform": "archiveorg",
        "source_url": f"https://archive.org/details/{external_id}",
        "external_id": f"archiveorg:{external_id}",
        "title": "Berlin Selectboard - September 28, 2026 [BNS]",
        "date": "2026-10-02",
        "jurisdiction": "Berlin, VT",
        "video_url": f"https://archive.org/download/{external_id}/v.mp4",
        "video_format": "mp4",
        "segments": [],
        "agenda_items": [],
        "transcript_warnings": [],
        **over,
    }


async def _stored(external_id):
    from sqlalchemy import select

    from archive.db.engine import async_session
    from archive.db.models import MeetingPage

    async with async_session() as session:
        return (
            await session.execute(
                select(MeetingPage).where(
                    MeetingPage.external_id == f"archiveorg:{external_id}"
                )
            )
        ).scalar_one()


async def _set_date(page_id, value):
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage

    async with async_session() as session:
        (await session.get(MeetingPage, page_id)).date = value
        await session.commit()


async def test_ingest_stores_the_title_date_not_the_upload_date():
    from archive.db import crud

    payload = _payload("wo2066-title")
    result = await crud.ingest_resolution(payload, payload["source_url"])
    assert (await _stored("wo2066-title")).date == "2026-09-28"
    assert "2026-09-28" in result["slug"]


async def test_reingest_without_a_date_keeps_the_stored_one():
    from archive.db import crud

    payload = _payload("wo2066-keep", title="Selectboard", date="2026-05-04")
    await crud.ingest_resolution(payload, payload["source_url"])
    again = {**payload, "date": None, "segments": _segs("Today is May 6, 2026.")}
    await crud.ingest_resolution(again, payload["source_url"])
    assert (await _stored("wo2066-keep")).date == "2026-05-04"


async def test_backfill_reports_then_writes():
    from archive.db import crud

    late = _payload("wo2066-late")
    silent = _payload(
        "wo2066-silent",
        title="Selectboard",
        date=None,
        segments=_segs("Today is Tuesday, May 6th, 2025."),
    )
    for payload in (late, silent):
        await crud.ingest_resolution(payload, payload["source_url"])
    late_id = (await _stored("wo2066-late")).id
    silent_id = (await _stored("wo2066-silent")).id
    await _set_date(late_id, "2026-10-02")
    await _set_date(silent_id, None)

    ids = {late_id, silent_id}
    dry = await crud.backfill_meeting_dates(only_ids=ids)
    assert {
        (c["meeting_page_id"], c["old_date"], c["new_date"], c["source"])
        for c in dry["changes"]
    } == {
        (late_id, "2026-10-02", "2026-09-28", "title or file name"),
        (silent_id, None, "2025-05-06", "transcript"),
    }
    assert (await _stored("wo2066-late")).date == "2026-10-02"

    await crud.backfill_meeting_dates(dry_run=False, only_ids=ids)
    assert (await _stored("wo2066-late")).date == "2026-09-28"
    assert (await _stored("wo2066-silent")).date == "2025-05-06"
    assert (await crud.backfill_meeting_dates(only_ids=ids))["changed_count"] == 0


async def test_set_dates_endpoint_stores_only_a_checked_date(monkeypatch):
    from fastapi.testclient import TestClient

    from archive.db import crud
    from archive.main import app

    monkeypatch.setenv("ARCHIVE_INGEST_TOKEN", "test-token")
    payload = _payload("wo2074-page")
    await crud.ingest_resolution(payload, payload["source_url"])
    page_id = (await _stored("wo2074-page")).id
    await _set_date(page_id, None)

    client = TestClient(app)
    url = "/internal/pages/set-dates"
    auth = {"Authorization": "Bearer test-token"}

    def item(new_date, old_date=None, page=page_id):
        return {"meeting_page_id": page, "old_date": old_date, "new_date": new_date}

    good = [item("2025-05-20")]
    assert client.post(url, json=good).status_code == 404
    dry = client.post(url, json=good, headers=auth).json()
    assert (dry["dry_run"], dry["changed_count"]) == (True, 1)
    assert (await _stored("wo2074-page")).date is None

    bad = [
        item("2099-05-20"),
        item("2025-02-30"),
        item("2025-5-2"),
        item("2025-05-20", old_date="2025-05-21"),
        item("2025-05-20", page=10**9),
    ]
    write = client.post(url, params={"dry_run": False}, json=bad, headers=auth).json()
    assert (write["changed_count"], len(write["refused"])) == (0, 5)
    assert (await _stored("wo2074-page")).date is None

    client.post(url, params={"dry_run": False}, json=good, headers=auth)
    assert (await _stored("wo2074-page")).date == "2025-05-20"


# --- Granicus: the date in a feed item's title.


class _FeedReply:
    status = 200

    def __init__(self, text):
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def text(self):
        return self._text


class _FeedSession:
    def __init__(self, text):
        self.text, self.urls = text, []

    def get(self, url, **_):
        self.urls.append(url)
        return _FeedReply(self.text)


def _tulsa_feed():
    from pathlib import Path

    return (
        Path(__file__).parent
        / "fixtures/granicus/tulsa_view4_rss_clip7694.xml"  # real feed, 2026-08-23
    ).read_text(encoding="utf-8")


async def test_granicus_feed_item_title_date_beats_the_publish_date():
    from app.platforms.granicus import GranicusAssetFinder

    # Synthetic: the real Tulsa feed with its publish day moved.
    feed = _tulsa_feed().replace("mo='08' day='05'", "mo='08' day='02'")
    _, _, found = await GranicusAssetFinder._fetch_channel_info(
        _FeedSession(feed),
        "https://tulsa-ok.granicus.com/player/clip/7694?view_id=4",
        "7694",
    )
    assert found == "2026-08-05"

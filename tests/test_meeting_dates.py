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
        ("Planning Commission - 8/12/2026 1:00:00 AM", None),
        ("First Ward Community Resource Mtg: February 2026", None),
        ("Resolution No. 011226", None),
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


def test_best_meeting_date_uses_the_transcript_last():
    # Real: Dixon CA, Granicus clip 1821, no date on the page.
    segments = _segs("Today is Tuesday, May 6th, 2025.")
    args = dict(platform="granicus", segments=segments, latest="2026-12-28")
    assert (
        best_meeting_date(found=None, title="City Council Meeting", **args)
        == "2025-05-06"
    )
    assert best_meeting_date(found="2025-05-05", title=None, **args) == "2025-05-05"

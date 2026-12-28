"""app/utils/meeting_dates.py. Titles marked "real" are Archive titles; the
transcript lines are synthetic wording unless marked real."""

from datetime import date

import pytest

from app.utils.meeting_dates import spoken_date, title_date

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

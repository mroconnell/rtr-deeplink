"""app/utils/meeting_body.py. Every pair is a real ChampDS board and title,
read 2026-12-28, unless its comment says otherwise."""

import pytest

from app.utils.meeting_body import names_one_body, stated_body


@pytest.mark.parametrize(
    "name, title, expected",
    [
        ("City Council Meetings", "06-01-2026", "City Council"),  # Snyder TX
        ("Other", "NY Forward Town Hall Meeting", None),
        ("City Council", "Beer Board", None),
        ("Board of Supervisors", "Planning Commission Work Session 8/27/26", None),
        ("Board of Commissioners", "Commission Workshop", "Board of Commissioners"),
        ("Board of Commissioners", "Regular Meeting", "Board of Commissioners"),
        ("Planning and Zoning", "Planning & Zoning Meeting 6/23/2026", "Planning and Zoning"),
        ("Planning & Zoning", "Planning & Zoning Commission Meeting 08-27-26", "Planning & Zoning"),
        ("School Board", "Regular Board Meeting 2-7-23", "School Board"),
        # Synthetic: Largo FL's real board name with the same kind of body.
        ("City Commission", "Planning Commission", None),
        ("City Council", "City Council Zoning and Land Use Session", "City Council"),
        ("", "City Council", None),
        (None, None, None),
    ],
)  # fmt: skip
def test_stated_body(name, title, expected):
    assert stated_body(name, title) == expected


@pytest.mark.parametrize(
    "name, expected",
    [
        # Real CivicMedia channel names.
        ("City Council", True),
        ("City Council Meetings", True),
        ("Board of Supervisors", True),
        ("City of Hobart Public Meetings", False),
        ("Evergreen Park Videos", False),
        ("CP-Training", False),
        ("County Board and Committee of the Whole", False),
    ],
)
def test_names_one_body(name, expected):
    assert names_one_body(name) is expected

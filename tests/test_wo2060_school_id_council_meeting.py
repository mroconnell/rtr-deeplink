"""WO-2060: a school district's gov_id on a council's meeting is refused.

Titles, bodies and ids below are real, read from the live Archive on
2026-12-28. The video ids in the ingest payloads are made up, so no test
page can match a real one.
"""

import pytest
from fastapi.testclient import TestClient

import archive.main
from app.utils.school_body_check import council_body_in_school_meeting
from archive.db import crud

client = TestClient(archive.main.app)
_AUTH = {"Authorization": "Bearer test-token"}

WESTMORELAND_SCHOOLS = "us:sd:5103980"
WESTMORELAND_COUNTY = "us:county:51193"


@pytest.mark.parametrize(
    "title, body, named",
    [
        (  # page 14046
            "Board of Supervisors Work Session Meeting",
            "Board of Supervisors",
            "Board of Supervisors",
        ),
        (  # page 14864
            "Board of Supervisors Meeting - March 8, 2018",
            None,
            "Board of Supervisors",
        ),
        ("Town Council 10 July 2025", None, "Town Council"),  # page 15910
        ("12.15.2026 Fire Commission", None, "Fire Commission"),  # page 15790
    ],
)
def test_real_council_meetings_filed_under_schools_are_named(title, body, named):
    assert council_body_in_school_meeting(title, body) == named


@pytest.mark.parametrize(
    "title, body",
    [
        ("Mar 02, 2022 Joint City Council/School Board Work Session", None),
        ("School Board - Board of Selectmen Joint Meeting - July 14, 2026", None),
        (
            "Town Council Special Meeting And Joint Meeting with School Board"
            " - 09/22/2026",
            "School Board",
        ),
        ("7/6/26 City Council Joint Work Session with the Dallas School Board", None),
        ("School Health Advisory Council Meeting - 2026-04-09", None),
        ("HALO WEEK 2026 - DHS Student Council", None),
        ("Governing Board Long-Term Budget Planning Committee Meetings", None),
        ("School Board  on 2026-09-01 7:00 PM", "Harrisonburg Council Media"),
        ("Williamson County Board of Education Meeting - September 21, 2026", None),
        ("Gloucester Township BOE meeting 11-16-26", None),
        ("Regular Meeting", "Board of Trustees"),
        (None, None),
    ],
)
def test_real_school_and_joint_meetings_pass(title, body):
    assert council_body_in_school_meeting(title, body) is None


def _ingest(video_id: str, **overrides):
    url = f"https://www.youtube.com/watch?v={video_id}"
    payload = {
        "platform": "youtube",
        "source_url": url,
        "external_id": f"youtube:{video_id}",
        "title": "Board of Supervisors Work Session Meeting",
        "date": "2026-09-28",
        "jurisdiction": None,
        "video_url": f"https://www.youtube.com/embed/{video_id}",
        "video_format": "youtube",
        "segments": [{"start": 0.0, "end": 1.0, "text": "Call to order"}],
        "agenda_items": [],
        "input_url_normalized": url,
        **overrides,
    }
    return url, client.post("/internal/ingest", json=payload, headers=_AUTH)


async def test_a_new_page_is_refused_and_not_made():
    url, r = _ingest("wo2060refuse", gov_id=WESTMORELAND_SCHOOLS)
    assert r.status_code == 409, r.text
    assert r.json()["supplied_gov_id"] == WESTMORELAND_SCHOOLS
    assert r.json()["meeting_names"] == "Board of Supervisors"
    assert await crud.lookup_page_for_url(url) is None


def test_the_same_meeting_under_the_county_is_accepted():
    _, r = _ingest("wo2060county", gov_id=WESTMORELAND_COUNTY)
    assert r.status_code == 200, r.text


def test_a_joint_meeting_under_the_schools_is_accepted():
    # The real title of the event the schools' own site links to (2129).
    _, r = _ingest(
        "wo2060joint1",
        gov_id=WESTMORELAND_SCHOOLS,
        title="Joint Board of Supervisors and WMLCPS School Board Meeting",
    )
    assert r.status_code == 200, r.text


def test_a_re_ingest_of_a_page_already_under_the_schools_is_not_refused():
    _, first = _ingest(
        "wo2060again1", gov_id=WESTMORELAND_SCHOOLS, title="Regular Meeting"
    )
    assert first.status_code == 200, first.text
    _, again = _ingest("wo2060again1", gov_id=WESTMORELAND_SCHOOLS)
    assert again.status_code == 200, again.text
    assert again.json()["created"] is False

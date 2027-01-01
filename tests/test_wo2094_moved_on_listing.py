"""WO-2094: re-sending the address of a LIST of meetings must not overwrite
the page that was saved under it.

The real case: on 2026-09-01 a bulk import re-sent the AgendaCenter addresses
of Sussex County NJ, Orange County NY and Yamhill County OR. Each list had
moved on to a newer video, which replaced the first one's video, title and
date while the first transcript stayed. The Yamhill video ids and dates are
the real ones; the hosts and other ids are synthetic, in payload shapes the
real adapters send. Real DB (the isolated SQLite file from tests/conftest.py).
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import archive.main
import worker.main
from app.platforms.models import ResolvedMeeting
from app.utils.url_normalize import normalize_url
from archive.db import crud
from archive.db.engine import async_session
from archive.db.models import MeetingPage, TranscriptionJob
from scripts import repoint_page

client = TestClient(archive.main.app)
_AUTH = {"Authorization": "Bearer test-token"}

JUNE = "-Oi4d5DFTgo"
AUGUST = "3dVHe0r2utc"


def _agenda_center(name: str) -> str:
    return f"https://wo2094-{name}.example.gov/AgendaCenter"


def _body(address: str, video_id: str, date, **overrides) -> dict:
    return {
        "platform": "youtube",
        "source_url": address,
        "external_id": f"youtube:{video_id}",
        "video_url": f"https://www.youtube.com/embed/{video_id}",
        "video_format": "youtube",
        "title": "Board of Commissioners Formal Session",
        "date": date,
        "segments": [{"start": 0.0, "end": 2.0, "text": f"words of {video_id}"}],
        "agenda_items": [],
        "input_url_normalized": normalize_url(address),
        **overrides,
    }


def _send(body: dict):
    return client.post("/internal/ingest", json=body, headers=_AUTH)


def _export(page_id: int) -> dict:
    r = client.get(
        f"/internal/export/pages?ids={page_id}&include_segments=true", headers=_AUTH
    )
    return r.json()["pages"][0]


@pytest.mark.parametrize("carries", ["the list's address", "the video's address"])
def test_a_list_that_moved_on_is_refused(carries):
    """Both `source_url` shapes: the generic fallback and ClerkBase keep the
    page's address, CivicPlus and Legistar results carry the video's."""
    address = _agenda_center("moved-" + carries.split()[1].replace("'", ""))
    first = _send(_body(address, JUNE + carries[4], "2026-06-18")).json()
    before = _export(first["page_id"])

    later = _body(address, AUGUST + carries[4], "2026-08-27")
    if carries == "the video's address":
        later["source_url"] = f"https://www.youtube.com/watch?v={AUGUST}"
    r = _send(later)
    assert r.status_code == 409, r.text
    assert r.json()["page_id"] == first["page_id"]
    assert r.json()["existing_date"] == "2026-06-18"
    assert r.json()["supplied_date"] == "2026-08-27"
    assert "different recording" in r.json()["detail"]
    assert _export(first["page_id"]) == before


@pytest.mark.parametrize(
    "name, address, expected",
    [
        ("civicplus", "https://wo2094-nodate.example.gov/AgendaCenter", 409),
        ("home", "https://wo2094-nodate-home.example.gov/", 409),
        # One meeting's own page: a missing date says nothing against it.
        ("primegov", "https://wo2094.primegov.com/Portal/Meeting?id=94", 200),
    ],
)
def test_a_missing_date_is_refused_only_on_a_list(name, address, expected):
    """Jackson County NC kept its old date when a newer video replaced it."""
    _send(_body(address, f"{name}-a", "2026-08-18"))
    r = _send(_body(address, f"{name}-b", None, title="Agenda Center", segments=[]))
    assert r.status_code == expected, r.text


def test_a_re_uploaded_video_of_the_same_meeting_still_updates():
    address = _agenda_center("reupload")
    page = _send(_body(address, "reupload-a1", "2026-06-18")).json()["page_id"]
    r = _send(_body(address, "reupload-b1", "2026-06-18"))
    assert r.status_code == 200, r.text
    assert _export(page)["video_url"].endswith("reupload-b1")


def test_the_same_recording_still_refreshes_even_with_a_corrected_date():
    address = _agenda_center("refresh")
    page = _send(_body(address, "refresh-aa1", "2026-06-19")).json()["page_id"]
    r = _send(_body(address, "refresh-aa1", "2026-06-18"))
    assert r.status_code == 200, r.text
    assert _export(page)["date"] == "2026-06-18"


def test_a_page_on_the_video_platform_itself_still_updates():
    address = "https://wo2094.granicus.com/player/clip/94?view_id=1"
    shape = {"platform": "granicus", "external_id": None, "video_format": "mp4"}
    page = _send(
        _body(address, "x", "2026-06-18", **shape, video_url="https://g.example/a.mp4")
    ).json()["page_id"]
    r = _send(
        _body(address, "x", "2026-06-17", **shape, video_url="https://g.example/b.mp4")
    )
    assert r.status_code == 200, r.text
    assert _export(page)["video_url"].endswith("b.mp4")


async def test_an_overwritten_page_can_be_put_back_and_then_stays():
    """The repair: the first recording is the page's own `external_id`, so it
    is let back in. After that the later one is refused."""
    address = _agenda_center("repair")
    page = _send(_body(address, "repair-aaa1", "2026-06-18")).json()["page_id"]
    async with async_session() as session:  # as the old code left it
        row = await session.get(MeetingPage, page)
        row.video_url = "https://www.youtube.com/embed/repair-bbb1"
        row.date = "2026-08-27"
        await session.commit()

    # What the page shows now is not "different": nothing to refuse.
    assert _send(_body(address, "repair-bbb1", "2026-08-27")).status_code == 200
    assert _send(_body(address, "repair-aaa1", "2026-06-18")).status_code == 200
    restored = _export(page)
    assert restored["date"] == "2026-06-18"
    assert restored["video_url"].endswith("repair-aaa1")
    assert _send(_body(address, "repair-bbb1", "2026-08-27")).status_code == 409
    assert _export(page) == restored


async def test_a_leftover_alias_no_longer_overwrites_the_page():
    """Wildwood MO and Tippecanoe County IN: the second recording's own link
    is still an alias of the first one's page."""
    address = _agenda_center("alias")
    page = _send(_body(address, "alias-aaaa1", "2026-09-02")).json()["page_id"]
    link = "https://www.youtube.com/watch?v=alias-bbbb1"
    async with async_session() as session:
        await crud._ensure_alias(session, normalize_url(link), page)
        await session.commit()
    before = _export(page)
    r = _send(
        _body(
            address,
            "alias-bbbb1",
            "2026-06-11",
            input_url_normalized=normalize_url(link),
        )
    )
    assert r.status_code == 409, r.text
    assert _export(page) == before


async def test_repoint_page_says_it_means_it(monkeypatch):
    address = _agenda_center("repoint")
    page = _send(_body(address, "repoint-aa1", "2026-06-18")).json()["page_id"]

    class _Finder:
        async def resolve(self, url):
            body = _body(url, "repoint-bb1", "2026-08-27")
            body.pop("input_url_normalized")
            return ResolvedMeeting(**body)

    async def _ingest(session, payload, input_url_normalized):
        r = _send({**payload, "input_url_normalized": input_url_normalized})
        assert r.status_code == 200, r.text
        return r.json()

    monkeypatch.setattr(repoint_page, "get_finder", lambda platform: _Finder())
    monkeypatch.setattr(repoint_page, "_ingest", _ingest)
    done = await repoint_page.repoint(
        address, "https://www.youtube.com/watch?v=repoint-bb1", dry_run=False
    )
    assert (done["status"], done["created"]) == ("repointed", False)
    assert _export(page)["video_url"].endswith("repoint-bb1")


def _file(address: str, name: str, date: str) -> dict:
    return _body(
        address,
        name,
        date,
        platform="direct_file",
        external_id=None,
        video_url=f"https://files.example.gov/{name}.mp4",
        video_format="mp4",
        segments=[],
    )


async def test_the_worker_records_a_refusal_so_the_page_cools_down(monkeypatch):
    address = _agenda_center("worker")
    sent = _send(_file(address, "june", "2026-06-18")).json()
    before = _export(sent["page_id"])

    class _Finder:
        async def resolve(self, url):
            body = _file(url, "august", "2026-08-27")
            body.pop("input_url_normalized")
            return ResolvedMeeting(**body)

    async def _probe(url, *, source_page_url):
        return 1980.0

    monkeypatch.setattr(worker.main, "get_finder", lambda platform: _Finder())
    monkeypatch.setattr(worker.main, "probe_duration", _probe)
    outcome = await worker.main._generate_one_candidate(
        {
            "meeting_page_id": sent["page_id"],
            "slug": sent["slug"],
            "source_url": normalize_url(address),
            "platform": "direct_file",
            "video_url": before["video_url"],
            "gov_id": None,
        }
    )
    assert outcome == worker.main._RESULT_FAILED
    async with async_session() as session:
        jobs = (
            (
                await session.execute(
                    select(TranscriptionJob).where(
                        TranscriptionJob.meeting_page_id == sent["page_id"]
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [j.status for j in jobs] == ["failed"]
    assert "different recording" in jobs[0].error_message
    assert _export(sent["page_id"]) == before


def test_a_reader_request_on_a_moved_on_list_gets_409_not_500():
    address = _agenda_center("request")
    _send(_file(address, "request-june", "2026-06-18"))
    payload = _file(address, "request-august", "2026-08-27")
    payload.pop("input_url_normalized")
    r = client.post(
        "/internal/transcription/create-job",
        json={
            "payload": payload,
            "input_url_normalized": normalize_url(address),
            "requester_email": "reader@example.com",
            "media_url": payload["video_url"],
            "media_kind": "mp4",
            "probed_duration_seconds": 1980.0,
            "chunk_size_seconds": 600,
            "clerk_verified": True,
        },
        headers=_AUTH,
    )
    assert r.status_code == 409, r.text

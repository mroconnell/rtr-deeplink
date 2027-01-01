"""WO-2092: two recordings listed on one page of a government's site must not
share one MeetingPage.

The first case is the real one: Howard Lake-Waverly-Winsted schools, MN
(us:sd:2700123) list every board recording on one district page, and on
2026-12-30 the September 14 recording overwrote the June 8 page. Both Google
Drive ids are the real ones. The listing-page addresses, the YouTube/Vimeo ids
and the other files are synthetic: they exercise the same branch in a payload
shape taken from the real adapters. Real DB (the isolated SQLite file from
tests/conftest.py), driven through POST /internal/ingest.
"""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import archive.main
import worker.main
from app.platforms.direct_file import _resolve_direct_media_url
from app.platforms.models import ResolvedMeeting
from app.utils.url_normalize import normalize_url
from archive.db import crud
from archive.db.engine import async_session
from archive.db.models import MeetingPage, TranscriptionJob
from scripts import feed_tier3_auto_transcription as feed
from scripts import youtube_drip

client = TestClient(archive.main.app)
_AUTH = {"Authorization": "Bearer test-token"}

HOWARD_LAKE = "us:sd:2700123"
JUNE_ID = "1fGiL7S-bRcaIyhAwbsvQOwAdqkab2poM"
SEPT_ID = "16_z-vibq61vUTAkkPHnLZORyBov4hAec"


def _drive(file_id: str) -> dict:
    link = f"https://drive.google.com/file/d/{file_id}/view"
    return {
        "link": link,
        "platform": "direct_file",
        "external_id": None,
        "video_url": _resolve_direct_media_url(link),
        "video_format": "mp3",
    }


def _youtube(video_id: str) -> dict:
    return {
        "link": f"https://www.youtube.com/watch?v={video_id}",
        "platform": "youtube",
        "external_id": f"youtube:{video_id}",
        "video_url": f"https://www.youtube.com/embed/{video_id}",
        "video_format": "youtube",
    }


def _vimeo(video_id: str) -> dict:
    return {
        "link": f"https://vimeo.com/{video_id}",
        "platform": "vimeo",
        "external_id": f"vimeo:{video_id}",
        "video_url": f"https://player.vimeo.com/video/{video_id}",
        "video_format": "vimeo",
    }


def _listing(name: str) -> str:
    return f"https://www.hlww.k12.mn.us/wo2092/{name}"


def _push(recording: dict, listing: str, date, **overrides):
    body = {
        **recording,
        "source_url": listing,
        "title": "School Board Meeting",
        "date": date,
        "gov_id": HOWARD_LAKE,
        "segments": [],
        "agenda_items": [],
        **overrides,
    }
    link = body.pop("link")
    body.setdefault("input_url_normalized", normalize_url(link))
    return client.post("/internal/ingest", json=body, headers=_AUTH)


async def _row(slug: str) -> dict:
    async with async_session() as session:
        page = (
            await session.execute(select(MeetingPage).where(MeetingPage.slug == slug))
        ).scalar_one()
        return {
            c: getattr(page, c)
            for c in (
                "id",
                "slug",
                "date",
                "video_url",
                "external_id",
                "gov_id",
                "source_url_normalized",
            )
        }


@pytest.mark.parametrize(
    "name, first, second",
    [
        ("drive", _drive(JUNE_ID), _drive(SEPT_ID)),
        ("youtube", _youtube("wo2092aaaa1"), _youtube("wo2092aaaa2")),
        ("vimeo", _vimeo("920920001"), _vimeo("920920002")),
    ],
)
async def test_two_recordings_on_one_listing_page_get_two_pages(name, first, second):
    listing = _listing(name)
    a = _push(first, listing, "2026-06-08")
    assert a.status_code == 200, a.text
    before = await _row(a.json()["slug"])
    assert before["source_url_normalized"] == listing

    b = _push(second, listing, "2026-09-14")
    assert b.status_code == 200, b.text
    assert b.json()["created"] is True
    assert b.json()["slug"] != a.json()["slug"]
    assert await _row(a.json()["slug"]) == before

    page = await _row(b.json()["slug"])
    assert page["date"] == "2026-09-14"
    assert page["video_url"] == second["video_url"]
    assert page["gov_id"] == HOWARD_LAKE
    # Its own link, so the worker can find this page again.
    assert page["source_url_normalized"] == normalize_url(second["link"])

    # Either recording sent again lands on its own page.
    for sent, date, slug in (
        (first, "2026-06-08", a.json()["slug"]),
        (second, "2026-09-14", b.json()["slug"]),
    ):
        again = _push(sent, listing, date)
        assert again.status_code == 200, again.text
        assert (again.json()["slug"], again.json()["created"]) == (slug, False)


async def test_one_drive_file_under_another_link_keeps_its_page():
    listing = _listing("spelling")
    first, second = _drive("wo2092spellingA"), _drive("wo2092spellingB")
    a = _push(first, listing, "2026-06-08").json()["slug"]
    b = _push(second, listing, "2026-09-14").json()["slug"]
    for recording, file_id, date, slug in (
        (first, "wo2092spellingA", "2026-06-08", a),
        (second, "wo2092spellingB", "2026-09-14", b),
    ):
        other = {**recording, "link": f"https://drive.google.com/uc?id={file_id}"}
        r = _push(other, listing, date)
        assert (r.json()["slug"], r.json()["created"]) == (slug, False)


@pytest.mark.parametrize(
    "name, first_date, second_date",
    [
        ("same", "2026-06-08", "2026-06-08"),
        ("no-new", "2026-06-08", None),
        ("no-old", None, "2026-09-14"),
    ],
)
async def test_dates_that_cannot_tell_them_apart_are_refused(
    name, first_date, second_date
):
    listing = _listing(f"refused-{name}")
    first, second = _drive(f"wo2092{name}A"), _drive(f"wo2092{name}B")
    slug = _push(first, listing, first_date).json()["slug"]
    before = await _row(slug)

    r = _push(second, listing, second_date)
    assert r.status_code == 409, r.text
    assert r.json()["slug"] == slug
    assert await _row(slug) == before
    # No alias was left behind: the refused link still has no page.
    assert await crud.lookup_page_for_url(normalize_url(second["link"])) is None

    # What the feeder and the drip make of that answer: logged, never retried.
    result = (
        f"[FAIL] ingest failed: {second['link']} (ingest failed (409): "
        f"{json.dumps(r.json())[:300]})"
    )
    assert "same listing page" in result
    assert feed.try_again_label(result, second_date) is None
    assert feed.route_kept_line(result) is None
    assert youtube_drip.worth_another_try(result) is False


async def test_worker_job_for_the_second_page_stays_on_it(monkeypatch):
    listing = _listing("worker")
    first, second = _drive("wo2092workerA"), _drive("wo2092workerB")
    slug_a = _push(first, listing, "2026-06-08").json()["slug"]
    slug_b = _push(second, listing, "2026-09-14").json()["slug"]
    assert slug_a != slug_b
    before = await _row(slug_a)
    page_b = await _row(slug_b)

    class _Finder:
        async def resolve(self, url):
            fields = {k: v for k, v in second.items() if k != "link"}
            return ResolvedMeeting(source_url=url, **fields)

    async def _probe(url, *, source_page_url):
        return 1980.0

    monkeypatch.setattr(worker.main, "get_finder", lambda platform: _Finder())
    monkeypatch.setattr(worker.main, "probe_duration", _probe)
    monkeypatch.setattr(worker.main.crud, "MAX_CONCURRENT_TRANSCRIPTION_JOBS", 10_000)
    await worker.main._generate_one_candidate(
        {
            "meeting_page_id": page_b["id"],
            "slug": slug_b,
            "source_url": page_b["source_url_normalized"],
            "platform": "direct_file",
            "video_url": page_b["video_url"],
            "gov_id": HOWARD_LAKE,
        }
    )
    ids = [before["id"], page_b["id"]]
    async with async_session() as session:
        jobs = (
            (
                await session.execute(
                    select(TranscriptionJob).where(
                        TranscriptionJob.meeting_page_id.in_(ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        landed = [(j.meeting_page_id, j.media_url, j.status) for j in jobs]
        # Leave no queued job for another test file's worker to claim.
        await session.execute(
            delete(TranscriptionJob).where(TranscriptionJob.meeting_page_id.in_(ids))
        )
        await session.commit()
    assert len(landed) == 1
    assert landed[0][:2] == (page_b["id"], second["video_url"])
    assert landed[0][2] != "failed"
    assert await _row(slug_a) == before


async def test_repoint_still_updates_its_page_in_place():
    """scripts/repoint_page.py sends the OLD address with a new recording, and
    says so (WO-2094)."""
    old = _listing("repoint")
    first, new = _drive("wo2092repointA"), _youtube("wo2092repo1")
    slug = _push(first, old, "2026-06-08").json()["slug"]
    r = _push(
        new,
        new["link"],
        "2026-09-14",
        input_url_normalized=normalize_url(old),
        repoint=True,
    )
    assert (r.json()["slug"], r.json()["created"]) == (slug, False)
    assert (await _row(slug))["video_url"] == new["video_url"]


@pytest.mark.parametrize(
    "platform, source",
    [
        ("granicus", "https://wo2092.granicus.com/player/clip/1?view_id=1"),
        ("civicclerk", "https://wo2092.portal.civicclerk.com/event/1/media"),
        ("cablecast", "https://wo2092.cablecast.tv/show/1"),
        # A meeting page that embeds YouTube reports platform "youtube".
        ("youtube", "https://wo2092.primegov.com/Portal/Meeting?id=1"),
    ],
)
async def test_a_meeting_page_re_ingest_updates_its_page_as_before(platform, source):
    def recording(n):
        return {
            "link": source,
            "platform": platform,
            "external_id": f"{platform}:wo2092-{n}",
            "video_url": f"https://media.example.gov/{platform}-{n}.mp4",
            "video_format": "mp4",
        }

    slug = _push(recording(1), source, "2026-06-08").json()["slug"]
    # Another spelling of the same meeting page, so no alias matches.
    other = f"{source}{'&' if '?' in source else '?'}ref=home"
    r = _push(recording(2), source, "2026-06-08", input_url_normalized=other)
    assert r.status_code == 200, r.text
    assert (r.json()["slug"], r.json()["created"]) == (slug, False)
    assert (await _row(slug))["video_url"].endswith("-2.mp4")


async def test_a_recording_for_a_page_with_no_video_still_fills_it():
    listing = _listing("agenda-only")
    empty = {**_drive("unused"), "video_url": None, "link": listing}
    slug = _push(
        empty, listing, "2026-06-08", agenda_link="https://x.gov/a.pdf"
    ).json()["slug"]
    new = _drive("wo2092fill")
    r = _push(new, listing, "2026-06-08")
    assert (r.json()["slug"], r.json()["created"]) == (slug, False)
    assert (await _row(slug))["video_url"] == new["video_url"]


async def test_another_government_on_the_same_listing_page_is_still_refused():
    listing = _listing("two-governments")
    slug = _push(_drive("wo2092govA"), listing, "2026-06-08").json()["slug"]
    r = _push(
        _drive("wo2092govB"),
        listing,
        "2026-09-14",
        gov_id="us:place:4659020",
        title="Regular Meeting",
    )
    assert r.status_code == 409, r.text
    assert r.json()["existing_gov_id"] == HOWARD_LAKE
    assert (await _row(slug))["date"] == "2026-06-08"


def test_the_file_key_ignores_signatures_but_not_the_drive_id():
    page = SimpleNamespace(external_id=None, platform="direct_file")

    def different(old, new):
        page.video_url = old
        return crud._is_different_recording(
            page, {"platform": "direct_file", "video_url": new}
        )

    a = "https://d1.cloudfront.net/m.mp4?Expires=1&Signature=aa&Key-Pair-Id=K"
    b = "https://d1.cloudfront.net/m.mp4?Expires=2&Signature=bb&Key-Pair-Id=K"
    assert different(a, b) is False
    assert different(_drive("one")["video_url"], _drive("two")["video_url"]) is True

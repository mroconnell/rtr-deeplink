"""WO-2084: a YouTube link added on the site gets its title, date and
government from the drip Mac's caption check.

SYNTHETIC answers: the keys are the ones `_extract_info()` returns, and the
channel, handle, gov_id and video ids are real (Calistoga and Newark, CA, the
two pages Ryan added on 2026-12-29). The titles follow each channel's own
naming; neither video's real title had been read when this was written.
"""

import aiohttp
import pytest

from app.platforms.youtube import YouTubeAssetFinder
from archive.db import crud
from scripts import fetch_youtube_transcripts as fetch

CALISTOGA = {
    "title": "12.8.26 Regular City Council Meeting",
    "uploader": "CityofCalistoga",
    "uploader_id": "@CityofCalistoga",
    "channel_id": "UCTpbms5e05CzcxouiSdLsCA",
    "release_date": "20261209",
    "no_captions_at_all": True,
}


def _bare(video_id):
    """What the resolver saves when YouTube blocks our server."""
    return {
        "platform": "youtube",
        "source_url": f"https://www.youtube.com/watch?v={video_id}",
        "external_id": f"youtube:{video_id}",
        "video_url": f"https://www.youtube.com/embed/{video_id}",
        "video_format": "youtube",
        "segments": [],
    }


async def _saved_page(video_id):
    bare = _bare(video_id)
    await crud.ingest_resolution(bare, bare["source_url"])
    slug = (await crud.lookup_page_for_url(bare["source_url"]))["slug"]
    return {
        "slug": slug,
        "title": None,
        "platform": "youtube",
        "external_id": bare["external_id"],
        "source_url_normalized": bare["source_url"],
        "video_url": bare["video_url"],
        "gov_id": (await crud.get_page_by_slug(slug))["gov_id"],
    }


@pytest.fixture
def archive(monkeypatch):
    """The script's Archive calls, answered by the real ingest."""
    sent = []

    async def ingest(session, payload, url):
        sent.append(payload)
        return await crud.ingest_resolution(payload, url)

    async def record(session, slug, **kw):
        return True

    monkeypatch.setattr(fetch, "_ingest", ingest)
    monkeypatch.setattr(fetch, "_record_video_status", record)
    return sent


async def _run(page, dry_run=False):
    async with aiohttp.ClientSession() as session:
        return await fetch.process_one(session, page, dry_run=dry_run)


async def test_an_unnamed_page_gets_title_date_and_government(monkeypatch, archive):
    asked = []
    monkeypatch.setattr(
        YouTubeAssetFinder,
        "_extract_info",
        lambda video_id: asked.append(video_id) or CALISTOGA,
    )
    page = await _saved_page("sGXIEoVZoIs")
    assert not (await crud.get_page_by_slug(page["slug"]))["title"]

    result = await _run(page)

    after = await crud.get_page_by_slug(page["slug"])
    assert after["title"] == "12.8.26 Regular City Council Meeting"
    assert after["date"] == "2026-12-08"
    assert after["gov_id"] == "us:place:0609892"
    assert after["jurisdiction"] == "Calistoga, CA"
    assert asked == ["sGXIEoVZoIs"]  # no second YouTube request
    assert result["status"] == "skipped"  # captions are off, as before


async def test_a_channel_with_no_filing_rule_names_no_government(monkeypatch, archive):
    monkeypatch.setattr(
        YouTubeAssetFinder,
        "_extract_info",
        lambda video_id: {
            **CALISTOGA,
            "title": "City of Newark City Council Meeting - 11/12/2026",
            "uploader": "Some Unlisted Channel",
            "uploader_id": "@some-unlisted-channel-wo2084",
            "channel_id": "UC383NGSxaPwZP1lkJbo2T8A",
        },
    )
    page = await _saved_page("7mpe59yZyM0")
    await _run(page)

    after = await crud.get_page_by_slug(page["slug"])
    assert after["title"] == "City of Newark City Council Meeting - 11/12/2026"
    assert after["date"] == "2026-11-12"
    assert (after["gov_id"] or "rtr:unknown:").startswith("rtr:unknown:")
    assert "gov_id" not in archive[0]


async def test_a_page_with_a_government_keeps_it(monkeypatch, archive):
    monkeypatch.setattr(YouTubeAssetFinder, "_extract_info", lambda v: CALISTOGA)
    page = await _saved_page("wo2084-keep")
    page["video_url"] = "https://www.youtube.com/embed/wo2084keepx"
    page["gov_id"] = "us:place:0650916"
    await _run(page)
    assert "gov_id" not in archive[0]
    assert "jurisdiction" not in archive[0]


async def test_a_named_page_and_a_dry_run_send_nothing(monkeypatch, archive):
    monkeypatch.setattr(YouTubeAssetFinder, "_extract_info", lambda v: CALISTOGA)
    page = await _saved_page("wo2084aaaaa")
    await _run(page, dry_run=True)
    await _run({**page, "title": "Already named"})
    assert archive == []


async def test_a_refused_name_does_not_stop_the_captions(monkeypatch, archive):
    monkeypatch.setattr(
        YouTubeAssetFinder,
        "_extract_info",
        lambda v: {**CALISTOGA, "no_captions_at_all": False},
    )
    monkeypatch.setattr(
        fetch,
        "fetch_transcript",
        lambda *a: ([{"start": 0.0, "end": 1.0, "text": "good evening"}], "en"),
    )

    async def refuse_names(session, payload, url):
        if not payload.get("segments"):
            raise RuntimeError("ingest failed (409)")
        return {"slug": "x", "url": "/m/x", "version_id": None}

    monkeypatch.setattr(fetch, "_ingest", refuse_names)
    result = await _run(await _saved_page("wo2084bbbbb"))
    assert result["status"] == "ingested"

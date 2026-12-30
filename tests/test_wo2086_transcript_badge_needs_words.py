"""WO-2086: a list may mark a meeting "✓ Transcript" only when its saved
transcript has words.

The case is real: /m/meeting-46f40d (Calistoga CA, 2026-12-30), whose channel
has captions disabled. The Archive keeps that note on an empty transcript, and
the city page read the empty transcript as a transcript. The page here is
hand-built; the note is written by the same call the drip Mac makes.
"""

import pytest

from archive.db import crud

GOV = "us:place:0609892"
CITY = "Calistoga, CA"


async def _page(video_id, title, segments):
    url = f"https://www.youtube.com/watch?v={video_id}"
    await crud.ingest_resolution(
        {
            "platform": "youtube",
            "source_url": url,
            "external_id": f"youtube:{video_id}",
            "title": title,
            "date": "2026-12-09",
            "jurisdiction": CITY,
            "gov_id": GOV,
            "video_url": f"https://www.youtube.com/embed/{video_id}",
            "video_format": "youtube",
            "segments": segments,
        },
        url,
    )
    return (await crud.lookup_page_for_url(url))["slug"]


@pytest.fixture
async def slugs():
    empty = await _page("wo2086empty", "Planning Commission 12.09.2026", [])
    await crud.record_youtube_video_status(
        slug=empty, transcript_marker=crud._YOUTUBE_CAPTIONS_DISABLED_MARKER
    )
    words = await _page(
        "wo2086words",
        "City Council",
        [{"start": 0.0, "end": 2.0, "text": "Call to order."}],
    )
    return {"empty": empty, "words": words}


async def _hub_slug():
    hubs = await crud.get_national_government_list()
    return next(h for h in hubs if h["jurisdiction"].startswith("Calistoga"))[
        "hub_slug"
    ]


async def test_city_page(slugs):
    hub = await crud.get_jurisdiction_hub_data(await _hub_slug(), bypass_cache=True)
    # Other test files also save Calistoga pages in the shared database.
    marks = {p["slug"]: p["has_transcript"] for p in hub["pages"]}
    assert marks[slugs["empty"]] is False
    assert marks[slugs["words"]] is True
    assert hub["transcript_count"] == sum(marks.values())


async def test_state_page(slugs):
    state = await crud.get_state_page_data("CA")
    recent = {p["slug"]: p["has_transcript"] for p in state["recent_pages"]}
    assert recent[slugs["empty"]] is False
    assert recent[slugs["words"]] is True


async def test_all_states_page(slugs):
    # recent_pages is shown only when no meeting anywhere has a highlight, and
    # pages from other test files may be in the same database.
    data = await crud.get_all50_page_data()
    recent = {p["slug"]: p["has_transcript"] for p in data["recent_pages"]}
    assert recent.get(slugs["empty"], False) is False
    hubs = await crud.get_national_government_list()
    hub = next(h for h in hubs if h["jurisdiction"].startswith("Calistoga"))
    assert slugs["words"] in str(hub)
    assert slugs["empty"] not in str(hub)


async def test_coverage_page_picks_the_meeting_with_words(slugs):
    rows = await crud.get_jurisdiction_coverage()
    row = next(r for r in rows if r["jurisdiction"].startswith("Calistoga"))
    assert slugs["words"] in str(row)
    assert slugs["empty"] not in str(row)


async def test_meetings_list_badge_and_filter(slugs):
    async def listed(**kw):
        pages = (await crud.list_pages(jurisdiction="Calistoga", **kw))["pages"]
        ours = set(slugs.values())
        return {p["slug"]: p["has_transcript"] for p in pages if p["slug"] in ours}

    assert await listed() == {slugs["empty"]: False, slugs["words"]: True}
    assert await listed(has_transcript=True) == {slugs["words"]: True}
    assert await listed(has_transcript=False) == {slugs["empty"]: False}

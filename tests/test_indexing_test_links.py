"""Google indexing test (2026-12-29): plain links from the home page and
from a state's page to a fixed list of recent main-body meetings.

The list in archive/data/indexing_test_links.csv is real: 50 pages taken
from the live sitemap on 2026-12-29. The seeded page below is synthetic
(a real, Census-valid city; unique external_id per the shared-session-DB
convention in tests/conftest.py) and only exercises the "listed page
must still be live" filter.
"""

import pytest
from fastapi.testclient import TestClient

import app.main
import archive.main
from archive.db import crud
from archive.utils import indexing_test

app_client = TestClient(app.main.app)
archive_client = TestClient(archive.main.app)


@pytest.fixture(autouse=True)
def _clear_caches():
    app.main._HOME_HIGHLIGHTS_CACHE.clear()
    indexing_test.linked_meetings.cache_clear()
    yield
    app.main._HOME_HIGHLIGHTS_CACHE.clear()
    indexing_test.linked_meetings.cache_clear()


def test_shipped_list_is_well_formed():
    rows = indexing_test.linked_meetings()
    assert len(rows) == 50
    assert len({r["slug"] for r in rows}) == 50
    for r in rows:
        assert r["slug"] and "/" not in r["slug"] and "?" not in r["slug"]
        assert r["government"] and r["body"]
        assert len(r["state"]) == 2
        # Every shipped row has a readable date.
        assert r["date_display"].endswith("2026")


def test_missing_file_means_no_list(monkeypatch, tmp_path):
    monkeypatch.setattr(indexing_test, "LINKS_FILE", tmp_path / "nope.csv")
    assert indexing_test.linked_meetings() == ()


def _write_list(tmp_path, monkeypatch, lines):
    f = tmp_path / "links.csv"
    f.write_text(
        "rank,url,government,state,meeting_date,body\n" + "\n".join(lines) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(indexing_test, "LINKS_FILE", f)


async def test_only_live_pages_are_linked(monkeypatch, tmp_path):
    url = "https://example.com/indexing-test/napa-live"
    result = await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:indexing-test-napa-live",
            "title": "Napa City Council",
            "date": "2026-10-06",
            "jurisdiction": "Napa, CA",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [{"start": 0, "end": 1, "text": "hello indexing test"}],
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
        },
        url,
    )
    slug = result["slug"]
    _write_list(
        tmp_path,
        monkeypatch,
        [
            f"1,https://redtaperecordings.com/m/{slug},Napa,CA,2026-10-06,City Council",
            "3,https://redtaperecordings.com/m/no-such-page-xyz,Gone,CA,2026-10-07,City Council",
            f"5,https://redtaperecordings.com/m/{slug},Napa,CA,2026-10-06,City Council",
        ],
    )

    everywhere = await crud.get_indexing_test_links()
    assert [r["slug"] for r in everywhere] == [slug]
    assert everywhere[0]["date_display"] == "Oct 6, 2026"

    assert [r["slug"] for r in await crud.get_indexing_test_links("CA")] == [slug]
    assert await crud.get_indexing_test_links("TX") == []

    body = archive_client.get("/state/california").text
    assert "Recent council and board meetings" in body
    assert f'href="/m/{slug}"' in body


def test_home_page_lists_the_meetings(monkeypatch):
    async def _fake(topic=""):
        return {
            "topic_chips": [],
            "active_topic": None,
            "featured": [
                {
                    "slug": "s1",
                    "title": "City Council",
                    "jurisdiction": "Napa, CA",
                    "jurisdiction_display": "Napa, CA",
                    "meeting_body": "City Council",
                    "date": "2026-10-06",
                    "date_html": '<time datetime="2026-10-06">2026-10-06</time>',
                    "hub_slug": "napa-ca",
                    "start_seconds": 60.0,
                    "timestamp_label": "1:00",
                    "deep_link": "/m/s1?t=60",
                    "snippet_html": "a line",
                    "snippet_text": "a line",
                    "topics": [],
                    "card_url": None,
                }
            ],
            "states": [],
            "recent_meetings": [
                {
                    "slug": "dallas-tx-2026-09-02-sep-02-2026-council-briefing",
                    "government": "Dallas",
                    "state": "TX",
                    "body": "City Council",
                    "date_display": "Sep 2, 2026",
                }
            ],
        }

    monkeypatch.setattr(app.main.archive_client, "home_highlights", _fake)
    body = app_client.get("/").text
    assert "Recent council and board meetings" in body
    # A plain link to the page itself: no ?t= in this address.
    assert 'href="/m/dallas-tx-2026-09-02-sep-02-2026-council-briefing"' in body
    assert "Dallas, TX: City Council, Sep 2, 2026" in body


def test_home_page_without_a_list_shows_no_heading(monkeypatch):
    """An older Archive build sends no `recent_meetings` key at all; the
    resolver must tolerate that (either deploy order is safe)."""

    async def _fake(topic=""):
        return {"topic_chips": [], "active_topic": None, "featured": [], "states": []}

    monkeypatch.setattr(app.main.archive_client, "home_highlights", _fake)
    assert "Recent council and board meetings" not in app_client.get("/").text

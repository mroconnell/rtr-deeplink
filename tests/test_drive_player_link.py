"""A Google Drive recording gets a link to Drive, not a dead player (WO-2083).

Drive's download link answers with `Cross-Origin-Resource-Policy:
same-site`, so no browser plays it on our page (checked live 2026-12-29 on a
WAV, an MP3 and Rush City MN's live MP4 page). File ids are real; the ingest
payload is synthetic, in the shape tests/test_video_parts.py uses.
"""

import pytest
from fastapi.testclient import TestClient

import archive.main
from archive.db import crud
from archive.utils.video_formats import drive_view_url

client = TestClient(archive.main.app)

RUSH_CITY_ID = "1wTmxlcMak0A3kh5H8Ri06yI3nGtly3HY"
VIEW_URL = f"https://drive.google.com/file/d/{RUSH_CITY_ID}/view"
DOWNLOAD_URL = (
    "https://drive.usercontent.google.com/download"
    f"?id={RUSH_CITY_ID}&export=download&confirm=t"
)


@pytest.mark.parametrize(
    "url",
    [
        DOWNLOAD_URL,
        VIEW_URL + "?usp=sharing",
        f"https://drive.google.com/uc?id={RUSH_CITY_ID}",
    ],
)
def test_drive_view_url_reads_every_file_link_shape(url):
    assert drive_view_url(url) == VIEW_URL


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://example.gov/meeting.mp4?id=abc",
        "https://drive.google.com.example.com/file/d/abc/view",
        "https://drive.google.com/drive/folders/1v23fsd63XBvAsuOBrXO_cGyoJ4bLiiPr",
        "https://drive.google.com/uc?id=%22%3E%3Cscript%3E",
    ],
)
def test_drive_view_url_is_none_for_anything_else(url):
    assert drive_view_url(url) is None


async def _page_html(source_url: str, video_url: str, segments: list) -> str:
    result = await crud.ingest_resolution(
        {
            "platform": "direct_file",
            "source_url": source_url,
            "external_id": None,
            "title": "Board Meeting",
            "date": "2026-08-05",
            "jurisdiction": "Rush City Public School District, MN",
            "video_url": video_url,
            "video_format": "mp4",
            "segments": segments,
            "agenda_items": [],
        },
        source_url,
    )
    return client.get(f"/m/{result['slug']}").text


SEGMENTS = [{"start": 1.0, "end": 4.0, "text": "Call to order."}]


async def test_drive_page_links_to_drive_instead_of_a_player():
    html = await _page_html(VIEW_URL, DOWNLOAD_URL, SEGMENTS)
    assert f'href="{VIEW_URL}"' in html
    assert "Open on Google Drive" in html
    assert 'data-embed-disabled="true"' in html
    assert "<video" not in html
    # Controls only a live player wires.
    for control in ("linkToCurrentBtn", "toggleAutoScrollBtn", "theaterModeBtn"):
        assert f'id="{control}"' not in html
    assert "Call to order." in html
    assert 'content="noindex' not in html


async def test_drive_page_without_a_transcript_points_to_drive():
    html = await _page_html(VIEW_URL + "?n=2", DOWNLOAD_URL, [])
    assert "open it on Google Drive in the meantime" in html
    assert 'id="noTranscriptLinkBtn"' not in html


async def test_an_ordinary_file_page_keeps_its_player():
    url = "https://example.gov/wo2083-meeting.mp4"
    html = await _page_html(url, url, SEGMENTS)
    assert '<video id="meetingVideo"' in html
    assert 'data-embed-disabled="false"' in html
    assert 'id="linkToCurrentBtn"' in html
    assert "Open on Google Drive" not in html

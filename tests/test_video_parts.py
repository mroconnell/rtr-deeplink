"""A meeting recorded as several video files (MeetingPage.video_parts).

WO-79 stitched the transcript of a Swagit meeting published as one clip
per agenda item (Yolo County CA clip 324107, White Plains NY clip 292830,
Apple Valley MN), but the page stored only the first clip, so a deep link
past clip 1 seeked off the end of it. These tests cover storing the list
of files and handing it to the page's player.

Synthetic: the payload and chunk-plan SHAPES are the real ones
(ResolvedMeeting.video_segments; probe_multi_clip_chunk_plan()'s
`{media_url, start, media_start, duration, title, seq}` entries, see
tests/test_media_probe.py), with placeholder file addresses, the same
convention as tests/test_probe_meeting_duration.py. Run against the
isolated SQLite fixture DB, like tests/test_ingest_alternate_transcripts.py.
"""

from fastapi.testclient import TestClient

import archive.main
from archive.db import crud

client = TestClient(archive.main.app)
_AUTH = {"Authorization": "Bearer test-token"}

SPLIT_WARNING = (
    "This meeting is split into 3 separate video segments on Swagit's own "
    "page (one per agenda item), not a single continuous recording -- only "
    "the first segment is shown above; the transcript, when requested, "
    "covers the whole meeting by transcribing and stitching all segments."
)

SEGMENTS = [
    {"url": "https://x/c.m3u8", "title": "Third", "seq": 51},
    {"url": "https://x/a.m3u8", "title": "First", "seq": 6},
    {"url": "https://x/b.m3u8", "title": "Second", "seq": 13},
]


def _payload(url: str, **extra) -> dict:
    return {
        "platform": "swagit",
        "source_url": url,
        "external_id": "swagit:" + url.rsplit("/", 1)[-1],
        "title": "Board of Supervisors",
        "date": "2026-08-25",
        "jurisdiction": "Yolo County, CA",
        "video_url": "https://x/a.m3u8",
        "video_format": "m3u8",
        "segments": [{"start": 400.0, "end": 404.0, "text": "Item thirteen."}],
        "agenda_items": [],
        "transcript_language": "en",
        "transcript_warnings": [],
        **extra,
    }


# --- normalize / merge / chunk plan ------------------------------------------


def test_normalize_orders_by_seq_and_drops_repeats():
    parts = crud.normalize_video_parts(SEGMENTS + [{"url": "https://x/a.m3u8"}])
    assert [p["url"] for p in parts] == [
        "https://x/a.m3u8",
        "https://x/b.m3u8",
        "https://x/c.m3u8",
    ]
    assert parts[0] == {
        "url": "https://x/a.m3u8",
        "title": "First",
        "seq": 6,
        "start": None,
        "duration": None,
    }


def test_normalize_one_file_is_not_a_multi_part_meeting():
    assert crud.normalize_video_parts([{"url": "https://x/a.m3u8"}]) is None
    assert crud.normalize_video_parts([]) is None
    assert crud.normalize_video_parts(None) is None


def test_parts_from_chunk_plan_groups_windows_of_one_file():
    # WO-95: a clip longer than the cap is cut into windows. Clip b here is
    # two windows; it starts at 120 and lasts 300 seconds.
    plan = [
        {"media_url": "https://x/a.m3u8", "start": 0.0, "media_start": 0.0, "duration": 120.0, "title": "First", "seq": 6},
        {"media_url": "https://x/b.m3u8", "start": 120.0, "media_start": 0.0, "duration": 200.0, "title": "Second", "seq": 13},
        {"media_url": "https://x/b.m3u8", "start": 320.0, "media_start": 200.0, "duration": 100.0, "title": "Second", "seq": 13},
        {"media_url": "https://x/c.m3u8", "start": 420.0, "duration": 45.0, "title": "Third", "seq": 51},
    ]  # fmt: skip
    parts = crud.video_parts_from_chunk_plan(plan)
    assert [(p["url"], p["start"], p["duration"]) for p in parts] == [
        ("https://x/a.m3u8", 0.0, 120.0),
        ("https://x/b.m3u8", 120.0, 300.0),
        ("https://x/c.m3u8", 420.0, 45.0),
    ]


def test_parts_from_an_ordinary_one_file_plan_is_none():
    plan = [
        {"media_url": "https://x/a.mp4", "start": 0.0, "duration": 1800.0},
        {"media_url": "https://x/a.mp4", "start": 1800.0, "media_start": 1800.0, "duration": 900.0},
    ]  # fmt: skip
    assert crud.video_parts_from_chunk_plan(plan) is None
    assert crud.video_parts_from_chunk_plan(None) is None


def test_merge_keeps_measured_lengths():
    stored = [
        {"url": "https://x/a.m3u8", "start": 0.0, "duration": 120.0},
        {"url": "https://x/b.m3u8", "start": 120.0, "duration": 300.0},
    ]
    incoming = crud.normalize_video_parts(SEGMENTS[1:])
    merged = crud.merge_video_parts(incoming, stored)
    assert [(p["start"], p["duration"]) for p in merged] == [
        (0.0, 120.0),
        (120.0, 300.0),
    ]


# --- ingest -------------------------------------------------------------------


async def test_ingest_route_stores_parts_and_a_partial_push_keeps_them():
    url = "https://yolocountyca.new.swagit.com/videos/990001"
    response = client.post(
        "/internal/ingest",
        json={**_payload(url, video_segments=SEGMENTS), "input_url_normalized": url},
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    slug = response.json()["slug"]
    page = await crud.get_page_by_slug(slug)
    assert [p["title"] for p in page["video_parts"]] == ["First", "Second", "Third"]

    # A transcript-only push sends no parts and must not clear them.
    await crud.ingest_resolution(_payload(url), url)
    page = await crud.get_page_by_slug(slug)
    assert len(page["video_parts"]) == 3


# --- the page -----------------------------------------------------------------


def test_playable_parts_only_for_media_the_page_plays_itself():
    parts = [{"url": "https://x/a.m3u8"}, {"url": "https://x/b.m3u8"}]
    page = {"platform": "swagit", "video_format": "m3u8", "video_parts": parts}
    assert len(archive.main.playable_video_parts(page)) == 2
    assert archive.main.playable_video_parts({**page, "video_format": "youtube"}) == []
    assert archive.main.playable_video_parts({**page, "video_parts": parts[:1]}) == []
    assert archive.main.playable_video_parts({**page, "video_parts": None}) == []


async def test_page_lists_the_parts_for_the_player():
    url = "https://yolocountyca.new.swagit.com/videos/990002"
    result = await crud.ingest_resolution(
        _payload(url, video_segments=SEGMENTS, video_warnings=[SPLIT_WARNING]), url
    )
    html = client.get(f"/m/{result['slug']}").text
    assert 'id="videoParts"' in html
    assert "data-video-parts=" in html
    assert "Part 2: Second" in html
    # The list rides in an HTML attribute: its quotes must be escaped.
    assert "&#34;url&#34;: &#34;https://x/a.m3u8&#34;" in html


async def test_one_file_page_has_no_parts_list():
    url = "https://yolocountyca.new.swagit.com/videos/990003"
    result = await crud.ingest_resolution(
        _payload(url, video_warnings=[SPLIT_WARNING]), url
    )
    html = client.get(f"/m/{result['slug']}").text
    assert 'id="videoParts"' not in html
    assert "data-video-parts=" not in html


def test_both_meeting_pages_load_the_shared_multi_part_player():
    # The player layer lives in one shared file; a page that forgets the
    # <script> silently falls back to playing only the first file.
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for template in (
        "archive/templates/meeting_page.html",
        "app/templates/meeting.html",
    ):
        html = (root / template).read_text()
        assert "/shared-static/multi_part_player.js" in html, template
    assert 'id="videoParts"' in (root / "app/templates/meeting.html").read_text()

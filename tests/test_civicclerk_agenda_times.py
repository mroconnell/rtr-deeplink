"""CivicClerk agenda items that have no trustworthy time (WO-2056).

Every fixture is a real API response fetched 2026-12-27. `probe_duration`
is stubbed with the length ffprobe reported for that same video that day,
so no test touches the network.
"""

import json

import pytest
from fastapi.testclient import TestClient

import archive.main
from app.platforms import media_probe
from app.platforms.civicclerk import CivicClerkAssetFinder, _agenda_title
from app.platforms.models import AgendaItem, ResolvedMeeting, TranscriptSegment
from archive.db import crud
from archive.utils.clips import clip_entries

from aiohttp_mock import FakeResponse, mock_session
from conftest import load_fixture

archive_client = TestClient(archive.main.app)


async def _resolve(monkeypatch, tenant, event_id, *, duration=None, meeting_id=None):
    probed = []

    async def fake_probe(media_url, *, source_page_url):
        probed.append(media_url)
        return duration

    monkeypatch.setattr(media_probe, "probe_duration", fake_probe)
    api = f"https://{tenant}.api.civicclerk.com/v1"
    routes = {
        f"{api}/Events/{event_id}": f"{tenant}_event{event_id}.json",
        f"{api}/EventsMedia/{event_id}": f"{tenant}_media{event_id}.json",
    }
    if meeting_id:
        routes[f"{api}/Meetings/{meeting_id}"] = f"{tenant}_meeting{meeting_id}.json"
    with mock_session(
        {u: FakeResponse(text=load_fixture("civicclerk", f)) for u, f in routes.items()}
    ):
        result = await CivicClerkAssetFinder().resolve(
            f"https://{tenant}.portal.civicclerk.com/event/{event_id}/overview"
        )
    return result, probed


def _untimed(result):
    return [getattr(item, "untimed", False) for item in result.agenda_items]


async def test_all_zero_marks_are_untimed_and_need_no_probe(monkeypatch):
    result, probed = await _resolve(monkeypatch, "chickashaok", 1394)
    assert len(result.agenda_items) == 16
    assert all(_untimed(result))
    assert probed == []


async def test_time_of_day_marks_convert_when_video_is_the_whole_stream(monkeypatch):
    # Streamed 11,594 s, video 11,590 s. Heard at these points in the video:
    # the pledge at 889, and at 8938 "Commissioner Eddington wanted to
    # appoint a new zoning board member".
    result, _ = await _resolve(
        monkeypatch, "santarosacofl", 1231, duration=11589.674667
    )
    timed = {i.text: i.start for i in result.agenda_items if not _is_untimed(i)}
    assert timed["1.2. Pledge"] == 889
    assert timed["5.3. Commissioner Eddington - Zoning Board Appointment"] == 8938
    # 19 of the 38 marks were never set (0): listed, but without a time.
    assert len(timed) == 19 and sum(_untimed(result)) == 19
    # Agenda order is kept once some items have no time.
    assert result.agenda_items[0].text == "1. Call to Order"
    assert all(i.end >= i.start for i in result.agenda_items)
    assert result.video_duration_seconds == 11589.674667


def _is_untimed(item):
    return getattr(item, "untimed", False)


async def test_time_of_day_marks_stay_untimed_when_video_is_not_the_whole_stream(
    monkeypatch,
):
    # Streamed 2,120 s, video 1,955.53 s. The rule would put "Call to Order"
    # at 80 s and executive session at 216 s; they are heard at 35 and 49 s.
    result, _ = await _resolve(monkeypatch, "chickashaok", 1584, duration=1955.53)
    assert len(result.agenda_items) == 8
    assert all(_untimed(result))
    assert result.agenda_items[-1].text == "Motion to Adjourn."


async def test_marks_on_another_clock_stay_untimed(monkeypatch):
    # Marks run from 259212, which is 3 days + 12 s, not a time of day.
    result, _ = await _resolve(monkeypatch, "twinfallsid", 6228, duration=5158.99)
    assert len(result.agenda_items) == 8
    assert all(_untimed(result))


async def test_time_of_day_marks_with_unknown_length_stay_untimed(monkeypatch):
    result, _ = await _resolve(monkeypatch, "chickashaok", 1584, duration=None)
    assert all(_untimed(result))


async def test_only_marks_past_the_end_of_the_video_lose_their_time(monkeypatch):
    result, _ = await _resolve(monkeypatch, "hendersontx", 176, duration=1853.324)
    assert [i.start for i in result.agenda_items if not _is_untimed(i)] == [
        368,
        882,
        1756,
        1781,
    ]
    assert _untimed(result) == [False] * 4 + [True] * 4


async def test_event_without_bookmarks_lists_its_published_agenda(monkeypatch):
    # No video, no bookmarks: the event Ryan asked about.
    result, _ = await _resolve(monkeypatch, "chickashaok", 1590, meeting_id=1098)
    assert not result.video_url
    assert len(result.agenda_items) == 8
    assert all(_untimed(result))
    assert result.agenda_items[1].text == "2. Citizen Comments."


async def test_nested_agenda_with_markup_is_flattened_to_plain_text(monkeypatch):
    result, _ = await _resolve(monkeypatch, "clarksvilletn", 1712, meeting_id=1329)
    texts = [i.text for i in result.agenda_items]
    assert len(texts) == 11
    assert any("Gas & Water Committee" in t for t in texts)
    assert any("ORDINANCE 57-2023-24 (First Reading) An ordinance" in t for t in texts)
    assert not any("<" in t for t in texts)


async def test_unpublished_agenda_is_not_shown(monkeypatch):
    # Synthetic: the real Chickasha tree with the vendor's own flag flipped.
    # The flag is real (False on e.g. Wyandotte County KS event 3554).
    meeting = json.loads(load_fixture("civicclerk", "chickashaok_meeting1098.json"))
    meeting["agendaIsPublish"] = False
    url = "https://chickashaok.api.civicclerk.com/v1/Meetings/1098"
    with mock_session({url: FakeResponse(text=json.dumps(meeting))}):
        items = await CivicClerkAssetFinder._fetch_agenda_outline(
            "https://chickashaok.api.civicclerk.com/v1", {"agendaId": 1098}
        )
    assert items == []


def test_struck_out_text_is_dropped():
    # Real title, Los Altos Hills CA event 4567 (shortened).
    assert (
        _agenda_title(
            'One Hundred <s data-pasted="true">Eight</s> Twelve Thousand '
            "<s>($108,000.00)</s> ($112,320.00)"
        )
        == "One Hundred Twelve Thousand ($112,320.00)"
    )


def test_untimed_flag_survives_serialising_and_reloading():
    result = ResolvedMeeting(
        platform="civicclerk",
        source_url="https://example.org",
        agenda_items=[
            AgendaItem(start=0, end=0, text="Heading", untimed=True),
            TranscriptSegment(start=5, end=9, text="Item"),
        ],
    )
    dumped = result.model_dump()["agenda_items"]
    assert dumped[0]["untimed"] is True
    assert "untimed" not in dumped[1]
    assert ResolvedMeeting(**result.model_dump()).agenda_items == result.agenda_items
    assert archive.main.AgendaItemIn(**dumped[0]).untimed is True


def test_untimed_items_never_become_clips():
    assert clip_entries(
        [
            {"start": 0.0, "end": 0.0, "text": "Heading", "untimed": True},
            {"start": 5.0, "end": 9.0, "text": "Item"},
        ]
    ) == [{"start": 5, "end": 9, "text": "Item"}]


@pytest.mark.parametrize("video", [True, False])
async def test_meeting_page_shows_untimed_items_without_seek_links(video):
    slug = await crud.ingest_resolution(
        {
            "platform": "civicclerk",
            "source_url": f"https://chickashaok.portal.civicclerk.com/event/9{video:d}",
            "external_id": f"civicclerk:wo2056:{video:d}",
            "title": "Untimed Agenda Test",
            "date": "2026-12-08",
            "jurisdiction": "Chickasha, OK",
            "video_url": "https://cpmedia.azureedge.net/x/a.mp4" if video else None,
            "video_format": "mp4" if video else None,
            "segments": [],
            "agenda_items": [
                {"start": 0.0, "end": 0.0, "text": "Plain heading", "untimed": True}
            ]
            + ([{"start": 65.0, "end": 90.0, "text": "Timed item"}] if video else []),
            "transcript_warnings": [],
        },
        f"https://chickashaok.portal.civicclerk.com/event/9{video:d}",
    )
    slug = slug["slug"] if isinstance(slug, dict) else slug
    html = archive_client.get(f"/m/{slug}").text
    agenda = html[html.index('<div class="agenda-section">') :]
    first = agenda[agenda.index('id="agenda-0"') :].split("</div>")[0]
    assert "Plain heading" in first
    assert "data-start" not in first and "segment-timestamp" not in first
    # The "no per-item timestamps" note is about a video; none here, no note.
    assert "aren't clickable" not in agenda
    if video:
        second = agenda[agenda.index('id="agenda-1"') :].split("</div>")[0]
        assert 'data-start="65.0"' in second

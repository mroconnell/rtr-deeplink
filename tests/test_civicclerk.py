import json

import pytest
import yt_dlp

from app.platforms import media_probe
from app.platforms.base import CalendarPageError, register
from app.platforms.cablecast import CablecastAssetFinder
from app.platforms.civicclerk import CivicClerkAssetFinder, _reconstruct_cdn_stream_url
from app.platforms.youtube import YouTubeAssetFinder

from aiohttp_mock import FakeResponse, mock_session
from conftest import load_fixture, load_fixture_bytes


def _boxcast_channel_broadcasts_url(channel_id):
    return (
        f"https://rest.boxcast.com/channels/{channel_id}/broadcasts?l=50&s=-starts_at"
    )


def _boxcast_broadcast_url(broadcast_id):
    return f"https://rest.boxcast.com/broadcasts/{broadcast_id}"


@pytest.fixture(autouse=True)
def _no_real_video_length_probe(monkeypatch):
    """Bookmarks can trigger a header-only ffprobe (WO-2056); "unknown" here.
    tests/test_civicclerk_agenda_times.py covers what a known length does."""

    async def _unknown(media_url, *, source_page_url):
        return None

    monkeypatch.setattr(media_probe, "probe_duration", _unknown)


def _boxcast_view_url(broadcast_id):
    return f"https://rest.boxcast.com/broadcasts/{broadcast_id}/view"


def _boxcast_account_url(account_id):
    return f"https://rest.boxcast.com/accounts/{account_id}"


async def test_resolve_real_event_with_video_and_agenda_bookmarks():
    # Real clovisca.api.civicclerk.com event 20, fetched live 2026-08-07 --
    # a direct mp4 (not the externalVideoUrl fallback) with 31 real agenda
    # bookmarks, the richest real CivicClerk sample found in this pass.
    url = "https://clovisca.portal.civicclerk.com/event/20/media"
    event_json = load_fixture("civicclerk", "clovisca_event20.json")
    media_json = load_fixture("civicclerk", "clovisca_media20.json")

    routes = {
        "https://clovisca.api.civicclerk.com/v1/Events/20": FakeResponse(
            status=200, text=event_json
        ),
        "https://clovisca.api.civicclerk.com/v1/EventsMedia/20": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.platform == "civicclerk"
    assert result.external_id == "civicclerk:clovisca.portal.civicclerk.com:20"
    assert result.title == "City Council Meeting"
    assert result.date == "2026-04-13"
    assert result.jurisdiction == "Clovis, CA"
    assert result.video_url == "https://cpmedia.azureedge.net/clovisca/f32a4ab02f.mp4"
    assert result.video_format == "mp4"
    assert len(result.agenda_items) == 31
    # Several real bookmarks share markerTimeStart=0 (category headers with
    # no real timestamp, e.g. "Presentations/Proclamations") and sort ahead
    # of the first real timed item ("Call to Order" at 855s) -- confirmed
    # against the actual live API response, not assumed from field names.
    assert result.agenda_items[0].start == 0.0
    assert "Call to Order" in [item.text for item in result.agenda_items]
    # Real sample has no populated caption/transcript fields -- confirmed
    # unverified path per BACKLOG.md, not silently treated as success.
    assert result.segments == []
    assert any("no caption" in w.lower() for w in result.transcript_warnings)
    # Real gap found + fixed 2026-08-31: this event's own publishedFiles
    # (already fetched, previously used only for jurisdiction-guessing
    # plaintext) carries both a vendor-typed "Agenda" and "Agenda Packet"
    # entry -- confirmed real on this exact fixture, fileId 1555/1557.
    assert result.agenda_link == (
        "https://clovisca.api.civicclerk.com/v1/Meetings/"
        "GetMeetingFile(fileId=1555,plainText=false)"
    )
    assert result.packet_link == (
        "https://clovisca.api.civicclerk.com/v1/Meetings/"
        "GetMeetingFile(fileId=1557,plainText=false)"
    )


async def test_resolve_real_event_with_only_stream_links_2026_10():
    # Real anacorteswa event 1452, captured live 2026-10-17. Since about
    # 2026-10 every publishedFiles entry has "url": null and only a
    # streamUrl; the old GetMeetingFile(...) address answers 404. Only the
    # two routes below are mocked, so any plain-text lookup would fail.
    url = "https://anacorteswa.portal.civicclerk.com/event/1452/media"
    routes = {
        "https://anacorteswa.api.civicclerk.com/v1/Events/1452": FakeResponse(
            status=200,
            text=load_fixture("civicclerk", "anacorteswa_event1452_2026-10-17.json"),
        ),
        "https://anacorteswa.api.civicclerk.com/v1/EventsMedia/1452": FakeResponse(
            status=200,
            text=load_fixture("civicclerk", "anacorteswa_media1452_2026-10-17.json"),
        ),
    }
    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)
    assert result.date == "2026-09-08"
    assert (
        result.video_url == "https://cpmedia.azureedge.net/anacorteswa/049387fecb.mp4"
    )
    assert result.agenda_link == (
        "https://anacorteswa.api.civicclerk.com/v1/Meetings/"
        "GetMeetingFileStream(fileId=4213,plainText=false)"
    )
    assert result.packet_link == (
        "https://anacorteswa.api.civicclerk.com/v1/Meetings/"
        "GetMeetingFileStream(fileId=4219,plainText=false)"
    )


async def test_same_event_recaptured_now_has_only_a_stream_link():
    # Real kaysvilleut event 823 again, captured live 2026-10-17. Its
    # 2026-08 fixture (kaysvilleut_event823.json) has a `url`; the same
    # event now has none, which is the API change itself.
    url = "https://kaysvilleut.portal.civicclerk.com/event/823/media"
    routes = {
        "https://kaysvilleut.api.civicclerk.com/v1/Events/823": FakeResponse(
            status=200,
            text=load_fixture("civicclerk", "kaysvilleut_event823_2026-10-17.json"),
        ),
        "https://kaysvilleut.api.civicclerk.com/v1/EventsMedia/823": FakeResponse(
            status=200,
            text=load_fixture("civicclerk", "kaysvilleut_media823_2026-10-17.json"),
        ),
    }
    event = json.loads(
        load_fixture("civicclerk", "kaysvilleut_event823_2026-10-17.json")
    )
    assert all(f["url"] is None for f in event["publishedFiles"])
    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)
    assert result.agenda_link == (
        "https://kaysvilleut.api.civicclerk.com/v1/Meetings/"
        "GetMeetingFileStream(fileId=1556,plainText=false)"
    )
    assert result.packet_link is None


async def test_resolve_event_with_external_video_and_no_bookmarks(monkeypatch):
    # Real event 17 -- externalVideoUrl (a YouTube live link) instead of a
    # direct videoUrl, and zero eventBookmarks/caption tracks. Fetched live
    # 2026-08-07; unlike event 20, event 17's own mediaStreamPath/
    # mediaSourcePathMp4 fields are genuinely empty, so this actually
    # exercises the externalVideoUrl fallback branch rather than shadowing
    # it with a same-event direct video field.
    #
    # Real gap found + fixed 2026-08-16: video_format used to come back
    # None for this exact shape (a youtube.com URL has no recognized file
    # extension), which meant the frontend's iframe+Player-API playback
    # path never triggered -- not just a missing-captions gap, the video
    # may not have played at all. Now delegates to
    # YouTubeAssetFinder.resolve_video_id() the same way escribe.py/
    # primegov.py/civicweb.py/clerkbase.py already do.
    monkeypatch.setattr(
        YouTubeAssetFinder,
        "_extract_info",
        lambda video_id: {
            "title": "Clovis City Council — YouTube live stream",
            "uploader": "cityofclovis",
            "upload_date": "20260107",
            "duration": 7200,
            "_chosen_track": (
                "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nCall to order.\n".encode(
                    "utf-8"
                ),
                "en",
                True,
            ),
        },
    )
    url = "https://clovisca.portal.civicclerk.com/event/17/media"
    event_json = load_fixture("civicclerk", "clovisca_event17.json")
    media_json = load_fixture("civicclerk", "clovisca_media17.json")

    routes = {
        "https://clovisca.api.civicclerk.com/v1/Events/17": FakeResponse(
            status=200, text=event_json
        ),
        "https://clovisca.api.civicclerk.com/v1/EventsMedia/17": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.platform == "civicclerk"
    # Canonical embed-URL form, same as every other delegating adapter --
    # not the raw watch/live URL CivicClerk's own API happened to store.
    assert result.video_url == "https://www.youtube.com/embed/2SkDu11i3hQ"
    assert result.video_format == "youtube"
    assert result.agenda_items == []
    # CivicClerk's own caption fields were empty for this event -- real
    # captions now come from the YouTube delegation fallback instead of
    # segments staying empty forever.
    assert len(result.segments) == 1
    assert result.segments[0].text == "Call to order."
    # YouTube's video length is copied through for the partial-transcript
    # check (WO-923).
    assert result.video_duration_seconds == 7200.0


async def test_resolve_surfaces_youtube_bot_block_video_warning(monkeypatch):
    # Same drop bug as hyland.py (fixed 2026-08-29, see that file's own
    # regression test): when yt-dlp's own fetch for the delegated video id
    # hits YouTube's anti-bot block (yt_dlp.utils.DownloadError -- the
    # same real, live block documented in youtube.py's resolve_video_id()),
    # that call still returns a playable ResolvedMeeting with a real
    # video_warnings message -- but civicclerk.py copied video_url/
    # video_format off youtube_delegated without also copying
    # video_warnings, so a bot-blocked event looked identical to a fully
    # successful delegation. No real CivicClerk customer has been caught
    # live with this exact failure yet -- this reuses the same event 17
    # fixture as the test above (a confirmed-real YouTube-delegation
    # shape), just forcing yt-dlp's extraction to fail instead of mocking
    # a successful track.
    def _raise_download_error(video_id):
        raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot.")

    monkeypatch.setattr(YouTubeAssetFinder, "_extract_info", _raise_download_error)

    url = "https://clovisca.portal.civicclerk.com/event/17/media"
    event_json = load_fixture("civicclerk", "clovisca_event17.json")
    media_json = load_fixture("civicclerk", "clovisca_media17.json")

    routes = {
        "https://clovisca.api.civicclerk.com/v1/Events/17": FakeResponse(
            status=200, text=event_json
        ),
        "https://clovisca.api.civicclerk.com/v1/EventsMedia/17": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.platform == "civicclerk"
    # The embed URL needs no network call, so playback still works even
    # though yt-dlp's metadata/caption fetch was blocked.
    assert result.video_url == "https://www.youtube.com/embed/2SkDu11i3hQ"
    assert result.video_format == "youtube"
    assert result.video_warnings == [
        "YouTube is currently blocking automated caption requests from our server, so "
        "no transcript is available for this video — but it should still play fine "
        "above."
    ]
    assert result.segments == []


async def test_resolve_event_with_boxcast_external_media_url():
    # Real inglesidetx.api.civicclerk.com event 597, fetched live
    # 2026-09-11 (WO-227b) -- Ingleside, TX's own externalMediaUrl/
    # externalVideoUrl is a `boxcast.tv/view/{...}` link, a single-
    # broadcast pseudo-channel (module docstring of boxcast.py) whose one
    # real broadcast is `wy23lw2mql7huswthwqq` ("City of Ingleside
    # Regular Council Meeting", 2026-09-08, account `svrz7tfb78axctgkl2ql`
    # -- confirmed live to have NO subtitle track, i.e. genuinely
    # video-only). Same delegation shape as the YouTube case above:
    # CivicClerk's own title/date/jurisdiction win, only video_url/
    # video_format/warnings come from the delegated resolve.
    url = "https://inglesidetx.portal.civicclerk.com/event/597/media"
    event_json = load_fixture("civicclerk", "inglesidetx_event597.json")
    media_json = load_fixture("civicclerk", "inglesidetx_media597.json")

    boxcast_channel_id = (
        "city-of-ingleside-regular-council-meeting-okftysv6biolmfmu9du3"
    )
    broadcast_id = "wy23lw2mql7huswthwqq"
    account_id = "svrz7tfb78axctgkl2ql"
    broadcast_full = {
        "id": broadcast_id,
        "name": "City of Ingleside Regular Council Meeting",
        "starts_at": "2026-09-08T23:25:00Z",
        "stops_at": "2026-09-09T02:17:00Z",
        "timeframe": "past",
        "time_zone_offset": -300,
        "account_id": account_id,
        "channel_id": boxcast_channel_id,
    }
    view = {
        "status": "recorded",
        "playlist": "https://play.boxcast.com/p/kp3dsayvaooacurabdbp/v/all.m3u8"
        "?Expires=1789329408&Signature=sigi&Key-Pair-Id=xyz",
    }
    account = {
        "id": account_id,
        "name": "City of Ingleside, TX",
        "channel_id": "l7unw3galf5is6bkahlt",
    }
    # Real master playlist for this broadcast confirmed live to carry NO
    # subtitle track (unlike Atlantic City's/St. Louis County's/Livermore
    # Falls'/Bartow's real BoxCast captions -- see boxcast.py's module
    # docstring and tests/test_boxcast.py) -- genuinely video-only.
    master_m3u8 = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1006635,CODECS="avc1.42001e,mp4a.40.2",'
        "RESOLUTION=426x240\n"
        "https://play.boxcast.com/p/kp3dsayvaooacurabdbp/v/240p.m3u8"
        "?Expires=1789257600&Signature=sigi2&Key-Pair-Id=xyz\n"
    )

    routes = {
        "https://inglesidetx.api.civicclerk.com/v1/Events/597": FakeResponse(
            status=200, text=event_json
        ),
        "https://inglesidetx.api.civicclerk.com/v1/EventsMedia/597": FakeResponse(
            status=200, text=media_json
        ),
        _boxcast_channel_broadcasts_url(boxcast_channel_id): FakeResponse(
            status=200, text=json.dumps([broadcast_full])
        ),
        _boxcast_broadcast_url(broadcast_id): FakeResponse(
            status=200, text=json.dumps(broadcast_full)
        ),
        _boxcast_view_url(broadcast_id): FakeResponse(
            status=200, text=json.dumps(view)
        ),
        _boxcast_account_url(account_id): FakeResponse(
            status=200, text=json.dumps(account)
        ),
        view["playlist"]: FakeResponse(status=200, text=master_m3u8),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.platform == "civicclerk"
    # Same source_url-preserving choice as the YouTube delegation above --
    # "View original source" keeps pointing at the CivicClerk event page,
    # not the boxcast.tv URL discovered behind the scenes.
    assert result.source_url == url
    assert result.external_id == "civicclerk:inglesidetx.portal.civicclerk.com:597"
    assert result.title == "City Council Meeting"
    # Ingleside's real categoryName is "General" -- the one confirmed
    # non-informative value found live (WO-904), filtered to None rather
    # than shipped as a fake body.
    assert result.meeting_body is None
    assert result.date == "2026-09-08"
    assert result.video_url == view["playlist"]
    assert result.video_format == "m3u8"
    # No captions on either side (CivicClerk's own fields are empty for
    # this event, and BoxCast's real master playlist for this broadcast
    # has no subtitle track) -- honest video-only, not silently blank.
    assert result.segments == []
    assert any(
        "no caption" in w.lower() or "no transcript" in w.lower()
        for w in result.transcript_warnings
    )


async def test_resolve_event_with_cablecast_external_media_url():
    # WO-291 (2026-09-17): some CivicClerk customers' externalVideoUrl/
    # externalMediaUrl points at a Cablecast show page instead of a direct
    # file or YouTube/BoxCast link -- the same shape of gap PR #206 already
    # fixed for primegov.py's own Swagit/Granicus delegation. Confirmed
    # real and currently unqueued on three real CivicClerk customers
    # (Belle Meade city TN, Oak Hill city TN, West Lake Hills city TX --
    # see BACKLOG.md's WO-290 entry). This synthetic payload mirrors the
    # real URL shape Excelsior, MN's meeting used before it was worked
    # around by hand (WO-363b, BACKLOG_DONE.md): a
    # `reflect-*.cablecast.tv/CablecastPublicSite/show/{id}?site=N` link,
    # resolved via CablecastAssetFinder's CablecastPublicSite API path
    # (two plain JSON calls, no HTML scraping -- see cablecast.py's
    # `_resolve_publicsite()`). `get_finder("cablecast")` needs the
    # registry populated -- same explicit `register()` pattern
    # test_primegov.py already uses for its own Swagit/Granicus
    # delegation tests.
    register(CablecastAssetFinder())

    url = "https://excelsiormn.portal.civicclerk.com/event/900/media"
    event_json = (
        '{"id": 900, "eventName": "City Council Meeting", '
        '"eventDate": "2026-09-08T23:00:00Z", '
        '"eventLocation": {"city": "Excelsior", "state": "Minnesota", "zipCode": "55331"}}'
    )
    media_json = (
        '{"id": 900, "externalVideoUrl": '
        '"https://reflect-lmcc.cablecast.tv/CablecastPublicSite/show/57831?site=1", '
        '"eventBookmarks": []}'
    )

    show_payload = {
        "show": {
            "title": "Excelsior City Council Meeting",
            "eventDate": "2026-09-08T23:00:00",
            "vods": [4242],
        }
    }
    vod_payload = {
        "vod": {"url": "https://reflect-lmcc.cablecast.tv/store/4242/vod.mp4"}
    }

    routes = {
        "https://excelsiormn.api.civicclerk.com/v1/Events/900": FakeResponse(
            status=200, text=event_json
        ),
        "https://excelsiormn.api.civicclerk.com/v1/EventsMedia/900": FakeResponse(
            status=200, text=media_json
        ),
        "https://reflect-lmcc.cablecast.tv/cablecastapi/v1/shows/57831": FakeResponse(
            status=200, text=json.dumps(show_payload)
        ),
        "https://reflect-lmcc.cablecast.tv/cablecastapi/v1/vods/4242": FakeResponse(
            status=200, text=json.dumps(vod_payload)
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.platform == "civicclerk"
    # Same source_url-preserving choice as the YouTube/BoxCast delegations
    # above -- "View original source" keeps pointing at the CivicClerk
    # event page, not the Cablecast URL discovered behind the scenes.
    assert result.source_url == url
    assert result.external_id == "civicclerk:excelsiormn.portal.civicclerk.com:900"
    assert result.jurisdiction == "Excelsior, Minnesota"
    assert result.video_url == "https://reflect-lmcc.cablecast.tv/store/4242/vod.mp4"
    assert result.video_format == "mp4"
    # CablecastPublicSite has no confirmed transcript source at all (see
    # cablecast.py's own module docstring) -- honest video-only, not
    # silently blank.
    assert result.segments == []
    assert any(
        "no caption" in w.lower() or "no transcript" in w.lower()
        for w in result.transcript_warnings
    )


async def test_resolve_real_event_with_populated_srt_captions():
    # Real emporiaks.api.civicclerk.com event 585 (user-supplied example,
    # 2026-08-08) -- the first real CivicClerk sample found with actually
    # populated closedCaptionTracks, after three earlier sample cities
    # (Clovis CA, Highland CA, Lino Lakes MN) all had these null/empty.
    # The real file is .srt, not .vtt -- confirms the format this schema
    # actually uses in practice, previously only assumed from field names.
    url = "https://emporiaks.portal.civicclerk.com/event/585/media"
    event_json = load_fixture("civicclerk", "emporiaks_event585.json")
    media_json = load_fixture("civicclerk", "emporiaks_media585.json")
    captions_srt = load_fixture_bytes("civicclerk", "emporiaks_585_captions.srt")

    caption_url = "https://cpmedia.azureedge.net/emporiaks/ClosedCaption/07222026172024531-585.srt"
    routes = {
        "https://emporiaks.api.civicclerk.com/v1/Events/585": FakeResponse(
            status=200, text=event_json
        ),
        "https://emporiaks.api.civicclerk.com/v1/EventsMedia/585": FakeResponse(
            status=200, text=media_json
        ),
        caption_url: FakeResponse(status=200, raw=captions_srt),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.external_id == "civicclerk:emporiaks.portal.civicclerk.com:585"
    assert result.title == "Commission Meeting"
    # Real categoryName (WO-904) -- an independent grouping, not a repeat
    # of eventName.
    assert result.meeting_body == "City Commission Meetings"
    assert result.date == "2026-07-22"
    assert result.jurisdiction == "Emporia, KS"
    assert result.video_url == "https://cpmedia.azureedge.net/emporiaks/ab8f5fbb5f.mp4"
    # Real file has 3677 real cues once SRT sequence-number lines are
    # correctly stripped (see test_vtt_parser.py's parse_srt tests for the
    # corruption this guards against) -- confirmed against the live API.
    assert len(result.segments) == 3677
    assert result.transcript_language == "en"
    assert result.transcript_warnings == []
    assert len(result.agenda_items) == 26
    # Spot-check real content, not just counts.
    assert result.segments[3].text == "Meeting to order."


async def test_resolve_reconstructs_video_url_from_relative_media_stream_path():
    # Real kaysvilleut.api.civicclerk.com event 823, fetched live
    # 2026-08-31 (WO-88, see BACKLOG_DONE.md) -- media.videoUrl is "",
    # so the chain used to fall through to event.mediaStreamPath
    # unmodified: "stream/KAYSVILLEUT/87a33df6-4669-4c97-a6fe-
    # 3e5c25fadd0f.mp3", a relative CDN path with no scheme/host, which
    # ffprobe/ffmpeg can never open. _reconstruct_cdn_stream_url() turns
    # that into the real, live-confirmed absolute URL below (a real 200,
    # 101999092 bytes, application/octet-stream). Also confirms the
    # reconstructed URL wins over media.externalVideoUrl (a real but
    # unplayable docpop.aspx viewer link this fixture also carries) --
    # the direct media file is always preferable when both exist.
    url = "https://kaysvilleut.portal.civicclerk.com/event/823/media"
    event_json = load_fixture("civicclerk", "kaysvilleut_event823.json")
    media_json = load_fixture("civicclerk", "kaysvilleut_media823.json")

    routes = {
        "https://kaysvilleut.api.civicclerk.com/v1/Events/823": FakeResponse(
            status=200, text=event_json
        ),
        "https://kaysvilleut.api.civicclerk.com/v1/EventsMedia/823": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert (
        result.video_url
        == "https://cpmedia.azureedge.net/kaysvilleut/87a33df6-4669-4c97-a6fe-3e5c25fadd0f.mp3"
    )
    # Real categoryName "City Council" (WO-904) -- a work session's own
    # eventName ("City Council Work Session") still differs from it,
    # confirming the category is a real grouping, not an eventName echo.
    assert result.meeting_body == "City Council"
    assert result.video_format == "mp3"
    assert result.video_warnings == []
    # Same real fixture's publishedFiles has "Agenda" and "Minutes" but no
    # "Agenda Packet" entry -- confirms agenda_link is still populated and
    # packet_link correctly comes back None rather than guessing, when a
    # tenant genuinely doesn't publish a separate packet for this event.
    assert result.agenda_link == (
        "https://kaysvilleut.api.civicclerk.com/v1/Meetings/"
        "GetMeetingFile(fileId=1556,plainText=false)"
    )
    assert result.packet_link is None


def test_reconstruct_cdn_stream_url_edge_cases():
    # The real shape: "stream/{TENANT}/{filename}" -> lowercase the
    # tenant segment, drop the "stream/" prefix, prefix the CDN host.
    assert (
        _reconstruct_cdn_stream_url("stream/KAYSVILLEUT/abc-123.mp3")
        == "https://cpmedia.azureedge.net/kaysvilleut/abc-123.mp3"
    )
    # Already absolute -- returned unchanged, never double-prefixed.
    assert (
        _reconstruct_cdn_stream_url("https://cpmedia.azureedge.net/x/y.mp4")
        == "https://cpmedia.azureedge.net/x/y.mp4"
    )
    # Empty/falsy -- None, not a broken URL.
    assert _reconstruct_cdn_stream_url("") is None
    # No "/" at all after stripping "stream/" -- unfamiliar shape,
    # decline rather than guess.
    assert _reconstruct_cdn_stream_url("stream/justafilename.mp3") is None
    assert _reconstruct_cdn_stream_url("nofolder.mp3") is None


async def test_resolve_caption_fetch_failure_is_logged(caplog):
    # 2026-08-28: _fetch_captions()'s non-200 branch used to be silent.
    # Reuses the same real Emporia, KS fixtures as the test above, but
    # with the caption URL 404ing instead of succeeding.
    url = "https://emporiaks.portal.civicclerk.com/event/585/media"
    event_json = load_fixture("civicclerk", "emporiaks_event585.json")
    media_json = load_fixture("civicclerk", "emporiaks_media585.json")
    caption_url = "https://cpmedia.azureedge.net/emporiaks/ClosedCaption/07222026172024531-585.srt"
    routes = {
        "https://emporiaks.api.civicclerk.com/v1/Events/585": FakeResponse(
            status=200, text=event_json
        ),
        "https://emporiaks.api.civicclerk.com/v1/EventsMedia/585": FakeResponse(
            status=200, text=media_json
        ),
        caption_url: FakeResponse(status=404),
    }

    with caplog.at_level("WARNING"):
        with mock_session(routes):
            result = await CivicClerkAssetFinder().resolve(url)

    assert result.segments == []
    assert any("caption fetch got HTTP 404" in r.message for r in caplog.records)


async def test_resolve_fills_in_missing_state_via_shared_lookup():
    # Synthetic -- every real CivicClerk sample found so far (Clovis CA,
    # Emporia KS, Highland CA, Lino Lakes MN) already has eventLocation.state
    # populated, so this exact gap is unconfirmed in the wild (see
    # BACKLOG.md's "no-state jurisdiction audit"). Exercises the fallback
    # in case a real customer with a blank state ever shows up: an
    # unambiguous city name should still resolve a real state via the same
    # shared gazetteer lookup every free-text adapter uses.
    url = "https://example.portal.civicclerk.com/event/2/media"
    event_json = (
        '{"id": 2, "eventName": "Test Meeting", "eventDate": "2026-01-01T00:00:00Z", '
        '"eventLocation": {"city": "Fresno", "state": ""}}'
    )
    media_json = '{"id": 2, "videoUrl": "https://cpmedia.azureedge.net/example/b.mp4", "eventBookmarks": []}'

    routes = {
        "https://example.api.civicclerk.com/v1/Events/2": FakeResponse(
            status=200, text=event_json
        ),
        "https://example.api.civicclerk.com/v1/EventsMedia/2": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.jurisdiction == "Fresno, CA"


async def test_resolve_falls_back_to_jurisdiction_chain_when_location_is_fully_blank():
    # Real gap found live 2026-08-15 on Los Altos Hills, CA (event 4567):
    # eventLocation.city AND .state both null, not just a missing state,
    # so the state-only fallback above never fires and jurisdiction used
    # to come back None. `extract_jurisdiction_chain()`'s validated-
    # subdomain tier resolves this correctly from the URL alone --
    # "losaltoshillsca" -> wordninja -> "Los Altos Hills" -- confirmed
    # live in BACKLOG.md, no page_text/html needed.
    url = "https://losaltoshillsca.portal.civicclerk.com/event/4567/media"
    event_json = (
        '{"id": 4567, "eventName": "City Council Regular Meeting", '
        '"eventDate": "2026-06-18T00:00:00Z", "eventLocation": {"city": null, "state": null}}'
    )
    media_json = '{"id": 4567, "videoUrl": "https://cpmedia.azureedge.net/example/c.mp4", "eventBookmarks": []}'

    routes = {
        "https://losaltoshillsca.api.civicclerk.com/v1/Events/4567": FakeResponse(
            status=200, text=event_json
        ),
        "https://losaltoshillsca.api.civicclerk.com/v1/EventsMedia/4567": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.jurisdiction == "Los Altos Hills, CA"


async def test_resolve_falls_back_to_agenda_plaintext_when_subdomain_also_fails():
    # Path 2 of the same source entry as the test above (BACKLOG.md):
    # when eventLocation is blank AND the URL-only chain (subdomain alone)
    # also fails to validate -- unlike Los Altos Hills, where the
    # subdomain tier alone was already enough -- CivicClerk's own agenda
    # file is fetchable as plain text and is a richer, independent signal.
    # Real shape confirmed live on Los Altos Hills' actual agenda blob
    # ("Town of Los Altos Hills / City Council Regular Meeting Agenda /
    # Thursday, ..."); synthetic subdomain/place name here so this test
    # doesn't depend on the free tier above also failing to fire.
    url = "https://testgov123.portal.civicclerk.com/event/9/media"
    event_json = (
        '{"id": 9, "eventName": "City Council Meeting", '
        '"eventDate": "2026-06-18T00:00:00Z", "eventLocation": {"city": null, "state": null}, '
        '"publishedFiles": [{"type": "Agenda", "fileId": 8983, '
        '"url": "https://testgov123.api.civicclerk.com/v1/Meetings/GetMeetingFile(fileId=8983,plainText=false)"}]}'
    )
    media_json = '{"id": 9, "videoUrl": "https://cpmedia.azureedge.net/example/d.mp4", "eventBookmarks": []}'
    blob_url = "https://sasblob.example.com/agenda-8983.txt?sig=abc123"
    agenda_text = "Town of Galesburg / City Council Regular Meeting Agenda / Thursday, June 18, 2026"

    routes = {
        "https://testgov123.api.civicclerk.com/v1/Events/9": FakeResponse(
            status=200, text=event_json
        ),
        "https://testgov123.api.civicclerk.com/v1/EventsMedia/9": FakeResponse(
            status=200, text=media_json
        ),
        "https://testgov123.api.civicclerk.com/v1/Meetings/GetMeetingFile(fileId=8983,plainText=true)": FakeResponse(
            status=200, text=f'{{"blobUri": "{blob_url}"}}'
        ),
        blob_url: FakeResponse(status=200, text=agenda_text),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.jurisdiction == "Town of Galesburg"


async def test_resolve_text_fallback_for_unstructured_caption_format():
    # Synthetic, not real -- only .srt has ever been observed live on this
    # platform (event 585 above). Exercises the new fallback path in case
    # a future CivicClerk city serves a different format via
    # closedCaptionTracks; see BACKLOG.md.
    url = "https://example.portal.civicclerk.com/event/1/media"
    event_json = '{"id": 1, "eventName": "Test Meeting", "eventDate": "2026-01-01T00:00:00Z", "eventLocation": {}}'
    media_json = (
        '{"id": 1, "videoUrl": "https://cpmedia.azureedge.net/example/a.mp4", '
        '"closedCaptionTracks": [{"file": "https://cpmedia.azureedge.net/example/cc.sbv", '
        '"label": "English", "kind": "captions", "default": true}], "eventBookmarks": []}'
    )
    sbv_content = "0:00:01.000,0:00:02.000\nHello there."

    routes = {
        "https://example.api.civicclerk.com/v1/Events/1": FakeResponse(
            status=200, text=event_json
        ),
        "https://example.api.civicclerk.com/v1/EventsMedia/1": FakeResponse(
            status=200, text=media_json
        ),
        "https://cpmedia.azureedge.net/example/cc.sbv": FakeResponse(
            status=200, text=sbv_content
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert [s.text for s in result.segments] == ["Hello there."]
    assert any("plain text" in w for w in result.transcript_warnings)


async def test_resolve_county_tenant_uses_county_not_venue_city():
    # Synthetic payload built from the REAL St. Croix County, WI API
    # response (sccwi.api.civicclerk.com/v1/Events/25, fetched live
    # 2026-08-23): eventName "County Board of Supervisors",
    # eventLocation city "Hudson" / zip "54016". eventLocation is the
    # meeting VENUE's address, and Hudson is the county seat, so
    # production filed St. Croix County's board meetings under the
    # unrelated city government of Hudson, WI. The venue ZIP maps to
    # St. Croix County via the Census ZCTA crosswalk (verified against
    # the shipped zcta_county.csv), and the anchored county-body event
    # name is what licenses using it.
    url = "https://sccwi.portal.civicclerk.com/event/25/media"
    event_json = (
        '{"id": 25, "eventName": "County Board of Supervisors", '
        '"eventDate": "2025-01-07T17:00:00Z", '
        '"eventLocation": {"city": "Hudson", "state": "Wisconsin", "zipCode": "54016"}}'
    )
    media_json = '{"id": 25, "videoUrl": "https://cpmedia.azureedge.net/sccwi/a.mp4", "eventBookmarks": []}'

    routes = {
        "https://sccwi.api.civicclerk.com/v1/Events/25": FakeResponse(
            status=200, text=event_json
        ),
        "https://sccwi.api.civicclerk.com/v1/EventsMedia/25": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.jurisdiction == "St. Croix County, WI"


async def test_resolve_county_subdomain_signal_needs_zip_agreement():
    # Synthetic payloads from two more REAL tenants fetched live
    # 2026-08-23: lincolncoor (Lincoln County, OR -- eventName "Board of
    # Commissioners Meeting" carries no "County" word at all, so only
    # the "{name}co{st}" subdomain parse identifies the county, gated on
    # the venue ZIP 97365 mapping to the SAME county) and, as the
    # negative control, a city tenant whose subdomain merely contains
    # "co"+state-shaped letters must stay untouched ("sthelenaca" -- St.
    # Helena, CA, a real production customer -- parses as "sthelena"+
    # "ca"... which fails, and even a "...coca"-shaped city subdomain
    # fails the ZIP-agreement check).
    url = "https://lincolncoor.portal.civicclerk.com/event/1605/media"
    event_json = (
        '{"id": 1605, "eventName": "Board of Commissioners Meeting", '
        '"eventDate": "2024-05-15T17:00:00Z", '
        '"eventLocation": {"city": "Newport", "state": "Oregon", "zipCode": "97365"}}'
    )
    media_json = '{"id": 1605, "videoUrl": "https://cpmedia.azureedge.net/lincolncoor/a.mp4", "eventBookmarks": []}'

    routes = {
        "https://lincolncoor.api.civicclerk.com/v1/Events/1605": FakeResponse(
            status=200, text=event_json
        ),
        "https://lincolncoor.api.civicclerk.com/v1/EventsMedia/1605": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.jurisdiction == "Lincoln County, OR"

    # Negative control, direct unit call: St. Helena CA's real venue ZIP
    # 94574 maps to Napa County, but a plain city meeting shows neither
    # county signal, so the venue city stands.
    assert (
        CivicClerkAssetFinder._county_tenant_jurisdiction(
            "sthelenaca",
            {"eventName": "City Council Special Meeting"},
            {"city": "St. Helena", "state": "CA", "zipCode": "94574"},
        )
        is None
    )


# --- WO-1048 (2026-09-24): a county slug that also spells a city -----------
# `claycomo.portal.civicclerk.com` is Clay County, MO ("clay"+"co"+"mo").
# The real event below (fetched live 2026-09-24) has no venue address, no
# organization id, and the tenant's portal name is blank -- so the
# subdomain chain used to read "claycomo" as the village of Claycomo, MO,
# a separate real government inside the county.
CLAYCOMO_URL = "https://claycomo.portal.civicclerk.com/event/4967/media"
CLAYCOMO_API = "https://claycomo.api.civicclerk.com/v1"
CLAYCOMO_AGENDA_TEXT_URL = (
    f"{CLAYCOMO_API}/Meetings/GetMeetingFile(fileId=11367,plainText=true)"
)


def _claycomo_routes(event_json: str, categories_json: str = None) -> dict:
    routes = {
        f"{CLAYCOMO_API}/Events/4967": FakeResponse(status=200, text=event_json),
        f"{CLAYCOMO_API}/EventsMedia/4967": FakeResponse(
            status=200, text=load_fixture("civicclerk", "claycomo_media4967.json")
        ),
        CLAYCOMO_AGENDA_TEXT_URL: FakeResponse(status=404),
    }
    if categories_json is not None:
        routes[f"{CLAYCOMO_API}/EventCategories"] = FakeResponse(
            status=200, text=categories_json
        )
    return routes


def _claycomo_event_renamed(body: str) -> str:
    # Synthetic edit of the real event: the same tenant and payload, with
    # a non-county body name -- the shape a Park Board meeting on this
    # tenant would have. Only the three name fields change.
    event = json.loads(load_fixture("civicclerk", "claycomo_event4967.json"))
    for field in ("eventName", "agendaName", "categoryName", "eventCategoryName"):
        event[field] = body
    return json.dumps(event)


async def test_resolve_county_slug_with_county_body_names_the_county():
    # The real event's own categoryName is "Board of County Commission".
    # No EventCategories route: the event alone settles it.
    routes = _claycomo_routes(load_fixture("civicclerk", "claycomo_event4967.json"))
    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(CLAYCOMO_URL)
    assert result.jurisdiction == "Clay County, MO"
    assert result.meeting_body == "Board of County Commission"


async def test_resolve_county_slug_falls_back_to_the_tenants_own_categories():
    # Real EventCategories response: "Board of County Commission" is the
    # tenant's first category, so a Park Board event is still the county's.
    routes = _claycomo_routes(
        _claycomo_event_renamed("Park Board Meeting"),
        load_fixture("civicclerk", "claycomo_eventcategories.json"),
    )
    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(CLAYCOMO_URL)
    assert result.jurisdiction == "Clay County, MO"


async def test_resolve_county_slug_with_no_county_signal_names_no_place():
    # Synthetic categories with no county body at all: the slug could be
    # either government, so it must not name one -- a blank, not "Claycomo".
    categories = json.dumps(
        {"value": [{"id": 1, "categoryDesc": "Park Board Meeting"}]}
    )
    routes = _claycomo_routes(_claycomo_event_renamed("Park Board Meeting"), categories)
    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(CLAYCOMO_URL)
    assert result.jurisdiction is None


async def test_portal_root_returns_pick_list_of_meetings_with_video():
    # Real vallejoca.api.civicclerk.com/v1/Events, fetched live 2026-10-05
    # (trimmed to the fields the listing reads). vallejo.gov iframes the bare
    # portal root, which has no /event/<id> -- the case this pick-list serves.
    # Event 9046 (2x2 Committee Special Meeting, 2026-10-01) has a recording;
    # 9006 (cancelled) does not and must be left out.
    routes = {
        "https://vallejoca.api.civicclerk.com/v1/Events": FakeResponse(
            status=200, text=load_fixture("civicclerk", "vallejoca_events_listing.json")
        ),
    }
    with mock_session(routes):
        with pytest.raises(CalendarPageError) as exc_info:
            await CivicClerkAssetFinder().resolve(
                "https://vallejoca.portal.civicclerk.com/"
            )
    candidates = exc_info.value.candidates
    assert candidates
    urls = [c["url"] for c in candidates]
    assert "https://vallejoca.portal.civicclerk.com/event/9046/media" in urls
    assert not any("/event/9006/" in u for u in urls)
    assert all(c["title"] and c["date"] for c in candidates)


async def test_portal_root_with_no_events_raises_value_error():
    # Synthetic: no real CivicClerk tenant with an empty Events list has been
    # found yet; this only exercises the empty-listing branch.
    routes = {
        "https://emptyca.api.civicclerk.com/v1/Events": FakeResponse(
            status=200, text=json.dumps({"value": []})
        ),
    }
    with mock_session(routes):
        with pytest.raises(ValueError):
            await CivicClerkAssetFinder().resolve(
                "https://emptyca.portal.civicclerk.com/"
            )


# --- Portal listing paging (CivicClerk caps every Events page at 15) --------

_PAGING_API = "https://pagedca.api.civicclerk.com/v1/Events"


def _paging_event(i: int, **extra) -> dict:
    # Higher i = newer, so page 1 (newest) holds the highest ids.
    return {
        "id": i,
        "eventName": f"Meeting {i}",
        "eventDate": f"2026-{(i % 9) + 1:02d}-{(i % 27) + 1:02d}T18:00:00Z",
        "startDateTime": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
        **extra,
    }


def _paging_routes(pages: list, fail_on: int = None) -> dict:
    """Page N's nextLink is `<api>?$skiptoken=N+1`; page 1 is the bare URL
    (the finder passes its query as params, which the mock ignores)."""
    routes = {}
    for n, events in enumerate(pages, start=1):
        url = _PAGING_API if n == 1 else f"{_PAGING_API}?$skiptoken={n}"
        body = {"value": events}
        if n < len(pages):
            body["@odata.nextLink"] = f"{_PAGING_API}?$skiptoken={n + 1}"
        if n == fail_on:
            routes[url] = FakeResponse(status=500, text="boom")
        else:
            routes[url] = FakeResponse(status=200, text=json.dumps(body))
    return routes


async def _paged_candidates(routes: dict) -> list:
    with mock_session(routes):
        with pytest.raises(CalendarPageError) as exc_info:
            await CivicClerkAssetFinder().resolve(
                "https://pagedca.portal.civicclerk.com/"
            )
    return exc_info.value.candidates


async def test_portal_listing_follows_next_link_across_three_pages_then_stops():
    pages = [[_paging_event(p * 15 + k) for k in range(15)] for p in (2, 1, 0)]
    pages[2][0]["hasMedia"] = True  # oldest event, only on page 3
    routes = _paging_routes(pages)
    cands = await _paged_candidates(routes)
    # The page-3 recording is only reachable by following both nextLinks.
    assert [c["url"].split("/event/")[1] for c in cands] == ["0/media"]


async def test_portal_listing_without_media_offers_newest_across_pages():
    pages = [[_paging_event(p * 15 + k) for k in range(15)] for p in (2, 1, 0)]
    cands = await _paged_candidates(_paging_routes(pages))
    ids = [int(c["url"].split("/event/")[1].split("/")[0]) for c in cands]
    assert len(ids) == 25  # _PORTAL_LISTING_MAX, newest first
    assert ids == sorted(ids, reverse=True)
    assert ids[0] == 44


async def test_portal_listing_stops_at_scan_cap_and_page_cap():
    # Endless next links: reads at most 7 pages (105 events), keeps 100.
    class Counting(dict):
        hits = 0

        def __contains__(self, k):
            Counting.hits += 1
            return super().__contains__(k)

    pages = [[_paging_event(p * 15 + k) for k in range(15)] for p in range(10)]
    routes = _paging_routes(pages)
    cands = await _paged_candidates(Counting(routes))
    assert Counting.hits == 7
    assert len(cands) == 25


async def test_portal_listing_hasmedia_and_mobile_fields_count_as_video():
    page = [
        _paging_event(5),
        _paging_event(4, hasMedia=True),
        _paging_event(3, mobileMediaStreamPath="https://cdn.example/x.m3u8"),
        _paging_event(2, mobileMediaSourcePath="https://cdn.example/x.mp4"),
        _paging_event(1, youtubeVideoId="abc"),
        _paging_event(0, hasMedia=False, mediaSourcePath=""),
    ]
    cands = await _paged_candidates(_paging_routes([page]))
    ids = [int(c["url"].split("/event/")[1].split("/")[0]) for c in cands]
    assert ids == [4, 3, 2, 1]  # media first, newest first; 5 and 0 left out


async def test_portal_listing_real_page_without_media_falls_back_to_newest():
    # Real brandonms.api.civicclerk.com/v1/Events page (2026-10-06): 15
    # events, hasMedia false on all, with a real nextLink to page 2.
    raw = json.loads(load_fixture("civicclerk", "brandonms_events_page1_nomedia.json"))
    assert len(raw["value"]) == 15 and raw["@odata.nextLink"]
    api = "https://brandonms.api.civicclerk.com/v1/Events"
    routes = {
        api: FakeResponse(status=200, text=json.dumps(raw)),
        raw["@odata.nextLink"]: FakeResponse(
            status=200, text=json.dumps({"value": []})
        ),
    }
    with mock_session(routes):
        with pytest.raises(CalendarPageError) as exc_info:
            await CivicClerkAssetFinder().resolve(
                "https://brandonms.portal.civicclerk.com/"
            )
    cands = exc_info.value.candidates
    assert len(cands) == 15
    assert cands[0]["url"].endswith("/event/376/media")


async def test_portal_listing_http_error_on_page_two_keeps_page_one():
    pages = [
        [_paging_event(30 + k) for k in range(15)],
        [_paging_event(k) for k in range(15)],
    ]
    cands = await _paged_candidates(_paging_routes(pages, fail_on=2))
    assert len(cands) == 15
    assert all(int(c["url"].split("/event/")[1].split("/")[0]) >= 30 for c in cands)


async def test_portal_listing_http_error_on_page_one_still_raises():
    routes = _paging_routes([[_paging_event(1)]], fail_on=1)
    with mock_session(routes):
        with pytest.raises(Exception) as exc_info:
            await CivicClerkAssetFinder().resolve(
                "https://pagedca.portal.civicclerk.com/"
            )
    assert not isinstance(exc_info.value, CalendarPageError)


async def test_resolve_does_not_pass_a_bare_youtube_channel_url_as_video():
    # WO-350 (2026-09-13): South Kingstown town RI's event 2286 had a bare
    # `youtube.com/channel/...` link in externalVideoUrl. A YouTube host
    # with no video id is a lead, not this meeting's video.
    url = "https://southkingstownri.portal.civicclerk.com/event/2286/media"
    event_json = (
        '{"id": 2286, "eventName": "Town Council Meeting", '
        '"eventDate": "2026-09-08T23:00:00Z", '
        '"eventLocation": {"city": "Wakefield", "state": "Rhode Island", '
        '"zipCode": "02879"}}'
    )
    channel = "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"
    media_json = json.dumps(
        {"id": 2286, "externalVideoUrl": channel, "eventBookmarks": []}
    )
    routes = {
        "https://southkingstownri.api.civicclerk.com/v1/Events/2286": FakeResponse(
            status=200, text=event_json
        ),
        "https://southkingstownri.api.civicclerk.com/v1/EventsMedia/2286": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.video_url is None
    assert result.video_format is None
    assert any(channel in w for w in result.video_warnings)


@pytest.mark.parametrize(
    "join_url",
    [
        # Real shapes: Bemidji MN event 1314, Jo Daviess County IL event 2478.
        "https://bemidji.my.webex.com/bemidji.my/j.php?MTID=m0123456789abcdef",
        "https://us06web.zoom.us/j/81234567890?pwd=abc",
        "https://brooklinema.zoomgov.com/j/1601234567",
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc/0",
        "https://meet.google.com/abc-defg-hij",
    ],
)
async def test_resolve_does_not_pass_a_live_meeting_join_link_as_video(join_url):
    url = "https://jodaviesscountyil.portal.civicclerk.com/event/2478/media"
    event_json = (
        '{"id": 2478, "eventName": "County Board Meeting", '
        '"eventDate": "2026-09-08T23:00:00Z", '
        '"eventLocation": {"city": "Galena", "state": "Illinois", '
        '"zipCode": "61036"}}'
    )
    media_json = json.dumps(
        {"id": 2478, "externalVideoUrl": join_url, "eventBookmarks": []}
    )
    routes = {
        "https://jodaviesscountyil.api.civicclerk.com/v1/Events/2478": FakeResponse(
            status=200, text=event_json
        ),
        "https://jodaviesscountyil.api.civicclerk.com/v1/EventsMedia/2478": FakeResponse(
            status=200, text=media_json
        ),
    }

    with mock_session(routes):
        result = await CivicClerkAssetFinder().resolve(url)

    assert result.video_url is None
    assert any("join page" in w for w in result.video_warnings)


def test_zoom_recording_share_link_is_not_a_join_link():
    from app.platforms.civicclerk import _is_live_meeting_join_link

    assert not _is_live_meeting_join_link(
        "https://brooklinema.zoomgov.com/rec/share/abcDEF123"
    )
    assert not _is_live_meeting_join_link("https://zoom.us/")

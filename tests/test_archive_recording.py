"""POST /admin/archive-recording (WO-2079): one found recording, for
rtr-upcoming. Synthetic: the resolve and the Archive are stand-ins, and no
test opens a site. What is checked is which answer each kind of video gets,
and that YouTube and Vimeo are never asked."""

import asyncio

import pytest
from fastapi.testclient import TestClient

import app.main
from app import archive_client, recording_ingest
from app.platforms import youtube_channel
from app.platforms.external_video import (
    external_video_requests_off,
    no_external_video_requests,
)
from app.platforms.models import ResolvedMeeting, TranscriptSegment
from app.platforms.vimeo import VimeoAssetFinder
from app.platforms.youtube import YouTubeAssetFinder

client = TestClient(app.main.app)
AUTH = {"Authorization": "Bearer test-admin-token"}
PAGE = "https://dublinca.new.swagit.com/videos/401121"
GOV = "us:place:0620018"
VIDEO_ID = "P3nCGzT2gKU"


@pytest.fixture()
def archive(monkeypatch):
    """Records what would be ingested. `answer` can be replaced."""

    class Fake:
        calls = []
        answer = (200, {"slug": "dublin-x", "url": "/m/dublin-x", "created": True})

    fake = Fake()
    fake.calls = []

    async def ingest(payload, normalized):
        fake.calls.append((payload, normalized))
        return fake.answer

    monkeypatch.setattr(archive_client, "ingest", ingest)
    return fake


def _resolves_to(monkeypatch, result=None, error=None):
    class Finder:
        async def resolve(self, url):
            assert external_video_requests_off()
            if error:
                raise error
            return result

    monkeypatch.setattr(recording_ingest, "get_finder", lambda platform: Finder())


def _meeting(**kw):
    return ResolvedMeeting(platform="swagit", source_url=PAGE, **kw)


def _run(url=PAGE, **kw):
    return asyncio.run(recording_ingest.archive_recording(url, GOV, **kw))


def test_needs_the_admin_token():
    body = {"url": PAGE, "gov_id": GOV}
    assert client.post("/admin/archive-recording", json=body).status_code == 404


def test_the_route_checks_its_input(monkeypatch, archive):
    for bad in (
        {"url": PAGE},
        {"url": PAGE, "gov_id": ""},
        {"url": PAGE, "gov_id": GOV, "date": "Sep 15"},
    ):
        r = client.post("/admin/archive-recording", json=bad, headers=AUTH)
        assert r.status_code == 422
    r = client.post(
        "/admin/archive-recording",
        json={"url": "http://127.0.0.1/x", "gov_id": GOV},
        headers=AUTH,
    )
    assert r.status_code == 400
    assert archive.calls == []


def test_a_video_with_no_captions_is_archived_as_tier_3(monkeypatch, archive):
    _resolves_to(monkeypatch, _meeting(video_url="https://x.test/a.mp4"))
    got = _run(title="City Council", date="2026-09-15")
    assert got == {
        "status": "archived",
        "tier": 3,
        "url": "/m/dublin-x",
        "slug": "dublin-x",
        "created": True,
    }
    payload, _ = archive.calls[0]
    assert (payload["gov_id"], payload["title"], payload["date"]) == (
        GOV,
        "City Council",
        "2026-09-15",
    )


def test_captions_make_it_tier_1(monkeypatch, archive):
    seg = TranscriptSegment(start=0, end=1, text="Good evening")
    _resolves_to(
        monkeypatch, _meeting(video_url="https://x.test/a.mp4", segments=[seg])
    )
    assert _run()["tier"] == 1


def test_a_page_whose_video_is_on_youtube_gives_a_link(monkeypatch, archive):
    _resolves_to(
        monkeypatch,
        _meeting(
            video_url=f"https://www.youtube.com/embed/{VIDEO_ID}",
            video_format="youtube",
        ),
    )
    assert _run() == {
        "status": "link",
        "tier": 2,
        "url": f"https://www.youtube.com/watch?v={VIDEO_ID}",
        "slug": None,
    }
    assert archive.calls == []


def test_a_direct_vimeo_address_is_not_opened(monkeypatch, archive):
    _resolves_to(monkeypatch, error=AssertionError("opened"))
    assert _run("https://vimeo.com/1223368476")["url"] == (
        "https://vimeo.com/1223368476"
    )


def test_no_video_and_a_failed_read_are_both_try_again(monkeypatch, archive):
    _resolves_to(monkeypatch, _meeting(video_warnings=["Not posted yet"]))
    assert _run() == {"status": "no_video", "detail": "Not posted yet"}
    _resolves_to(monkeypatch, error=ValueError("403"))
    assert _run()["status"] == "no_video"
    assert archive.calls == []


def test_the_archives_refusal_is_not_a_find(monkeypatch, archive):
    _resolves_to(monkeypatch, _meeting(video_url="https://x.test/a.mp4"))
    archive.answer = (409, {"detail": "gov_id mismatch with the existing page"})
    assert _run()["status"] == "refused"
    archive.answer = (None, {})
    assert _run()["status"] == "failed"


def test_the_switch_stops_every_youtube_and_vimeo_request(monkeypatch):
    def asked(*a, **kw):
        raise AssertionError("asked")

    monkeypatch.setattr(YouTubeAssetFinder, "_extract_info", staticmethod(asked))
    monkeypatch.setattr(VimeoAssetFinder, "_fetch_oembed", asked)
    monkeypatch.setattr(VimeoAssetFinder, "_fetch_captions", asked)
    monkeypatch.setattr(VimeoAssetFinder, "_listing_candidates", asked)
    monkeypatch.setattr(youtube_channel, "_list_channel", asked)
    known = next(iter(youtube_channel._CHANNEL_FALLBACKS))

    async def go():
        with no_external_video_requests():
            yt = await YouTubeAssetFinder().resolve(f"https://youtu.be/{VIDEO_ID}")
            vm = await VimeoAssetFinder().resolve("https://vimeo.com/1223368476")
            await VimeoAssetFinder().resolve("https://vimeo.com/channels/staffpicks")
            assert (
                await youtube_channel.find_channel_match(
                    known, "City Council", "2026-09-15"
                )
                is None
            )
        assert not external_video_requests_off()
        return yt, vm

    yt, vm = asyncio.run(go())
    assert yt.video_url == f"https://www.youtube.com/embed/{VIDEO_ID}"
    assert vm.video_format == "vimeo"


def test_the_switch_does_not_reach_another_request():
    async def go():
        started, done = asyncio.Event(), asyncio.Event()

        async def ours():
            with no_external_video_requests():
                started.set()
                await done.wait()

        async def a_reader():
            await started.wait()
            seen = external_video_requests_off()
            done.set()
            return seen

        return (await asyncio.gather(ours(), a_reader()))[1]

    assert asyncio.run(go()) is False

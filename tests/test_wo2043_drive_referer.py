"""WO-2043: Google Drive requests send Drive's own Referer, a Drive 404 is
dead, and the Drive probe's messages say what really happened.

Real facts behind these tests:

- WO-2033 (2026-12-17) measured that Drive serves a file over 100 MiB to a
  request with no Referer or `Referer: https://drive.google.com/`, and its
  "Virus scan warning" page when the Referer is the government's page.
- On 2026-12-18 a HEAD on the download link of queued file `1rcQtDdm...`
  (Camden County school board's page `camcosd.org/332010_2`) answered
  404 `text/html; charset=utf-8`.
- The Drive file ids and source pages below are real lines from the drip's
  tier-3 queue.

The response objects are hand-built in the shape the existing WO-1993
fixtures use (`tests/test_queue_probe.py`); where a body was never
captured the test says it is synthetic.
"""

import pytest

from app.platforms import direct_file, media_probe, queue_probe
from app.platforms.direct_file import DRIVE_NOT_FOUND_WARNING, DirectFileAssetFinder
from app.platforms.queue_probe import probe_queue_entry
from conftest import load_fixture

from aiohttp_mock import FakeResponse, mock_session

_SMASD_PAGE = (
    "https://www.smasd.org/apps/pages/index.jsp?uREC_ID=450807&type=d&pREC_ID=972159"
)
_SMASD_SHARE = (
    "https://drive.google.com/file/d/1gRPMRPTtWYtwI--i6AEjqtIqWiLsv1JH/view?usp=sharing"
)
_SMASD_DOWNLOAD = (
    "https://drive.usercontent.google.com/download"
    "?id=1gRPMRPTtWYtwI--i6AEjqtIqWiLsv1JH&export=download&confirm=t"
)
_GONE_ID = "1rcQtDdmm7h_by0Ibv4ElXLU5dOqqQBV9"
_GONE_SHARE = f"https://drive.google.com/file/d/{_GONE_ID}/view?usp=drive_link"
_GONE_DOWNLOAD = (
    f"https://drive.usercontent.google.com/download?id={_GONE_ID}"
    "&export=download&confirm=t"
)
_CAMCOSD_PAGE = "https://camcosd.org/332010_2"
# The real WO-1993 file and its real warning-page fixture.
_WARN_ID = "11gKrj_CzLgdpM44QhyxYkGSjxxCqrNPQ"
_WARN_URL = (
    f"https://drive.usercontent.google.com/download?id={_WARN_ID}"
    "&export=download&confirm=t"
)
_WARN_FORM_URL = _WARN_URL + "&uuid=65375383-8f1d-44f3-af55-139b56b3fcbe"
_HEAD_OK = FakeResponse(
    status=200, headers={"Content-Type": "video/mp4", "Content-Length": "9"}
)


def _warning_page():
    return FakeResponse(
        status=200,
        headers={"Content-Type": "text/html; charset=utf-8"},
        text=load_fixture("direct_file", "drive_virus_scan_warning.html"),
    )


# --- Referer --------------------------------------------------------------


@pytest.mark.parametrize("media_url", [_SMASD_SHARE, _SMASD_DOWNLOAD, _WARN_FORM_URL])
def test_drive_media_gets_drives_own_referer(media_url):
    assert media_probe.referer_for(_SMASD_PAGE, media_url) == (
        "https://drive.google.com/"
    )
    headers = queue_probe._aiohttp_headers(_SMASD_PAGE, media_url)
    assert headers["Referer"] == "https://drive.google.com/"
    ffmpeg = media_probe._ffmpeg_input_header_args(_SMASD_PAGE, media_url)
    assert ffmpeg[0] == "-headers"
    assert "Referer: https://drive.google.com/\r\n" in ffmpeg[1]
    assert "smasd.org" not in ffmpeg[1]


def test_other_hosts_keep_the_source_pages_referer():
    mp4 = "https://example.gov/media/meeting.mp4"
    assert queue_probe._aiohttp_headers(_SMASD_PAGE, mp4)["Referer"] == (
        "https://www.smasd.org/"
    )
    assert queue_probe._aiohttp_headers(_SMASD_PAGE)["Referer"] == (
        "https://www.smasd.org/"
    )
    assert "Referer" not in queue_probe._aiohttp_headers(None, mp4)
    assert media_probe.realistic_headers(_SMASD_PAGE, mp4) == (
        media_probe.realistic_headers(_SMASD_PAGE)
    )
    assert (
        "Referer: https://www.smasd.org/\r\n"
        in (media_probe._ffmpeg_input_header_args(_SMASD_PAGE, mp4)[1])
    )


async def test_direct_file_session_sends_drives_referer_only_to_drive():
    drive = direct_file._session_for(_SMASD_DOWNLOAD)
    other = direct_file._session_for("https://example.org/a.mp4")
    try:
        assert drive.headers.get("Referer") == "https://drive.google.com/"
        assert "Referer" not in other.headers
    finally:
        await drive.close()
        await other.close()


async def test_drive_probe_session_and_form_follow_up_use_drives_referer(
    monkeypatch,
):
    seen_referers = []
    real_init = queue_probe.aiohttp.ClientSession.__init__

    def recording_init(self, *args, **kwargs):
        seen_referers.append((kwargs.get("headers") or {}).get("Referer"))
        real_init(self, *args, **kwargs)

    async def fake_probe_duration(url, *, source_page_url):
        assert "Referer: https://drive.google.com/" in (
            media_probe.realistic_headers(source_page_url, url)
        )
        return 3024.736

    monkeypatch.setattr(queue_probe.aiohttp.ClientSession, "__init__", recording_init)
    monkeypatch.setattr(media_probe, "probe_duration", fake_probe_duration)
    with mock_session(
        {
            _WARN_URL: _warning_page(),
            _WARN_FORM_URL: FakeResponse(
                status=206,
                headers={"Content-Type": "video/mp4"},
                raw=bytes.fromhex("000000206674797069736f6d"),
            ),
        },
        head_routes={_WARN_URL: _HEAD_OK},
    ):
        result = await probe_queue_entry(
            _WARN_URL,
            video_url=_WARN_URL,
            source_page_url=_SMASD_PAGE,
            platform="direct_file",
            video_format="mp4",
        )
    assert result.verdict == "accept"
    assert seen_referers and set(seen_referers) == {"https://drive.google.com/"}


# --- A Drive 404 is dead --------------------------------------------------


async def test_resolve_of_a_deleted_drive_file_says_404():
    gone = FakeResponse(
        status=404, headers={"Content-Type": "text/html; charset=utf-8"}
    )
    with mock_session({}, head_routes={_GONE_DOWNLOAD: gone}):
        result = await DirectFileAssetFinder().resolve(_GONE_SHARE)
    assert result.video_url is None
    assert result.video_warnings == [f"direct_file: {DRIVE_NOT_FOUND_WARNING}"]


async def test_feed_skips_a_deleted_drive_file_instead_of_retrying(monkeypatch):
    import scripts.feed_tier3_auto_transcription as mod
    from app.platforms.base import ResolvedMeeting

    class _Finder:
        async def resolve(self, url):
            return ResolvedMeeting(
                platform="direct_file",
                source_url=url,
                video_warnings=[f"direct_file: {DRIVE_NOT_FOUND_WARNING}"],
            )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "direct_file")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _Finder())
    outcome = await mod._push_if_has_video(session=None, url=_GONE_SHARE)
    assert outcome.startswith("[SKIP] no video found on re-resolve:"), outcome
    assert DRIVE_NOT_FOUND_WARNING in outcome
    assert mod.route_kept_line(outcome) is None


async def test_drive_404_on_the_first_bytes_is_dead_not_retry_later(monkeypatch):
    # Synthetic order of events: the HEAD answered (as it would for a file
    # deleted a moment later), then the first-bytes GET got 404.
    async def fail_if_called(url, *, source_page_url):
        raise AssertionError("ffprobe must not run on a deleted file")

    monkeypatch.setattr(media_probe, "probe_duration", fail_if_called)
    gone = FakeResponse(
        status=404, headers={"Content-Type": "text/html; charset=utf-8"}
    )
    with mock_session({_GONE_DOWNLOAD: gone}, head_routes={_GONE_DOWNLOAD: _HEAD_OK}):
        result = await probe_queue_entry(
            _GONE_DOWNLOAD,
            video_url=_GONE_DOWNLOAD,
            source_page_url=_CAMCOSD_PAGE,
            platform="direct_file",
            video_format="mp4",
        )
    assert result.verdict == "reject-dead"
    assert result.reason == DRIVE_NOT_FOUND_WARNING
    assert not result.reason.startswith(queue_probe.DRIVE_RETRY_MARKER)


# --- Messages that say what happened --------------------------------------


async def test_form_link_http_error_is_not_called_a_page(monkeypatch):
    # Synthetic status: a 429 on the "Download anyway" link was not
    # captured live; the warning page itself is the real fixture.
    async def fail_if_called(url, *, source_page_url):
        raise AssertionError("ffprobe must not run")

    monkeypatch.setattr(media_probe, "probe_duration", fail_if_called)
    with mock_session(
        {
            _WARN_URL: _warning_page(),
            _WARN_FORM_URL: FakeResponse(
                status=429, headers={"Content-Type": "text/html"}, text="x"
            ),
        },
        head_routes={_WARN_URL: _HEAD_OK},
    ):
        result = await probe_queue_entry(
            _WARN_URL, video_url=_WARN_URL, platform="direct_file", video_format="mp4"
        )
    assert result.verdict == "reject-dead"
    assert result.reason == (
        f"{queue_probe.DRIVE_RETRY_MARKER}: the 'Download anyway' link on its "
        "virus-scan page returned HTTP 429"
    )
    assert "served a page" not in result.reason


async def test_first_request_error_is_not_called_the_files_first_bytes(monkeypatch):
    # Synthetic status: a 503 on the first-bytes GET.
    async def no_duration(url, *, source_page_url):
        return None

    monkeypatch.setattr(media_probe, "probe_duration", no_duration)
    with mock_session(
        {_WARN_URL: FakeResponse(status=503, headers={"Content-Type": "text/html"})},
        head_routes={_WARN_URL: _HEAD_OK},
    ):
        result = await probe_queue_entry(
            _WARN_URL, video_url=_WARN_URL, platform="direct_file", video_format="mp4"
        )
    assert result.verdict == "reject-dead"
    assert result.reason == (
        f"{queue_probe.DRIVE_RETRY_MARKER}: its request for the file's first "
        "bytes returned HTTP 503 but ffprobe could not read a duration"
    )

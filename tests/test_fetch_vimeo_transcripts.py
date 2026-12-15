"""Tests for scripts/fetch_vimeo_transcripts.py (WO-1147, 2026-09-27) --
the Vimeo sibling of scripts/fetch_youtube_transcripts.py, built for the
same reason (this service's own Render IP can't fetch captions itself;
see BACKLOG.md's "Vimeo blocks Render" entry). Follows the exact mocking
idioms tests/test_fetch_youtube_transcripts.py already established
(monkeypatched aiohttp.ClientSession.post, AsyncMock-free contextmanager
fakes) rather than inventing a new style.
"""

import sys
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from fetch_vimeo_transcripts import (  # noqa: E402
    challenge_kinds,
    classify_vimeo_block,
    confirmed_no_captions,
    process_one,
)

from app.platforms.models import ResolvedMeeting, TranscriptSegment  # noqa: E402
from app.platforms.vimeo import (  # noqa: E402
    VIMEO_NO_CAPTIONS_CONFIRMED_MARKER,
    _NO_CAPTIONS_WARNING,
)

# Real log-message strings copied verbatim from app/platforms/vimeo.py's
# own _log_caption_fallback() call sites (per CLAUDE.md's synthetic-test
# convention: reuse a confirmed-real shape, don't invent a plausible one).
_REAL_CHALLENGE_MESSAGE = (
    "vimeo captions fallback: plain-fetch route: player page returned a "
    "challenge (HTTP 401) (video 1226646429)"
)


def _log_both_routes_found_nothing():
    import logging

    log = logging.getLogger("rtr_deeplink.vimeo")
    log.warning(
        "vimeo captions fallback: plain-fetch route: no window.playerConfig "
        "text_tracks found (video 1212025580)"
    )
    log.warning(
        "vimeo captions fallback: no <track> element found on player page "
        "(video 1212025580)"
    )


_REAL_NON_CHALLENGE_MESSAGES = [
    "vimeo captions fallback: no <track> element found on player page (video 1212025580)",
    "vimeo captions fallback: caption file parsed to zero cues (video 1212025580)",
    "vimeo captions fallback: no headless browser available (video 1212025580)",
    "vimeo captions fallback: plain-fetch route: no window.playerConfig text_tracks found (video 1212025580)",
]


def test_classify_vimeo_block_true_for_a_real_challenge_message():
    assert classify_vimeo_block([_REAL_CHALLENGE_MESSAGE])
    assert classify_vimeo_block(["unrelated", _REAL_CHALLENGE_MESSAGE])


def test_classify_vimeo_block_false_for_real_non_challenge_messages():
    for msg in _REAL_NON_CHALLENGE_MESSAGES:
        assert not classify_vimeo_block([msg])
    assert not classify_vimeo_block(_REAL_NON_CHALLENGE_MESSAGES)
    assert not classify_vimeo_block([])


@pytest.fixture(autouse=True)
def _robots_allow(monkeypatch):
    """WO-1997: process_one() reads robots.txt first. Allowed by default so
    no test reaches the network; the robots tests below override it."""

    async def allowed(url):
        return True

    monkeypatch.setattr("fetch_vimeo_transcripts._robots_allowed", allowed)


class _FakePostResponse:
    def __init__(self, json_body):
        self._json_body = json_body
        self.status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return str(self._json_body)

    async def json(self):
        return self._json_body


@contextmanager
def _mock_post(routes: dict):
    """Same convention as tests/test_fetch_youtube_transcripts.py's own
    _mock_post: routes maps exact URL -> response dict, calls are recorded
    as (url, json_body) tuples."""
    calls = []

    def fake_post(self, url, json=None, **kwargs):
        calls.append((str(url), json))
        key = str(url)
        if key not in routes:
            raise AssertionError(f"Unmocked POST in test: {key}")
        return _FakePostResponse(routes[key])

    with mock.patch.object(aiohttp.ClientSession, "post", fake_post):
        yield calls


def _page(**overrides) -> dict:
    page = {
        "slug": "vimeo-test-meeting",
        "title": "Vimeo Test Meeting",
        "platform": "vimeo",
        "external_id": "vimeo:1212025580",
        "source_url_normalized": "https://vimeo.com/1212025580",
        "video_url": "https://player.vimeo.com/video/1212025580",
    }
    page.update(overrides)
    return page


async def test_process_one_no_video_id_fails():
    async with aiohttp.ClientSession() as session:
        result = await process_one(
            session, _page(video_url="https://example.com/not-vimeo"), dry_run=False
        )
    assert result["status"] == "failed"
    assert "no Vimeo video id" in result["detail"]


async def test_process_one_ingests_and_promotes_real_segments(monkeypatch):
    base = "https://archive.example.com"
    monkeypatch.setattr("scripts.fetch_youtube_transcripts._base_url", lambda: base)

    resolved = ResolvedMeeting(
        platform="vimeo",
        source_url="https://vimeo.com/1212025580",
        external_id="vimeo:1212025580",
        video_url="https://player.vimeo.com/video/1212025580",
        video_format="vimeo",
        segments=[TranscriptSegment(start=0.0, end=1.0, text="hello")],
        transcript_language="en",
        transcript_warnings=[],
    )

    async def fake_resolve_video_id(video_id, *, privacy_hash=None, source_url=None):
        _log_both_routes_found_nothing()
        return resolved

    monkeypatch.setattr(
        "fetch_vimeo_transcripts.VimeoAssetFinder.resolve_video_id",
        fake_resolve_video_id,
    )
    routes = {
        f"{base}/internal/ingest": {
            "slug": "vimeo-test-meeting",
            "url": "/m/vimeo-test-meeting",
            "version_id": 42,
        },
        f"{base}/internal/transcript-version/promote": {
            "slug": "vimeo-test-meeting",
            "promoted_version_id": 42,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, _page(), dry_run=False)

    assert result["status"] == "ingested"
    assert "(promoted to default)" in result["detail"]
    urls_called = [url for url, _body in calls]
    assert urls_called == [
        f"{base}/internal/ingest",
        f"{base}/internal/transcript-version/promote",
    ]
    ingest_body = calls[0][1]
    assert ingest_body["video_format"] == "vimeo"
    assert ingest_body["segments"] == [
        {"start": 0.0, "end": 1.0, "text": "hello", "speaker": None}
    ]
    assert ingest_body["transcript_language"] == "en"
    promote_body = calls[1][1]
    assert promote_body == {
        "slug": "vimeo-test-meeting",
        "version_id": 42,
        "clear_warnings": True,
    }


async def test_process_one_records_permanent_marker_when_no_captions_confirmed(
    monkeypatch,
):
    base = "https://archive.example.com"
    monkeypatch.setattr("scripts.fetch_youtube_transcripts._base_url", lambda: base)

    resolved = ResolvedMeeting(
        platform="vimeo",
        source_url="https://vimeo.com/1212025580",
        external_id="vimeo:1212025580",
        video_url="https://player.vimeo.com/video/1212025580",
        video_format="vimeo",
        segments=[],
        transcript_warnings=[_NO_CAPTIONS_WARNING],
    )

    async def fake_resolve_video_id(video_id, *, privacy_hash=None, source_url=None):
        _log_both_routes_found_nothing()
        return resolved

    monkeypatch.setattr(
        "fetch_vimeo_transcripts.VimeoAssetFinder.resolve_video_id",
        fake_resolve_video_id,
    )
    routes = {
        f"{base}/internal/pages/vimeo-test-meeting/video-status": {
            "slug": "vimeo-test-meeting",
            "page_id": 1,
            "version_id": None,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, _page(), dry_run=False)

    assert result["status"] == "skipped"
    assert "recorded permanent no-captions marker" in result["detail"]
    assert calls == [
        (
            f"{base}/internal/pages/vimeo-test-meeting/video-status",
            {"transcript_marker": VIMEO_NO_CAPTIONS_CONFIRMED_MARKER},
        )
    ]


# --- WO-1997: the human check is per item; only a 429 pauses the lane ----
#
# Synthetic resolves (CLAUDE.md's synthetic-test rule): the log strings are
# the real `_log_caption_fallback()` reasons in app/platforms/vimeo.py, and
# the 401-then-headless-captions shape is what Salisbury NC 1219600094 and
# Covington 1216910052 really did on 2026-12-14 (plain fetch 401; the
# headless render was served the ordinary player with a <track>). No real
# 429 from Vimeo has been captured yet; that case is synthetic.
_REAL_RATE_LIMIT_MESSAGE = (
    "vimeo captions fallback: plain-fetch route: player page returned a "
    "challenge (HTTP 429) (video 1226646429)"
)
_HEADLESS_CHALLENGE_MESSAGE = (
    "vimeo captions fallback: headless route: player page returned a "
    "challenge (video 1219600094)"
)


def _fake_resolve(monkeypatch, resolved, *messages):
    async def fake_resolve_video_id(video_id, *, privacy_hash=None, source_url=None):
        import logging

        for msg in messages:
            logging.getLogger("rtr_deeplink.vimeo").warning(msg)
        return resolved

    monkeypatch.setattr(
        "fetch_vimeo_transcripts.VimeoAssetFinder.resolve_video_id",
        fake_resolve_video_id,
    )


def _resolved(segments=None):
    return ResolvedMeeting(
        platform="vimeo",
        source_url="https://vimeo.com/1219600094",
        external_id="vimeo:1219600094",
        video_url="https://player.vimeo.com/video/1219600094",
        video_format="vimeo",
        segments=segments or [],
        transcript_language="en" if segments else None,
        transcript_warnings=[] if segments else [_NO_CAPTIONS_WARNING],
    )


async def _unexpected_record(*args, **kwargs):
    raise AssertionError("_record_video_status must not be called on a challenge")


def test_challenge_kinds_tells_rate_limit_from_the_human_check():
    assert challenge_kinds([_REAL_RATE_LIMIT_MESSAGE]) == (True, False, False)
    assert challenge_kinds([_REAL_CHALLENGE_MESSAGE]) == (False, True, False)
    both = [_REAL_CHALLENGE_MESSAGE, _HEADLESS_CHALLENGE_MESSAGE]
    assert challenge_kinds(both) == (False, True, True)
    assert challenge_kinds(_REAL_NON_CHALLENGE_MESSAGES) == (False, False, False)


async def test_human_check_without_captions_is_handled_per_item(monkeypatch):
    """401 on the plain fetch, no captions: hand this one video to the
    Whisper path -- not "blocked", so the lane is not paused."""
    _fake_resolve(
        monkeypatch,
        _resolved(),
        _REAL_CHALLENGE_MESSAGE,
        "vimeo captions fallback: no <track> element found on player page "
        "(video 1219600094)",
    )
    monkeypatch.setattr(
        "fetch_vimeo_transcripts._record_video_status", _unexpected_record
    )
    async with aiohttp.ClientSession() as session:
        with _mock_post({}) as calls:
            result = await process_one(session, _page(slug="gated"), dry_run=False)
    assert result["status"] == "needs_audio"
    assert "human check" in result["detail"]
    assert calls == []


async def test_human_check_but_headless_captions_are_kept_and_ingested(monkeypatch):
    base = "https://archive.example.com"
    monkeypatch.setattr("scripts.fetch_youtube_transcripts._base_url", lambda: base)
    _fake_resolve(
        monkeypatch,
        _resolved([TranscriptSegment(start=0.0, end=1.0, text="Any opposed?")]),
        _REAL_CHALLENGE_MESSAGE,
    )
    routes = {
        f"{base}/internal/ingest": {
            "slug": "gated",
            "url": "/m/gated",
            "version_id": 7,
        },
        f"{base}/internal/transcript-version/promote": {
            "slug": "gated",
            "promoted_version_id": 7,
        },
    }
    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, _page(slug="gated"), dry_run=False)
    assert result["status"] == "ingested"
    assert "headless browser read them" in result["detail"]
    assert calls[0][0] == f"{base}/internal/ingest"
    assert calls[0][1]["segments"][0]["text"] == "Any opposed?"


async def test_rate_limit_429_still_blocks_the_lane(monkeypatch):
    _fake_resolve(monkeypatch, _resolved(), _REAL_RATE_LIMIT_MESSAGE)
    monkeypatch.setattr(
        "fetch_vimeo_transcripts._record_video_status", _unexpected_record
    )
    async with aiohttp.ClientSession() as session:
        with _mock_post({}):
            result = await process_one(session, _page(), dry_run=False)
    assert result["status"] == "blocked"
    assert "429" in result["detail"]


async def test_human_check_on_both_routes_goes_to_whisper_once(monkeypatch):
    # WO-2021: was "retry_later" (59 FAILED turns on 2026-12-14/15, each
    # one the same challenge again); now the Vimeo Whisper path, once.
    _fake_resolve(
        monkeypatch, _resolved(), _REAL_CHALLENGE_MESSAGE, _HEADLESS_CHALLENGE_MESSAGE
    )
    monkeypatch.setattr(
        "fetch_vimeo_transcripts._record_video_status", _unexpected_record
    )
    async with aiohttp.ClientSession() as session:
        with _mock_post({}):
            result = await process_one(session, _page(), dry_run=False)
    assert result["status"] == "needs_audio"
    assert result["gated_routes"] == "both"
    assert "human check on both" in result["detail"]
    assert "retried later" not in result["detail"]


async def test_robots_disallowed_fetches_nothing(monkeypatch):
    checked = []

    async def disallow_all(url):
        checked.append(url)
        return False

    async def must_not_resolve(*args, **kwargs):
        raise AssertionError("a disallowed video must not be fetched")

    monkeypatch.setattr("fetch_vimeo_transcripts._robots_allowed", disallow_all)
    monkeypatch.setattr(
        "fetch_vimeo_transcripts.VimeoAssetFinder.resolve_video_id", must_not_resolve
    )
    async with aiohttp.ClientSession() as session:
        result = await process_one(session, _page(), dry_run=False)
    assert result["status"] == "robots_disallowed"
    assert checked == [
        "https://player.vimeo.com/video/1212025580",
        "https://vimeo.com/1212025580",
    ]


async def test_real_2026_12_14_robots_rules_allow_both_paths(monkeypatch):
    """vimeo.com's and player.vimeo.com's real robots.txt as read 2026-12-14
    (the lines that matter, copied verbatim): both standard paths to a video
    are allowed for our user agent; a `?h=` query on vimeo.com is not."""
    from app.utils import robots_check
    from app.utils.robots_rules import parse_rules

    robots_check.clear_cache()
    monkeypatch.setitem(
        robots_check._RULES,
        "https://vimeo.com",
        parse_rules(
            "User-agent: *\nDisallow: /download/\nDisallow: /*/videos/\n"
            "Disallow: /*?h=\n\nUser-agent: Claudebot\nDisallow: /\n"
        ),
    )
    monkeypatch.setitem(
        robots_check._RULES,
        "https://player.vimeo.com",
        parse_rules(
            "User-agent: Bytespider\nDisallow: /\n\nUser-agent: *\n"
            "Crawl-delay: 0\nDisallow: /external\nAllow: /\n"
        ),
    )
    try:
        player = await robots_check.check_url(
            "https://player.vimeo.com/video/1219600094"
        )
        plain = await robots_check.check_url("https://vimeo.com/1219600094")
        hashed = await robots_check.check_url("https://vimeo.com/1219600094?h=abc")
    finally:
        robots_check.clear_cache()
    assert player[0] and plain[0]
    assert not hashed[0]


async def test_process_one_dry_run_ingest_case_makes_no_network_call(monkeypatch):
    base = "https://archive.example.com"
    monkeypatch.setattr("scripts.fetch_youtube_transcripts._base_url", lambda: base)

    resolved = ResolvedMeeting(
        platform="vimeo",
        source_url="https://vimeo.com/1212025580",
        external_id="vimeo:1212025580",
        video_url="https://player.vimeo.com/video/1212025580",
        video_format="vimeo",
        segments=[TranscriptSegment(start=0.0, end=1.0, text="hello")],
        transcript_language="en",
        transcript_warnings=[],
    )

    async def fake_resolve_video_id(video_id, *, privacy_hash=None, source_url=None):
        _log_both_routes_found_nothing()
        return resolved

    monkeypatch.setattr(
        "fetch_vimeo_transcripts.VimeoAssetFinder.resolve_video_id",
        fake_resolve_video_id,
    )

    async with aiohttp.ClientSession() as session:
        with _mock_post({}) as calls:
            result = await process_one(session, _page(), dry_run=True)

    assert result["status"] == "skipped"
    assert "[dry-run] would push" in result["detail"]
    assert calls == []


async def test_process_one_dry_run_no_captions_case_makes_no_network_call(monkeypatch):
    base = "https://archive.example.com"
    monkeypatch.setattr("scripts.fetch_youtube_transcripts._base_url", lambda: base)

    resolved = ResolvedMeeting(
        platform="vimeo",
        source_url="https://vimeo.com/1212025580",
        external_id="vimeo:1212025580",
        video_url="https://player.vimeo.com/video/1212025580",
        video_format="vimeo",
        segments=[],
        transcript_warnings=[_NO_CAPTIONS_WARNING],
    )

    async def fake_resolve_video_id(video_id, *, privacy_hash=None, source_url=None):
        _log_both_routes_found_nothing()
        return resolved

    monkeypatch.setattr(
        "fetch_vimeo_transcripts.VimeoAssetFinder.resolve_video_id",
        fake_resolve_video_id,
    )

    async with aiohttp.ClientSession() as session:
        with _mock_post({}) as calls:
            result = await process_one(session, _page(), dry_run=True)

    assert result["status"] == "skipped"
    assert "[dry-run] would record permanent no-captions marker" in result["detail"]
    assert calls == []


def test_confirmed_no_captions_needs_both_routes():
    plain = _REAL_NON_CHALLENGE_MESSAGES[3]
    headless = _REAL_NON_CHALLENGE_MESSAGES[0]
    assert confirmed_no_captions([plain, headless])
    assert not confirmed_no_captions([plain])
    assert not confirmed_no_captions([headless])
    assert not confirmed_no_captions([])


def test_confirmed_no_captions_false_when_a_route_could_not_look():
    plain = _REAL_NON_CHALLENGE_MESSAGES[3]
    headless = _REAL_NON_CHALLENGE_MESSAGES[0]
    no_browser = _REAL_NON_CHALLENGE_MESSAGES[2]
    timed_out = "vimeo captions fallback: headless browser fetch timed out (video 1)"
    assert not confirmed_no_captions([plain, no_browser])
    assert not confirmed_no_captions([plain, timed_out])
    assert not confirmed_no_captions([_REAL_CHALLENGE_MESSAGE, headless])

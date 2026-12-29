"""Tests for scripts/fetch_youtube_transcripts.py's snippet-to-segment
conversion -- the pure part of the local fetcher (the YouTube fetch itself
is lazy-imported and only ever runs from a residential IP, see the
script's own docstring) -- and process_one()'s WO-15 (BACKLOG.md,
2026-08-16) auto-promote step.
"""

import re
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from fetch_youtube_transcripts import (  # noqa: E402
    _classify_transcript_api_failure,
    _is_rate_limit_signal,
    _restrict_to_slugs,
    process_one,
)
from fetch_youtube_transcripts import (  # noqa: E402
    page_gov_id as _real_page_gov_id,
    snippets_to_segments,
)


@pytest.fixture(autouse=True)
def _no_gov_id_lookup(monkeypatch):
    # WO-2029: process_one() reads the page's gov_id from the Archive's
    # transcription-backlog when the page row has none. These tests mock
    # only POSTs, so answer that read here.
    async def none(session, page):
        return page.get("gov_id")

    monkeypatch.setattr("fetch_youtube_transcripts.page_gov_id", none)


def _snippet(text, start, duration=2.0):
    return SimpleNamespace(text=text, start=start, duration=duration)


def test_converts_start_duration_to_start_end():
    segments = snippets_to_segments([_snippet("Hello there, everyone.", 10.0, 3.5)])
    assert segments == [{"start": 10.0, "end": 13.5, "text": "Hello there, everyone."}]


def test_drops_blank_padding_snippets():
    # Real CC1 tracks contain whitespace-only snippets as timing padding
    # (confirmed on a real Minneapolis video: the first snippet is ' ').
    segments = snippets_to_segments(
        [
            _snippet(" ", 17.9),
            _snippet("Real text here.", 18.1),
        ]
    )
    assert len(segments) == 1
    assert segments[0]["text"] == "Real text here."


def test_replaces_leading_speaker_marker_with_site_convention():
    # A real ">>" character here, unlike the literal "&gt;&gt;" entity
    # text normalize_speaker_change_marker() handles in raw VTT files.
    segments = snippets_to_segments(
        [_snippet(">> All right. It is 1:35 and we are ready to begin.", 18.1)]
    )
    assert segments[0]["text"].startswith("» All right.")


def test_mid_text_marker_left_alone():
    segments = snippets_to_segments([_snippet("He said >> pointing at the sign.", 5.0)])
    assert segments[0]["text"] == "He said >> pointing at the sign."


def test_all_caps_track_gets_deshouted():
    # Human-typed CC tracks are commonly ALL CAPS -- reuses the existing
    # normalize_shouting_caption() (needs a real sample of letters to
    # trigger, so give it enough text).
    segments = snippets_to_segments(
        [
            _snippet(
                ">> ALL RIGHT. IT IS ONE THIRTY FIVE AND WE ARE READY TO GET STARTED.",
                18.1,
            ),
            _snippet(
                "MADAM CLERK PLEASE CALL THE ROLL FOR ALL MEMBERS PRESENT TODAY.", 23.1
            ),
        ]
    )
    joined = " ".join(seg["text"] for seg in segments)
    assert joined != joined.upper()
    assert "» All right." in segments[0]["text"]


def test_normal_case_track_left_alone():
    segments = snippets_to_segments(
        [
            _snippet(
                "The meeting will now come to order, please stand for the pledge of allegiance.",
                0.0,
            ),
        ]
    )
    assert (
        segments[0]["text"]
        == "The meeting will now come to order, please stand for the pledge of allegiance."
    )


def test_pre_escaped_entity_in_snippet_gets_unescaped():
    # Real gap fixed 2026-08-12: this conversion bypasses parse_vtt()
    # entirely, so it never picked up unescape_caption_entities() when
    # that general double-escaping fix was added there.
    segments = snippets_to_segments([_snippet("Smith &amp; Jones, LLC", 0.0)])
    assert segments[0]["text"] == "Smith & Jones, LLC"


def test_is_rate_limit_signal_true_for_request_blocked_and_subclasses():
    # Synthetic stand-ins for youtube-transcript-api's real exception
    # classes (confirmed via this repo's installed copy,
    # youtube_transcript_api/_errors.py: RequestBlocked's docstring is
    # literally "YouTube is blocking requests from your IP", and IpBlocked
    # subclasses it) -- matched by class name in the MRO specifically so
    # this stays true without the library installed (see this module's own
    # lazy-import convention), not because the real shape is in doubt.
    class RequestBlocked(Exception):
        pass

    class IpBlocked(RequestBlocked):
        pass

    assert _is_rate_limit_signal(RequestBlocked("blocked"))
    assert _is_rate_limit_signal(IpBlocked("blocked"))


def test_is_rate_limit_signal_false_for_ordinary_per_video_failures():
    # These are expected, routine noise this queue surfaces regardless
    # (private video, disabled captions, video removed) -- must NOT trigger
    # backoff, or a normal run with a few of these would falsely back off.
    class TranscriptsDisabled(Exception):
        pass

    class VideoUnavailable(Exception):
        pass

    assert not _is_rate_limit_signal(TranscriptsDisabled("disabled"))
    assert not _is_rate_limit_signal(VideoUnavailable("gone"))
    assert not _is_rate_limit_signal(RuntimeError("ingest failed (500)"))


def test_classify_transcript_api_failure_maps_confirmed_permanent_exceptions():
    # WO-135, 2026-09-09: real, confirmed-live counts from this module's
    # own top docstring (8 TranscriptsDisabled / 4 VideoUnplayable / 3
    # VideoUnavailable in the first 15 real permanent failures). Synthetic
    # stand-in exception classes, same convention as
    # test_is_rate_limit_signal_true_for_request_blocked_and_subclasses
    # above -- matched by class name so this stays testable without
    # youtube-transcript-api installed.
    from app.platforms.youtube import (
        YOUTUBE_CAPTIONS_DISABLED_MARKER,
        YOUTUBE_VIDEO_UNAVAILABLE_MARKER,
    )

    class TranscriptsDisabled(Exception):
        pass

    class VideoUnavailable(Exception):
        pass

    class VideoUnplayable(Exception):
        def __init__(self, reason):
            self.reason = reason
            super().__init__(
                f"The video is unplayable for the following reason: {reason}"
            )

    assert (
        _classify_transcript_api_failure(TranscriptsDisabled("abc"))
        == YOUTUBE_CAPTIONS_DISABLED_MARKER
    )
    assert (
        _classify_transcript_api_failure(VideoUnavailable("abc"))
        == YOUTUBE_VIDEO_UNAVAILABLE_MARKER
    )
    assert (
        _classify_transcript_api_failure(
            VideoUnplayable("Sign in to confirm you are not a bot")
        )
        == YOUTUBE_VIDEO_UNAVAILABLE_MARKER
    )


def test_classify_transcript_api_failure_does_not_flag_scheduled_live_event():
    # Real, confirmed-live VideoUnplayable `reason` text (2026-09-09, see
    # this module's own top docstring) for a scheduled-but-not-yet-live
    # stream -- must NOT be treated as permanent (the same video resolves
    # fine once it starts).
    class VideoUnplayable(Exception):
        def __init__(self, reason):
            self.reason = reason
            super().__init__(
                f"The video is unplayable for the following reason: {reason}"
            )

    assert (
        _classify_transcript_api_failure(
            VideoUnplayable("This live event will begin in a few moments.")
        )
        is None
    )


def test_classify_transcript_api_failure_ignores_language_mismatch():
    # NoTranscriptFound means captions exist in some OTHER language --
    # a different, already-handled outcome, not a permanent failure.
    class NoTranscriptFound(Exception):
        pass

    assert _classify_transcript_api_failure(NoTranscriptFound("no en track")) is None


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
    """routes: {url: response_dict}. Records every call as (url, json_body)
    tuples on the returned list, mirroring aiohttp_mock.py's exact-URL-match
    convention but for POST (fetch_youtube_transcripts.py only ever POSTs,
    never GETs, to the Archive)."""
    calls = []

    def fake_post(self, url, json=None, **kwargs):
        calls.append((str(url), json))
        key = str(url)
        if key not in routes:
            raise AssertionError(f"Unmocked POST in test: {key}")
        return _FakePostResponse(routes[key])

    with mock.patch.object(aiohttp.ClientSession, "post", fake_post):
        yield calls


async def test_process_one_promotes_after_a_successful_push(monkeypatch):
    # WO-15 (BACKLOG.md, 2026-08-16): a page already in the transcript-
    # wanted queue because its existing default is garbled has segments+
    # language already, so archive/db/crud.py's _is_real_improvement()
    # won't auto-promote a fresh push on its own -- process_one() must
    # explicitly follow up with POST /internal/transcript-version/promote.
    base = "https://archive.example.com"
    monkeypatch.setattr("fetch_youtube_transcripts._base_url", lambda: base)
    # WO-135's precheck (a real yt-dlp metadata call) would otherwise run
    # for real against this test's fake video id -- stub it clean/healthy
    # so this test still isolates only the promote-after-push behavior it
    # was written for.
    monkeypatch.setattr(
        "fetch_youtube_transcripts.YouTubeAssetFinder.check_permanent_failure",
        lambda video_id: (None, None),
    )
    monkeypatch.setattr(
        "fetch_youtube_transcripts.fetch_transcript",
        lambda video_id, *_: ([{"start": 0.0, "end": 1.0, "text": "hello"}], "en"),
    )
    page = {
        "slug": "promote-test-meeting",
        "title": "Promote Test Meeting",
        "platform": "youtube",
        "external_id": "youtube:promote-test",
        "source_url_normalized": "https://www.youtube.com/watch?v=AAAAAAAAAAA",
        "video_url": "https://www.youtube.com/embed/AAAAAAAAAAA",
    }
    routes = {
        f"{base}/internal/ingest": {
            "slug": "promote-test-meeting",
            "url": "/m/promote-test-meeting",
            "version_id": 42,
        },
        f"{base}/internal/transcript-version/promote": {
            "slug": "promote-test-meeting",
            "promoted_version_id": 42,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, page, dry_run=False)

    assert result["status"] == "ingested"
    assert "(promoted to default)" in result["detail"]
    urls_called = [url for url, _body in calls]
    assert urls_called == [
        f"{base}/internal/ingest",
        f"{base}/internal/transcript-version/promote",
    ]
    promote_body = calls[1][1]
    assert promote_body == {
        "slug": "promote-test-meeting",
        "version_id": 42,
        # Real gap fixed 2026-08-20: dedup-by-content-hash in
        # ingest_resolution() can reuse an existing, already-garbled-flagged
        # version row on re-fetch, so this script always asks the promote
        # endpoint to also clear that stale warning -- see _promote()'s
        # docstring.
        "clear_warnings": True,
    }


async def test_process_one_skips_promote_when_ingest_had_no_segments(monkeypatch):
    # A push whose content exactly content-hash-duplicates an already
    # *non-default* version with no fresh segments created would come back
    # with version_id=None from ingest_resolution() in one real edge case
    # (see its own docstring) -- process_one() shouldn't call promote with
    # nothing to promote.
    base = "https://archive.example.com"
    monkeypatch.setattr("fetch_youtube_transcripts._base_url", lambda: base)
    monkeypatch.setattr(
        "fetch_youtube_transcripts.YouTubeAssetFinder.check_permanent_failure",
        lambda video_id: (None, None),
    )
    monkeypatch.setattr(
        "fetch_youtube_transcripts.fetch_transcript",
        lambda video_id, *_: ([{"start": 0.0, "end": 1.0, "text": "hello"}], "en"),
    )
    page = {
        "slug": "no-version-id-meeting",
        "platform": "youtube",
        "external_id": "youtube:no-version-id",
        "source_url_normalized": "https://www.youtube.com/watch?v=BBBBBBBBBBB",
        "video_url": "https://www.youtube.com/embed/BBBBBBBBBBB",
    }
    routes = {
        f"{base}/internal/ingest": {
            "slug": "no-version-id-meeting",
            "url": "/m/no-version-id-meeting",
            "version_id": None,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, page, dry_run=False)

    assert result["status"] == "ingested"
    assert "(promoted to default)" not in result["detail"]
    assert [url for url, _body in calls] == [f"{base}/internal/ingest"]


async def test_process_one_skips_via_precheck_without_calling_fetch_transcript(
    monkeypatch,
):
    # WO-135, 2026-09-09: the metadata-only precheck confirms a permanent
    # failure BEFORE any real (rate-limited) transcript request -- assert
    # fetch_transcript() is never even called, and the marker is recorded
    # via POST /internal/pages/{slug}/video-status rather than
    # /internal/ingest (see record_youtube_video_status()'s docstring for
    # why that route can't do this).
    from app.platforms.youtube import YOUTUBE_CAPTIONS_DISABLED_MARKER

    base = "https://archive.example.com"
    monkeypatch.setattr("fetch_youtube_transcripts._base_url", lambda: base)
    monkeypatch.setattr(
        "fetch_youtube_transcripts.YouTubeAssetFinder.check_permanent_failure",
        lambda video_id: (YOUTUBE_CAPTIONS_DISABLED_MARKER, None),
    )

    def _unexpected_fetch(video_id, *_):
        raise AssertionError(
            "fetch_transcript() must not be called after a precheck hit"
        )

    monkeypatch.setattr("fetch_youtube_transcripts.fetch_transcript", _unexpected_fetch)
    page = {
        "slug": "captions-disabled-meeting",
        "platform": "youtube",
        "external_id": "youtube:captions-disabled",
        "source_url_normalized": "https://www.youtube.com/watch?v=CCCCCCCCCCC",
        "video_url": "https://www.youtube.com/embed/CCCCCCCCCCC",
    }
    routes = {
        f"{base}/internal/pages/captions-disabled-meeting/video-status": {
            "slug": "captions-disabled-meeting",
            "page_id": 1,
            "version_id": 99,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, page, dry_run=False)

    assert result["status"] == "skipped"
    assert "will never be re-queued" in result["detail"]
    assert calls == [
        (
            f"{base}/internal/pages/captions-disabled-meeting/video-status",
            {"transcript_marker": YOUTUBE_CAPTIONS_DISABLED_MARKER},
        )
    ]


async def test_process_one_records_permanent_failure_from_real_fetch_exception(
    monkeypatch,
):
    # The precheck can come back clean while the real youtube-transcript-api
    # fetch still raises a confirmed-permanent exception (different
    # InnerTube recipe than yt-dlp's -- see this module's own top
    # docstring) -- that must ALSO be recorded and skipped, not just
    # reported as an ordinary "failed".
    from app.platforms.youtube import YOUTUBE_VIDEO_UNAVAILABLE_MARKER

    class VideoUnavailable(Exception):
        pass

    base = "https://archive.example.com"
    monkeypatch.setattr("fetch_youtube_transcripts._base_url", lambda: base)
    monkeypatch.setattr(
        "fetch_youtube_transcripts.YouTubeAssetFinder.check_permanent_failure",
        lambda video_id: (None, None),
    )

    def _raise(video_id, *_):
        raise VideoUnavailable("gone")

    monkeypatch.setattr("fetch_youtube_transcripts.fetch_transcript", _raise)
    page = {
        "slug": "video-gone-meeting",
        "platform": "youtube",
        "external_id": "youtube:video-gone",
        "source_url_normalized": "https://www.youtube.com/watch?v=DDDDDDDDDDD",
        "video_url": "https://www.youtube.com/embed/DDDDDDDDDDD",
    }
    routes = {
        f"{base}/internal/pages/video-gone-meeting/video-status": {
            "slug": "video-gone-meeting",
            "page_id": 2,
            "version_id": 100,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, page, dry_run=False)

    assert result["status"] == "skipped"
    assert "will never be re-queued" in result["detail"]
    assert calls == [
        (
            f"{base}/internal/pages/video-gone-meeting/video-status",
            {"transcript_marker": YOUTUBE_VIDEO_UNAVAILABLE_MARKER},
        )
    ]


async def test_process_one_records_embed_disabled_but_still_fetches_transcript(
    monkeypatch,
):
    # Real, confirmed-live case found probing all 96 real no-transcript
    # YouTube pages 2026-09-09 (video id 5IoXmnqr72Y): embedding disabled
    # and captions disabled are independent facts -- this real page has
    # real automatic_captions available despite playable_in_embed being
    # False. A video_marker-only precheck result must record that marker
    # for visibility but still proceed to the real transcript fetch below
    # -- unlike a transcript_marker hit, which skips the fetch entirely.
    from app.platforms.youtube import YOUTUBE_EMBED_DISABLED_MARKER

    base = "https://archive.example.com"
    monkeypatch.setattr("fetch_youtube_transcripts._base_url", lambda: base)
    monkeypatch.setattr(
        "fetch_youtube_transcripts.YouTubeAssetFinder.check_permanent_failure",
        lambda video_id: (None, YOUTUBE_EMBED_DISABLED_MARKER),
    )
    monkeypatch.setattr(
        "fetch_youtube_transcripts.fetch_transcript",
        lambda video_id, *_: ([{"start": 0.0, "end": 1.0, "text": "hello"}], "en"),
    )
    page = {
        "slug": "embed-disabled-meeting",
        "platform": "youtube",
        "external_id": "youtube:embed-disabled",
        "source_url_normalized": "https://www.youtube.com/watch?v=5IoXmnqr72Y",
        "video_url": "https://www.youtube.com/embed/5IoXmnqr72Y",
    }
    routes = {
        f"{base}/internal/pages/embed-disabled-meeting/video-status": {
            "slug": "embed-disabled-meeting",
            "page_id": 3,
            "version_id": None,
        },
        f"{base}/internal/ingest": {
            "slug": "embed-disabled-meeting",
            "url": "/m/embed-disabled-meeting",
            "version_id": 200,
        },
        f"{base}/internal/transcript-version/promote": {
            "slug": "embed-disabled-meeting",
            "promoted_version_id": 200,
        },
    }

    async with aiohttp.ClientSession() as session:
        with _mock_post(routes) as calls:
            result = await process_one(session, page, dry_run=False)

    assert result["status"] == "ingested"
    urls_called = [url for url, _body in calls]
    assert urls_called == [
        f"{base}/internal/pages/embed-disabled-meeting/video-status",
        f"{base}/internal/ingest",
        f"{base}/internal/transcript-version/promote",
    ]
    assert calls[0][1] == {"video_marker": YOUTUBE_EMBED_DISABLED_MARKER}


def test_restrict_to_slugs_no_file_returns_all_pages():
    pages = [{"slug": "a"}, {"slug": "b"}]
    assert _restrict_to_slugs(pages, None) is pages


def test_restrict_to_slugs_filters_to_requested_slugs(tmp_path, capsys):
    slugs_file = tmp_path / "slugs.txt"
    slugs_file.write_text("a\n# a comment\n\nc\n")
    pages = [{"slug": "a"}, {"slug": "b"}, {"slug": "d"}]

    kept = _restrict_to_slugs(pages, slugs_file)

    assert kept == [{"slug": "a"}]
    out = capsys.readouterr().out
    assert "2 slug(s) requested, 1 found" in out
    assert "not in transcript-wanted queue (1): c" in out


# WO-2005/WO-2029: pick_transcript() takes English first, else a language
# expected for the government, human-made before generated. Synthetic: CI does not install
# youtube-transcript-api (it is lazy-imported), so _FakeList copies the
# two behaviours pick_transcript() relies on from youtube_transcript_api
# 1.2.4's TranscriptList (_transcripts.py): find_transcript() checks
# manual then generated per language code and raises NoTranscriptFound,
# and iteration yields manual tracks before generated ones. The language
# mix is invented -- the drip log cuts NoTranscriptFound details before
# the library lists a video's languages.
class NoTranscriptFound(Exception):
    pass


class _FakeList:
    def __init__(self, manual=(), generated=()):
        def t(code, gen):
            return SimpleNamespace(language_code=code, is_generated=gen)

        self.manual = {c: t(c, False) for c in manual}
        self.generated = {c: t(c, True) for c in generated}

    def find_transcript(self, codes):
        for code in codes:
            for d in (self.manual, self.generated):
                if code in d:
                    return d[code]
        raise NoTranscriptFound(codes)

    def __iter__(self):
        return iter([*self.manual.values(), *self.generated.values()])


def _pick(manual=(), generated=(), gov_id=None):
    from fetch_youtube_transcripts import expected_caption_languages, pick_transcript

    chosen = pick_transcript(
        _FakeList(manual, generated), expected_caption_languages(gov_id)
    )
    return chosen.language_code, chosen.is_generated


MONTREAL = "ca:csd:2466023"  # real StatCan id (ca_csd.csv)


def test_pick_transcript_keeps_english_first():
    assert _pick(manual=["fr"], generated=["en"]) == ("en", True)
    assert _pick(manual=["en"], generated=["en"]) == ("en", False)


def test_pick_transcript_takes_english_variants_anywhere():
    # WO-2029: "en-US"/"en-CA" are English, for every government.
    assert _pick(generated=["en-US"], gov_id="us:place:2722814") == ("en-US", True)
    assert _pick(manual=["fr", "en-CA"], gov_id=MONTREAL) == ("en-CA", False)
    assert _pick(generated=["en-GB"]) == ("en-GB", True)


def test_pick_transcript_takes_an_expected_language_human_made_first():
    assert _pick(generated=["fr"], gov_id=MONTREAL) == ("fr", True)
    assert _pick(manual=["fr-CA"], generated=["fr"], gov_id=MONTREAL) == (
        "fr-CA",
        False,
    )
    # A Quebec page with a Spanish track and a French one: French only.
    assert _pick(manual=["es"], generated=["fr"], gov_id=MONTREAL) == ("fr", True)


# WO-2029: the 7 real pages the captions lane saved on 2026-12-14 from
# YouTube auto-captions that misheard English speech. Slug, the page's
# real gov_id in the Archive, and the language YouTube labelled the track.
MISHEARD = [
    ("fridley-mn", "us:place:2722814", "nl"),
    ("reminderville-oh", "us:place:3966152", "es"),
    ("north-augusta-sc", "us:place:4550695", "es"),
    ("lennox-sd", "us:place:4636380", "es"),
    ("meeting-09f1d6", "us:place:1315984", "es"),  # Chickamauga, GA
    ("meeting-e9e55b", "us:place:3819620", "th"),  # Dickinson, ND
    ("schenectady-county-ny", "us:county:36093", "th"),
]


@pytest.mark.parametrize("slug,gov_id,lang", MISHEARD)
def test_pick_transcript_refuses_a_misheard_language(slug, gov_id, lang):
    # The track list is synthetic (one generated track, as on those
    # videos); the gov_id and language are each page's real values.
    from fetch_youtube_transcripts import UnexpectedCaptionLanguage

    with pytest.raises(UnexpectedCaptionLanguage) as e:
        _pick(generated=[lang], gov_id=gov_id)
    assert e.value.languages == [lang]


def test_pick_transcript_refuses_other_languages_with_no_gov_id():
    from fetch_youtube_transcripts import UnexpectedCaptionLanguage

    with pytest.raises(UnexpectedCaptionLanguage):
        _pick(generated=["fr"])
    with pytest.raises(UnexpectedCaptionLanguage):
        _pick(generated=["fr"], gov_id="rtr:unknown:www.youtube.com")


def test_pick_transcript_reraises_when_there_is_no_track():
    with pytest.raises(NoTranscriptFound):
        _pick()
    with pytest.raises(NoTranscriptFound):
        _pick(gov_id=MONTREAL)


@pytest.mark.parametrize(
    "gov_id,expected",
    [
        # Real: Montreal, its census division, and Quebec itself.
        (MONTREAL, {"fr"}),
        ("ca:cd:2466", {"fr"}),
        ("ca:pr:24", {"fr"}),
        ("rtr:ca:qc:some-regie", {"fr"}),  # minted id shape; name synthetic
        # Real: Moncton, NB (officially bilingual province).
        ("ca:csd:1307022", {"fr"}),
        # Real: Alfred and Plantagenet, ON -- two Archive pages with real
        # French YouTube captions on 2026-12-16 -- and Hearst, ON.
        ("ca:csd:3502023", {"fr"}),
        ("ca:csd:3556076", {"fr"}),
        # Real: Toronto and Port Hope, ON (English-majority).
        ("ca:csd:3520005", set()),
        ("ca:csd:3514020", set()),
        # Real FIPS: San Juan Municipio, PR. Synthetic as a case: no Puerto
        # Rico page is in the Archive yet.
        ("us:county:72127", {"es"}),
        ("rtr:us:pr:some-board", {"es"}),
        # The 7 misheard pages' governments expect no other language.
        *[(g, set()) for _s, g, _l in MISHEARD],
        (None, set()),
        ("", set()),
        ("rtr:unknown:clinton-county.org", set()),
    ],
)
def test_expected_caption_languages(gov_id, expected):
    from fetch_youtube_transcripts import expected_caption_languages

    assert expected_caption_languages(gov_id) == frozenset(expected)


async def test_process_one_skips_a_misheard_track_without_writing(monkeypatch):
    # WO-2029: fetch_transcript() raises after the list request; process_one
    # returns "skipped" with the detail the drip sends to Whisper, and
    # writes nothing to the Archive. Real slug and gov_id (Fridley, MN).
    from fetch_youtube_transcripts import UnexpectedCaptionLanguage

    monkeypatch.setattr(
        "fetch_youtube_transcripts.YouTubeAssetFinder.check_permanent_failure",
        lambda video_id: (None, None),
    )
    seen = {}

    def _fetch(video_id, expected_languages=frozenset()):
        seen["expected"] = expected_languages
        raise UnexpectedCaptionLanguage(["nl"])

    monkeypatch.setattr("fetch_youtube_transcripts.fetch_transcript", _fetch)
    page = {
        "slug": "fridley-mn",
        "platform": "youtube",
        "gov_id": "us:place:2722814",
        "video_url": "https://www.youtube.com/embed/AAAAAAAAAAA",
    }
    async with aiohttp.ClientSession() as session:
        with _mock_post({}) as calls:
            result = await process_one(session, page, dry_run=False)
    assert calls == []
    assert seen["expected"] == frozenset()
    assert result["status"] == "skipped"
    assert "captions only in nl" in result["detail"]
    assert "NoTranscriptFound" not in result["detail"]


async def test_page_gov_id_reads_the_backlog_once_and_uses_the_page_first(
    monkeypatch,
):
    # Synthetic rows; the shape is transcription-backlog's (slug, gov_id).
    import fetch_youtube_transcripts as f

    reads = []

    async def fake_fetch(session):
        reads.append(1)
        return {"q1": "ca:csd:2466023", "us1": "us:place:2722814"}

    monkeypatch.setattr(f, "_fetch_gov_ids", fake_fetch)
    monkeypatch.setattr(f, "_gov_id_cache", {"at": 0.0, "by_slug": {}})
    lookup = _real_page_gov_id  # the autouse fixture stubs f.page_gov_id
    assert await lookup(None, {"slug": "q1"}) == "ca:csd:2466023"
    assert await lookup(None, {"slug": "us1"}) == "us:place:2722814"
    # a page that carries the key is never looked up
    assert await lookup(None, {"slug": "x", "gov_id": None}) is None
    assert len(reads) == 1
    # an unknown slug re-reads only after GOV_ID_MISS_REFRESH_SECONDS, and
    # is deferred, not judged as "no gov_id" (WO-2075)
    monkeypatch.setattr(f, "_gov_id_waiting", {})
    with pytest.raises(f.GovIdPending):
        await lookup(None, {"slug": "new"})
    assert len(reads) == 1
    f._gov_id_cache["at"] -= f.GOV_ID_MISS_REFRESH_SECONDS + 1
    with pytest.raises(f.GovIdPending):
        await lookup(None, {"slug": "new"})
    assert len(reads) == 2


# WO-2075 (2026-12-29). Synthetic rows modelled on a real case: the drip fed
# carignan-qc-2026-08-05-... at 15:36:19 on 2026-12-28 (fed_pages.csv gave
# it gov_id ca:csd:2457010, Carignan QC), and its captions lane checked it at
# 15:39:49. The backlog read was under 15 minutes old and did not list the
# new slug, so its French track was judged with gov_id=None and the page
# went to Whisper.
CARIGNAN = "carignan-qc-2026-08-05-s-ance-du-conseil-5-ao-t-2026"
CARIGNAN_GOV = "ca:csd:2457010"


def _gov_reader(monkeypatch, answers):
    """Stub the backlog read: each call returns the next dict in `answers`
    (the last one repeats). Returns the list of read times."""
    import fetch_youtube_transcripts as f

    reads = []

    async def fake_fetch(session):
        reads.append(1)
        return answers[min(len(reads), len(answers)) - 1]

    monkeypatch.setattr(f, "_fetch_gov_ids", fake_fetch)
    monkeypatch.setattr(f, "_gov_id_cache", {"at": 0.0, "by_slug": {}})
    monkeypatch.setattr(f, "_gov_id_waiting", {})
    return reads


async def test_wo2075_a_new_slug_is_deferred_then_found_a_minute_later(
    monkeypatch,
):
    import fetch_youtube_transcripts as f

    reads = _gov_reader(monkeypatch, [{"older-page": None}, {CARIGNAN: CARIGNAN_GOV}])
    page = {"slug": CARIGNAN}
    with pytest.raises(f.GovIdPending):
        await _real_page_gov_id(None, page)
    # a second turn inside the minute makes no new read
    with pytest.raises(f.GovIdPending):
        await _real_page_gov_id(None, page)
    assert len(reads) == 1
    f._gov_id_cache["at"] -= f.GOV_ID_MISS_REFRESH_SECONDS + 1
    assert await _real_page_gov_id(None, page) == CARIGNAN_GOV
    assert len(reads) == 2
    assert f.expected_caption_languages(CARIGNAN_GOV) == frozenset({"fr"})
    assert CARIGNAN not in f._gov_id_waiting


async def test_wo2075_a_slug_listed_with_a_null_gov_id_is_truly_unknown(
    monkeypatch,
):
    _gov_reader(monkeypatch, [{CARIGNAN: None}])
    assert await _real_page_gov_id(None, {"slug": CARIGNAN}) is None


async def test_wo2075_the_drips_fed_gov_id_is_used_when_the_read_lacks_the_slug(
    monkeypatch,
):
    _gov_reader(monkeypatch, [{}])
    page = {"slug": CARIGNAN, "fed_gov_id": CARIGNAN_GOV}
    assert await _real_page_gov_id(None, page) == CARIGNAN_GOV
    # the backlog read still wins when it lists the slug, even as null
    _gov_reader(monkeypatch, [{CARIGNAN: None}])
    assert await _real_page_gov_id(None, page) is None


async def test_wo2075_the_wait_is_capped(monkeypatch):
    import fetch_youtube_transcripts as f

    _gov_reader(monkeypatch, [{}])
    since = f.time.time() - f.GOV_ID_WAIT_MAX_SECONDS + 120
    with pytest.raises(f.GovIdPending) as e:
        await _real_page_gov_id(None, {"slug": CARIGNAN, "gov_id_wait_since": since})
    assert e.value.since == since
    since -= 121
    assert (
        await _real_page_gov_id(None, {"slug": CARIGNAN, "gov_id_wait_since": since})
        is None
    )
    # without the caller's record, this module keeps the first miss time
    with pytest.raises(f.GovIdPending) as first:
        await _real_page_gov_id(None, {"slug": "other"})
    f._gov_id_waiting["other"] -= f.GOV_ID_WAIT_MAX_SECONDS
    assert await _real_page_gov_id(None, {"slug": "other"}) is None
    assert first.value.since > 0


async def test_wo2075_process_one_defers_before_any_youtube_request(monkeypatch):
    import fetch_youtube_transcripts as f

    async def pending(session, page):
        raise f.GovIdPending(page["slug"], f.time.time() - 240)

    def no_youtube(*a, **k):
        raise AssertionError("a deferred page must make no YouTube request")

    monkeypatch.setattr(f, "page_gov_id", pending)
    monkeypatch.setattr(f.YouTubeAssetFinder, "check_permanent_failure", no_youtube)
    monkeypatch.setattr(f, "fetch_transcript", no_youtube)
    page = {
        "slug": CARIGNAN,
        "platform": "youtube",
        "video_url": "https://www.youtube.com/watch?v=2mJ_4cr-GaM",
    }
    async with aiohttp.ClientSession() as session:
        with _mock_post({}) as calls:
            result = await process_one(session, page, dry_run=False)
    assert calls == []
    assert result["status"] == "deferred"
    assert f.GOV_ID_PENDING_DETAIL in result["detail"]
    assert "waited 4 min" in result["detail"]
    assert result["wait_since"] > 0


# WO-2029 follow-up (2026-12-16): when every track's label is unexpected,
# read the text of the first track before sending the page to Whisper.
# The segments are REAL: a 60-segment sample of each of the 10 WO-2029
# pages' stored captions (see the fixture's "_about"). Only the fake track
# list around them is synthetic.
_TEXT_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "youtube_drip"
    / "wo2029_caption_text_samples.json"
)


def _text_pages():
    import json

    return json.loads(_TEXT_FIXTURE.read_text())["pages"]


@pytest.mark.parametrize("slug", sorted(_text_pages()))
def test_looks_like_english_matches_what_a_reader_found(slug):
    from fetch_youtube_transcripts import looks_like_english

    page = _text_pages()[slug]
    assert looks_like_english(page["segments"]) is page["english"]


def test_the_fixture_holds_two_english_pages_and_eight_others():
    pages = _text_pages()
    assert len(pages) == 10
    assert sorted(s for s, p in pages.items() if p["english"]) == [
        "meeting-c9c769",
        "rochelle-park-township-nj",
    ]


def test_sound_tags_count_as_no_words():
    # Real Rochelle Park segments carry tags such as "[откашливается]"
    # ("clears throat"): a tag adds no word.
    from fetch_youtube_transcripts import english_word_share

    tagged = [
        s
        for s in _text_pages()["rochelle-park-township-nj"]["segments"]
        if "[" in s["text"]
    ]
    assert tagged
    for seg in tagged:
        bare = {"text": re.sub(r"\[[^\]]*\]", " ", seg["text"])}
        assert english_word_share([seg]) == english_word_share([bare])


def _snippets(segments):
    return [
        SimpleNamespace(
            text=s["text"], start=s["start"], duration=s["end"] - s["start"]
        )
        for s in segments
    ]


class _FetchList(_FakeList):
    """_FakeList whose tracks can be fetched; records every fetch."""

    def __init__(self, tracks):
        self.fetches = []
        self.manual, self.generated = {}, {}
        for code, generated, segments in tracks:

            def fetch(code=code, segments=segments):
                self.fetches.append(code)
                return SimpleNamespace(snippets=_snippets(segments), language_code=code)

            track = SimpleNamespace(
                language_code=code, is_generated=generated, fetch=fetch
            )
            (self.generated if generated else self.manual)[code] = track


def _run(slug, label=None, gov_id=None):
    from fetch_youtube_transcripts import expected_caption_languages, pick_and_fetch

    page = _text_pages()[slug]
    tl = _FetchList([(label or page["label"], True, page["segments"])])
    gov = page["gov_id"] if gov_id is None else gov_id
    return tl, lambda: pick_and_fetch(tl, expected_caption_languages(gov))


@pytest.mark.parametrize("slug", ["meeting-c9c769", "rochelle-park-township-nj"])
def test_english_text_under_a_wrong_label_is_kept_as_english(slug):
    tl, go = _run(slug)
    segments, language = go()
    assert language == "en"
    assert len(segments) > 50
    assert tl.fetches == ["ru"]  # one fetch, the same one WO-2005 made


@pytest.mark.parametrize(
    "slug",
    [
        "fridley-mn",
        "reminderville-oh",
        "north-augusta-sc",
        "lennox-sd",
        "meeting-09f1d6",
        "meeting-e9e55b",
        "schenectady-county-ny",
        "astoria-school-district-1-or",
    ],
)
def test_text_that_is_not_english_still_goes_to_whisper(slug):
    from fetch_youtube_transcripts import UnexpectedCaptionLanguage

    tl, go = _run(slug)
    with pytest.raises(UnexpectedCaptionLanguage):
        go()
    assert len(tl.fetches) == 1


def test_an_expected_or_english_label_is_fetched_once_without_a_text_check():
    # Real Astoria Spanish text under a synthetic Puerto Rico gov_id: the
    # label is expected there, so it is kept as "es".
    tl, go = _run("astoria-school-district-1-or", gov_id="us:county:72127")
    assert go()[1] == "es"
    assert tl.fetches == ["es"]
    tl, go = _run("rochelle-park-township-nj", label="en-US")
    assert go()[1] == "en-US"
    assert tl.fetches == ["en-US"]

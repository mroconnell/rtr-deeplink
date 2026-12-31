"""Tests for scripts/feed_tier3_auto_transcription.py's queue-line format
extension (BACKLOG_DONE.md, 2026-08-29): a queue line can now optionally
carry a second, tab-separated `source_url` field for the case where the
queued URL is itself a bare video link discovered via a *different* page
-- without this, that video gets ingested under its own URL as
source_url, the same real bug already fixed for direct ingests.

The `_push_if_has_video()` tests below also stub out WO-144's queue probe
(`probe_queue_entry`/`append_probe_row`, wired in right after resolve()
and before ingest) -- these tests are about the source_url-override
behavior specifically, not the probe, and a real probe call would hit
yt-dlp/network for a fake URL that was never resolved against anything
real. tests/test_queue_probe.py covers the probe itself.
"""

import csv
from pathlib import Path

import pytest

import scripts.feed_tier3_auto_transcription as _feed_tier3_mod
from app.platforms.queue_probe import ProbeResult
from scripts.feed_tier3_auto_transcription import (
    _parse_queue_line,
    _push_if_has_video,
    blocked_from_github_reason,
    needed_youtube,
    route_kept_line,
    select_batch,
)


@pytest.fixture(autouse=True)
def _redirect_feed_log_csv(monkeypatch, tmp_path):
    """WO-937: `_push_if_has_video()` now calls `_append_feed_log_row()`
    on every real call, which by default writes to the tracked
    tier3_auto_transcription_queue_feed_log.csv -- autouse so every test
    in this module (not just the ones that test the log directly) writes
    to a throwaway path instead of polluting the real tracked file."""
    monkeypatch.setattr(
        _feed_tier3_mod, "FEED_LOG_CSV", tmp_path / "feed_log_autouse.csv"
    )


async def _accepting_probe_stub(
    url, *, video_url=None, source_page_url=None, platform=None, video_format=None
):
    return ProbeResult(
        url=url,
        platform=platform,
        probe_method="test-stub",
        duration_seconds=1200.0,
        date=None,
        size_bytes=None,
        verdict="accept",
        reason=None,
        probe_seconds=0.01,
        over_nine_minutes=True,
    )


def _noop_append_probe_row(sidecar_path, result):
    pass


def test_parse_queue_line_bare_url_has_no_override():
    assert _parse_queue_line("https://example.com/videos/1") == (
        "https://example.com/videos/1",
        None,
        None,
    )


def test_parse_queue_line_splits_on_tab():
    line = "https://youtube.com/watch?v=abc123\thttps://example.gov/agenda/42"
    assert _parse_queue_line(line) == (
        "https://youtube.com/watch?v=abc123",
        "https://example.gov/agenda/42",
        None,
    )


def test_parse_queue_line_trims_whitespace_around_both_fields():
    line = "  https://youtube.com/watch?v=abc123  \t  https://example.gov/agenda/42  "
    assert _parse_queue_line(line) == (
        "https://youtube.com/watch?v=abc123",
        "https://example.gov/agenda/42",
        None,
    )


def test_parse_queue_line_trailing_tab_with_no_second_field_has_no_override():
    assert _parse_queue_line("https://example.com/videos/1\t") == (
        "https://example.com/videos/1",
        None,
        None,
    )


def test_parse_queue_line_three_fields_reads_gov_id():
    """WO-1016: the queue line's optional 3rd field."""
    line = "https://youtube.com/watch?v=abc123\thttps://example.gov/agenda/42\tus:place:0000009"
    assert _parse_queue_line(line) == (
        "https://youtube.com/watch?v=abc123",
        "https://example.gov/agenda/42",
        "us:place:0000009",
    )


def test_parse_queue_line_gov_id_with_blank_source_field():
    """A line can carry a gov_id with no source_url override at all
    (`URL\\t\\tGOV_ID`) -- the same blank-middle-field shape
    tier3_long_meetings_deferred.txt already allows."""
    line = "https://example.granicus.com/player/clip/1\t\tus:place:0000009"
    assert _parse_queue_line(line) == (
        "https://example.granicus.com/player/clip/1",
        None,
        "us:place:0000009",
    )


def test_parse_queue_line_tolerates_six_fields():
    """A deferred-file-shaped line (url/source_url/gov_id/jurisdiction/
    duration/title) still parses correctly -- only the first three
    columns are read, the rest are ignored, not an error."""
    line = "https://a.granicus.com/clip/1\thttps://gov.example/p\tus:place:1\tExample City\t1:40:00\tCouncil Meeting"
    assert _parse_queue_line(line) == (
        "https://a.granicus.com/clip/1",
        "https://gov.example/p",
        "us:place:1",
    )


class _FakeResolvedMeeting:
    def __init__(self, video_url, source_url, video_format=None):
        self.video_url = video_url
        self.source_url = source_url
        # WO-937: real ResolvedMeeting always carries this (None when the
        # adapter set no format); _push_if_has_video() now passes it
        # through to probe_queue_entry(), so a fake standing in for a real
        # result needs the same attribute.
        self.video_format = video_format
        # WO-1991: no transcript, so the length check runs.
        self.segments = []
        self.video_duration_seconds = None
        self.date = None

    def model_dump(self):
        return {"video_url": self.video_url, "source_url": self.source_url}


class _FakeFinder:
    def __init__(self, result):
        self._result = result

    async def resolve(self, url):
        return self._result


async def test_push_if_has_video_overrides_source_url_when_given(monkeypatch):
    import scripts.feed_tier3_auto_transcription as mod

    bare_video_url = "https://youtube.com/watch?v=abc123"
    real_source_url = "https://example.gov/agenda/42"
    result = _FakeResolvedMeeting(
        video_url="https://youtube.com/embed/abc123", source_url=bare_video_url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda url: "youtube")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(
        session=None, url=bare_video_url, source_url_override=real_source_url
    )

    assert "[OK]" in outcome
    assert captured["payload"]["source_url"] == real_source_url


async def test_push_if_has_video_ignores_override_for_a_direct_file_url(monkeypatch):
    """A direct video/audio file is ALSO a bare-video-link shape (WO-303
    added the direct_file adapter after this override was originally
    built for YouTube/Vimeo) -- the override still applies for it."""
    import scripts.feed_tier3_auto_transcription as mod

    bare_video_url = "https://example.gov/recordings/2026-09-08.mp4"
    real_source_url = "https://example.gov/agenda/42"
    result = _FakeResolvedMeeting(video_url=bare_video_url, source_url=bare_video_url)

    monkeypatch.setattr(mod, "detect_platform", lambda url: "direct_file")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page-direct-file"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(
        session=None, url=bare_video_url, source_url_override=real_source_url
    )

    assert "[OK]" in outcome
    assert "override ignored" not in outcome
    assert captured["payload"]["source_url"] == real_source_url


async def test_push_if_has_video_ignores_override_for_a_real_meeting_page(
    monkeypatch,
):
    """WO-1073: the real Mary Esther, FL root cause. When the QUEUED url
    is itself a real meeting page on a platform that can be re-resolved
    on its own (here, a CivicClerk event URL), a paired source_url
    override must be IGNORED, not applied -- applying it discards the
    one URL civicclerk.py's own adapter can actually re-resolve later,
    leaving the page to fail its re-resolve forever (see
    app/platforms/reresolve.py's own writeup of this exact case)."""
    import scripts.feed_tier3_auto_transcription as mod

    real_event_url = "https://maryestherfl.portal.civicclerk.com/event/110/media"
    bare_portal_root = "https://maryestherfl.portal.civicclerk.com"
    result = _FakeResolvedMeeting(
        video_url="https://cpmedia.azureedge.net/maryestherfl/"
        "1a1a01e3-6195-4f33-be2c-4f0c7c235deb.mp4",
        source_url=real_event_url,
    )

    monkeypatch.setattr(mod, "detect_platform", lambda url: "civicclerk")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/mary-esther-fl"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(
        session=None, url=real_event_url, source_url_override=bare_portal_root
    )

    assert "[OK]" in outcome
    assert "override ignored" in outcome
    # The queued (real, re-resolvable) URL is kept as source_url -- NOT
    # the bare portal-root override.
    assert captured["payload"]["source_url"] == real_event_url


async def test_push_if_has_video_leaves_source_url_alone_without_an_override(
    monkeypatch,
):
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://example.granicus.com/player/clip/123"
    result = _FakeResolvedMeeting(
        video_url="https://example.com/v.m3u8", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page-2"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert "[OK]" in outcome
    assert captured["payload"]["source_url"] == url


async def test_push_if_has_video_skips_a_probe_rejected_dead_link(monkeypatch):
    """WO-144: a resolve that comes back with a video_url the probe finds
    dead (a removed video, an empty HLS playlist, ...) must not reach
    ingest at all."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://example.granicus.com/player/clip/999"
    result = _FakeResolvedMeeting(
        video_url="https://example.com/dead.m3u8", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _rejecting_probe(
        url, *, video_url=None, source_page_url=None, platform=None, video_format=None
    ):
        return ProbeResult(
            url=url,
            platform=platform,
            probe_method="hls-master+variant",
            duration_seconds=None,
            date=None,
            size_bytes=None,
            verdict="reject-dead",
            reason="HLS variant playlist carried zero segments",
            probe_seconds=0.05,
            over_nine_minutes=False,
        )

    monkeypatch.setattr(mod, "probe_queue_entry", _rejecting_probe)

    ingest_called = False

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        nonlocal ingest_called
        ingest_called = True
        return {"url": "/m/should-not-happen"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert not ingest_called
    assert "[SKIP]" in outcome
    assert "reject-dead" in outcome
    assert "zero segments" in outcome


async def test_push_if_has_video_refuses_to_ingest_a_line_with_no_owner(monkeypatch):
    """WO-346: a MULTI_GOV_HOSTS host with no tenant_overrides.csv pin
    matching this page must never reach ingest -- it would land on
    `rtr:unknown:{host}`, the exact gap the tier-3 queue ownership audit
    found sitting unrecorded across 478 of 3,012 queue+deferred lines."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://www.youtube.com/watch?v=zzzzzzzzzzz"
    result = _FakeResolvedMeeting(
        video_url="https://www.youtube.com/embed/zzzzzzzzzzz", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "youtube")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(
        mod,
        "has_owner",
        lambda source_url: (False, None, f"{source_url} has no owner"),
    )

    ingest_called = False

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        nonlocal ingest_called
        ingest_called = True
        return {"url": "/m/should-not-happen"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert not ingest_called
    assert outcome.startswith("[NO-OWNER]")
    assert "has no owner" in outcome


async def test_push_if_has_video_ingests_normally_when_owned(monkeypatch):
    """The guard is a refusal, not a new requirement -- an owned line
    (has_owner() True) still ingests exactly as before."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://example.granicus.com/player/clip/42"
    result = _FakeResolvedMeeting(
        video_url="https://example.com/v.m3u8", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(mod, "has_owner", lambda source_url: (True, None, ""))

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page-3"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert "[OK]" in outcome
    assert "gov_id" not in captured["payload"]


async def test_push_if_has_video_sends_the_pins_gov_id_straight_through(monkeypatch):
    """WO-346: when has_owner() found the gov_id from a tenant_overrides.csv
    pin, it rides straight into the ingest payload (CLAUDE.md's "send the
    government's id in every ingest payload" rule) rather than depending
    on the Archive service's own deployed pins being up to date."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://www.youtube.com/watch?v=pinnedvideo1"
    result = _FakeResolvedMeeting(
        video_url="https://www.youtube.com/embed/pinnedvideo1", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "youtube")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(
        mod, "has_owner", lambda source_url: (True, "us:place:0000009", "")
    )

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page-4"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert "[OK]" in outcome
    assert captured["payload"]["gov_id"] == "us:place:0000009"


async def test_push_if_has_video_sends_the_lines_own_gov_id_when_no_pin(monkeypatch):
    """WO-1016: a queue line's own 3rd-field gov_id (e.g. a single-tenant
    host has_owner() can't derive a pin gov_id for at all -- the
    `(True, None, "")` case) still reaches the ingest payload."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://example.granicus.com/player/clip/77"
    result = _FakeResolvedMeeting(
        video_url="https://example.com/v.m3u8", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(mod, "has_owner", lambda source_url: (True, None, ""))

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page-5"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(
        session=None,
        url=url,
        source_url_override=None,
        line_gov_id="us:place:0000042",
    )

    assert "[OK]" in outcome
    assert captured["payload"]["gov_id"] == "us:place:0000042"


async def test_push_if_has_video_lines_gov_id_wins_when_agreeing_with_pin(monkeypatch):
    """WO-1016: when the line's gov_id and has_owner()'s pin gov_id
    agree, ingest proceeds normally with that shared gov_id."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://www.youtube.com/watch?v=agreeing1"
    result = _FakeResolvedMeeting(
        video_url="https://www.youtube.com/embed/agreeing1", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "youtube")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(
        mod, "has_owner", lambda source_url: (True, "us:place:0000009", "")
    )

    captured = {}

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        captured["payload"] = payload
        return {"url": "/m/example-page-6"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(
        session=None,
        url=url,
        source_url_override=None,
        line_gov_id="us:place:0000009",
    )

    assert "[OK]" in outcome
    assert captured["payload"]["gov_id"] == "us:place:0000009"


async def test_push_if_has_video_skips_on_gov_id_disagreement(monkeypatch):
    """WO-1016: a line's own gov_id disagreeing with has_owner()'s pin
    gov_id is a real, unresolved conflict -- CLAUDE.md's "reports report,
    they never guess" standard means the feeder refuses to pick a side,
    skips the line (dropped like any other [SKIP], not put back in the
    queue like [NO-OWNER]), and never calls ingest."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://www.youtube.com/watch?v=disagree1"
    result = _FakeResolvedMeeting(
        video_url="https://www.youtube.com/embed/disagree1", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "youtube")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(
        mod, "has_owner", lambda source_url: (True, "us:place:0000009", "")
    )

    ingest_called = False

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        nonlocal ingest_called
        ingest_called = True
        return {"url": "/m/should-not-happen-2"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(
        session=None,
        url=url,
        source_url_override=None,
        line_gov_id="us:place:9999999",
    )

    assert not ingest_called
    assert outcome.startswith("[SKIP]")
    assert "disagreement" in outcome
    assert "us:place:9999999" in outcome
    assert "us:place:0000009" in outcome


async def test_lmc_pending_lines_keep_exact_owner_through_feeder(monkeypatch):
    """The LMC producer page is evidence, not a source-url override:
    the feeder must check each Swagit video's own pin before ingest."""
    import scripts.feed_tier3_auto_transcription as mod

    pending = (
        Path(__file__).parent.parent
        / "reports"
        / "yesgov_694_pending_queue_2026-09-15.csv"
    )
    with pending.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2

    monkeypatch.setattr(mod, "detect_platform", lambda url: "swagit")
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    for row in rows:
        url, override, _gov_id = _parse_queue_line(row["queue_line"])
        assert url == row["meeting_url"]
        assert override is None
        assert row["first_party_evidence_url"].startswith("https://lmcmedia.org/")

        result = _FakeResolvedMeeting(
            video_url="https://archive-stream.granicus.com/test.m3u8",
            source_url=url,
        )
        monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
        captured = {}

        async def _fake_ingest(
            session, payload, input_url_normalized, *, already_probed=False, caller=""
        ):
            captured["payload"] = payload
            return {"url": "/m/exact-lmc-owner"}

        monkeypatch.setattr(mod, "_ingest", _fake_ingest)
        outcome = await _push_if_has_video(
            session=None, url=url, source_url_override=override
        )
        assert outcome.startswith("[OK]")
        assert captured["payload"]["source_url"] == url
        assert captured["payload"]["gov_id"] == row["gov_id"]

    assert mod.has_owner("https://lmctvny.new.swagit.com/videos/999999")[0] is False


# --- WO-937: a durable per-line result log, not just stdout -------------


def test_append_feed_log_row_writes_header_then_rows(monkeypatch, tmp_path):
    import scripts.feed_tier3_auto_transcription as mod

    log_path = tmp_path / "feed_log.csv"
    monkeypatch.setattr(mod, "FEED_LOG_CSV", log_path)

    mod._append_feed_log_row(
        "https://example.gov/videos/1", "[OK] https://example.gov/videos/1 -> /m/1"
    )
    mod._append_feed_log_row(
        "https://example.gov/videos/2", "[SKIP] no video found on re-resolve: ..."
    )

    with log_path.open(newline="") as f:
        rows = list(csv.DictReader(f))

    assert [r["tag"] for r in rows] == ["OK", "SKIP"]
    assert rows[0]["url"] == "https://example.gov/videos/1"
    assert rows[0]["detail"] == "https://example.gov/videos/1 -> /m/1"
    assert rows[1]["detail"] == "no video found on re-resolve: ..."
    # A real, parseable UTC timestamp, not a placeholder.
    assert rows[0]["timestamp"].endswith("+00:00")


def test_append_feed_log_row_unmocked_no_owner_tag(monkeypatch, tmp_path):
    import scripts.feed_tier3_auto_transcription as mod

    log_path = tmp_path / "feed_log.csv"
    monkeypatch.setattr(mod, "FEED_LOG_CSV", log_path)

    mod._append_feed_log_row(
        "https://youtube.com/watch?v=abc",
        "[NO-OWNER] youtube.com is a shared host with no pin (https://youtube.com/watch?v=abc)",
    )

    with log_path.open(newline="") as f:
        rows = list(csv.DictReader(f))

    assert rows[0]["tag"] == "NO-OWNER"


# --- WO-1064: leave YouTube lines for the drip Mac -------------------------
#
# Real, 2026-09-22 to 2026-09-25: this GitHub-runner feed took the front 12
# queue lines whatever they were. With YouTube lines queued at the front,
# YouTube answered "Sign in to confirm you're not a bot" and the feed
# logged each as reject-dead and dropped it -- 148 real meetings. The
# lines below are real queue lines from that set (plus two ordinary
# Granicus/eScribe lines still queued), one per platform involved.

_YT_LINE = "https://www.youtube.com/watch?v=XYdKJjWRVQM"
_CIVICWEB_LINE = (
    "https://cu.diligent.community/Portal/MeetingInformation.aspx?Id=648"
    "\t\trtr:us:co:university-of-colorado-board-of-regents"
)
_PRIMEGOV_LINE = (
    "https://adamscounty.primegov.com/Portal/Meeting?meetingTemplateId=9697"
    "\t\tus:cousub:4200157472"
)
_CIVICCLERK_LINE = (
    "https://newtriertwpil.portal.civicclerk.com/event/233/media"
    "\t\tus:cousub:1703152909"
)
_GRANICUS_LINE = (
    "https://franklintwpnj.granicus.com/MediaPlayer.php?view_id=1&clip_id=3752"
    "\thttps://franklintwpnj.granicus.com/player/clip/3753?view_id=3"
)
_ESCRIBE_LINE = (
    "https://pub-alfred-plantagenet.escribemeetings.com/Meeting.aspx"
    "?Id=42c217b8-671f-43a6-a2f9-884e728b2060"
)
# WO-1147 (2026-09-27): a real single-video Vimeo URL, from
# tests/test_vimeo.py's own confirmed-real fixtures -- Vimeo now needs the
# same off-GitHub-runner treatment as YouTube (see scripts/youtube_drip.py's
# `lane_vimeo`), so select_batch() must hold this line back too.
_VIMEO_LINE = "https://vimeo.com/1212025580"


def _drip_claims(url):
    # The drip's own classifier -- the thing that decides which lines its
    # feed lane takes -- so this test fails if the two ever disagree.
    from app.platforms import register_all_finders
    from scripts.youtube_drip import _classify_queue_url

    register_all_finders()
    return _classify_queue_url(url)[0]


def test_select_batch_leaves_every_drip_line_in_place():
    lines = [
        _YT_LINE,
        _CIVICWEB_LINE,
        _GRANICUS_LINE,
        _PRIMEGOV_LINE,
        _CIVICCLERK_LINE,
        _ESCRIBE_LINE,
    ]

    batch, remainder = select_batch(lines, _drip_claims, size=12)

    assert batch == [_GRANICUS_LINE, _CIVICCLERK_LINE, _ESCRIBE_LINE]
    # The drip's lines keep their order, still at the front.
    assert remainder == [_YT_LINE, _CIVICWEB_LINE, _PRIMEGOV_LINE]


def test_select_batch_holds_back_a_vimeo_line_too():
    # WO-1147: confirms, rather than assumes, that select_batch() already
    # works for Vimeo for free once _classify_queue_url() claims it --
    # per this WO's own instruction to verify rather than assume.
    lines = [_VIMEO_LINE, _GRANICUS_LINE, _ESCRIBE_LINE]

    batch, remainder = select_batch(lines, _drip_claims, size=12)

    assert batch == [_GRANICUS_LINE, _ESCRIBE_LINE]
    assert remainder == [_VIMEO_LINE]


def test_select_batch_fills_the_batch_from_past_the_youtube_lines():
    # 35 YouTube lines at the front (#1423's shape) must not starve the feed.
    lines = [_YT_LINE] * 35 + [_GRANICUS_LINE, _ESCRIBE_LINE, _CIVICCLERK_LINE]

    batch, remainder = select_batch(lines, _drip_claims, size=2)

    assert batch == [_GRANICUS_LINE, _ESCRIBE_LINE]
    assert remainder == [_YT_LINE] * 35 + [_CIVICCLERK_LINE]


def test_needed_youtube_only_when_the_guard_refused_and_no_page_was_made():
    skipped = "[SKIP] reject-dead: yt-dlp: ERROR: ... (https://x)"
    assert needed_youtube(skipped, refused_before=0, refused_now=1) is True
    # Refused, but the page was still made (video without YouTube captions).
    assert needed_youtube("[OK] https://x -> /m/y", 0, 1) is False
    # An ordinary failure with no YouTube involved is still dropped.
    assert needed_youtube(skipped, refused_before=2, refused_now=2) is False


def test_importing_the_feed_does_not_block_youtube_for_the_drip():
    # The drip Mac imports this module for `_push_if_has_video()`; only
    # this feed's own main() may switch the guard on. A fresh interpreter,
    # because other test modules install the guard in this one.
    import subprocess
    import sys

    probe = (
        "import socket, scripts.feed_tier3_auto_transcription;"
        "print(socket.getaddrinfo.__module__)"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "socket"


# --- WO-1143: don't drop a line this runner can't reach -------------------
#
# Real, 2026-09-22 to 2026-09-27 (tier3_auto_transcription_queue_feed_log.
# csv): 159 lines dropped as reject-dead for YouTube's "Sign in to confirm
# you're not a bot" (all before WO-1064 merged 2026-09-25T18:19 UTC -- 0
# since) and 49 for an HTTP 403 on the HLS master/variant playlist or a
# direct-file HEAD/ranged-GET (Granicus, Cablecast, Swagit -- still
# happening; proven live reachable from an office Mac,
# evansville.granicus.com/MediaPlayer.php?view_id=1&clip_id=8744).


def _probe(
    *,
    verdict="reject-dead",
    reason="HLS variant playlist carried zero segments",
    probe_method="hls-master+variant",
):
    return ProbeResult(
        url="https://example.com",
        platform="granicus",
        probe_method=probe_method,
        duration_seconds=None,
        date=None,
        size_bytes=None,
        verdict=verdict,
        reason=reason,
        probe_seconds=0.05,
        over_nine_minutes=False,
    )


def test_blocked_from_github_reason_matches_hls_master_403():
    probe = _probe(
        reason="HLS master playlist returned HTTP 403",
        probe_method="hls-master+variant",
    )
    assert blocked_from_github_reason(probe) == "hls-403"


def test_blocked_from_github_reason_matches_hls_variant_403():
    probe = _probe(
        reason="HLS variant playlist returned HTTP 403",
        probe_method="hls-master+variant",
    )
    assert blocked_from_github_reason(probe) == "hls-403"


def test_blocked_from_github_reason_matches_direct_file_head_403():
    probe = _probe(
        reason="HEAD/ranged-GET on the media file returned HTTP 403",
        probe_method="head+ffprobe",
    )
    assert blocked_from_github_reason(probe) == "hls-403"


def test_blocked_from_github_reason_matches_direct_file_ranged_get_403():
    probe = _probe(
        reason="HEAD/ranged-GET on the media file returned HTTP 403",
        probe_method="ranged-get+ffprobe",
    )
    assert blocked_from_github_reason(probe) == "hls-403"


def test_blocked_from_github_reason_matches_youtube_bot_wall_text():
    """The guard normally catches this before yt-dlp ever produces this
    exact message (see needed_youtube()) -- this is the second net for a
    request that reached the network anyway."""
    probe = _probe(
        reason="yt-dlp: ERROR: [youtube] abc123: Sign in to confirm you're not a bot",
        probe_method="yt-dlp-metadata",
    )
    assert blocked_from_github_reason(probe) == "youtube-bot-wall"


def test_blocked_from_github_reason_leaves_a_genuine_404_alone():
    """A real 404 is a real dead link -- must keep dropping exactly as
    before, not get swept into the "kept" bucket."""
    probe = _probe(
        reason="HLS master playlist returned HTTP 404",
        probe_method="hls-master+variant",
    )
    assert blocked_from_github_reason(probe) is None


def test_blocked_from_github_reason_leaves_a_genuine_dns_or_timeout_alone():
    probe = _probe(
        reason="HLS master playlist was unreachable (timeout or connection error)",
        probe_method="hls-master+variant",
    )
    assert blocked_from_github_reason(probe) is None


def test_blocked_from_github_reason_leaves_zero_segments_alone():
    probe = _probe(reason="HLS variant playlist carried zero segments")
    assert blocked_from_github_reason(probe) is None


def test_blocked_from_github_reason_requires_the_right_probe_method():
    """A coincidental "403" substring in an unrelated message (e.g. a
    resolve-time error that happens to quote a status code) must not
    match just because the word is present -- only the exact HLS/
    direct-file probe shapes do."""
    probe = _probe(
        reason="resolve raised: something mentioning code 403 in passing",
        probe_method="resolve",
    )
    assert blocked_from_github_reason(probe) is None


def test_blocked_from_github_reason_ignores_non_dead_verdicts():
    probe = _probe(
        verdict="reject-short",
        reason="duration 30.0s is below the 60s meeting-plausibility floor",
    )
    assert blocked_from_github_reason(probe) is None


def test_route_kept_line_sorts_youtube_from_not_reachable():
    assert (
        route_kept_line(
            "[NOT-REACHABLE-FROM-GITHUB] youtube-bot-wall: yt-dlp: ... (https://x)"
        )
        == "youtube"
    )
    assert (
        route_kept_line(
            "[NOT-REACHABLE-FROM-GITHUB] hls-403: HLS master playlist "
            "returned HTTP 403 (https://x)"
        )
        == "not-reachable"
    )
    assert route_kept_line("[SKIP] reject-dead: ... (https://x)") is None
    assert route_kept_line("[OK] https://x -> /m/y") is None


def test_wo1993_drive_not_served_is_retry_later_and_kept():
    from app.platforms.queue_probe import DRIVE_RETRY_MARKER
    from scripts.feed_tier3_auto_transcription import retry_later_reason

    probe = _probe(
        reason=f"{DRIVE_RETRY_MARKER}: it served the file's first bytes but "
        "ffprobe could not read a duration",
        probe_method="head+ffprobe",
    )
    assert retry_later_reason(probe) == "drive-not-served"
    assert blocked_from_github_reason(probe) is None
    assert (
        retry_later_reason(_probe(reason="ffprobe could not read a duration")) is None
    )
    assert (
        route_kept_line("[RETRY-LATER] drive-not-served: ... (https://x)")
        == "not-reachable"
    )


@pytest.mark.parametrize(
    "error_text, expected_prefix",
    [
        # The real message from the direct drip's log, 2026-12-11 16:56
        # (Drive file 10KnJjMtSLxrqStAtxFa_uvKlB9B76EzL): the first probe
        # passed, then _ingest()'s second probe got a page from Drive.
        (
            "[SKIP] reject-dead: Google Drive did not serve the file: it served a page",
            "[RETRY-LATER] drive-not-served",
        ),
        # Any other rejection at ingest keeps failing as before.
        ("[SKIP] reject-dead: ffprobe could not read a duration", "[FAIL]"),
    ],
)
async def test_wo1993_drive_refusal_at_ingest_is_retry_later_not_fail(
    monkeypatch, error_text, expected_prefix
):
    import scripts.feed_tier3_auto_transcription as mod
    from scripts.bulk_ingest import IngestGateRejected

    # Real queue line (Nekoosa School District, WI): the line's own gov_id
    # is what lets a shared host like drive.google.com reach ingest.
    url = (
        "https://drive.google.com/file/d/10KnJjMtSLxrqStAtxFa_uvKlB9B76EzL/view"
        "?usp=sharing"
    )
    source = "https://www.nekoosasd.net/district/board-of-education.cfm"
    result = _FakeResolvedMeeting(video_url=url, source_url=url)

    monkeypatch.setattr(mod, "detect_platform", lambda u: "direct_file")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accepting_probe_stub)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _refusing_ingest(session, payload, input_url_normalized, **kwargs):
        raise IngestGateRejected(error_text)

    monkeypatch.setattr(mod, "_ingest", _refusing_ingest)

    outcome = await _push_if_has_video(
        session=None, url=url, source_url_override=source, line_gov_id="us:sd:5510380"
    )

    assert outcome.startswith(expected_prefix), outcome


class _RaisingFinder:
    async def resolve(self, url):
        raise TimeoutError("drive.usercontent.google.com timed out")


@pytest.mark.parametrize("raises", [False, True])
async def test_wo2000_drive_link_with_no_video_on_resolve_is_retry_later(
    monkeypatch, raises
):
    """WO-2000: between 2026-12-11 and 12-14 the direct drip dropped 7
    Drive lines as "[SKIP] no video found on re-resolve" or "[SKIP] resolve
    raised" (~/.rtr/direct_drip/stdout_20261211.log), each right after
    hours of RETRY-LATER on the same file: Drive was answering the
    resolver's HEAD with its virus-scan page. Synthetic resolve result
    (the real ResolvedMeeting shape, the real direct_file warning text);
    the URL is a real queue line's."""
    import scripts.feed_tier3_auto_transcription as mod
    from app.platforms.base import ResolvedMeeting
    from scripts.feed_tier3_auto_transcription import (
        _push_if_has_video,
        route_kept_line,
    )

    url = (
        "https://drive.google.com/file/d/12UEfUVFJWGJcLI9hL6b4kaktoOaDAT-H/view"
        "?usp=sharing"
    )
    no_video = ResolvedMeeting(
        platform="direct_file",
        source_url=url,
        video_warnings=[
            "direct_file: could not confirm this URL serves a playable video "
            "or audio file (Content-Type: 'text/html; charset=utf-8')"
        ],
    )
    monkeypatch.setattr(mod, "detect_platform", lambda u: "direct_file")
    monkeypatch.setattr(
        mod,
        "get_finder",
        lambda platform: _RaisingFinder() if raises else _FakeFinder(no_video),
    )

    outcome = await _push_if_has_video(session=None, url=url)

    assert outcome.startswith("[RETRY-LATER] drive-not-served:"), outcome
    assert url in outcome
    assert route_kept_line(outcome) == "not-reachable"  # GitHub feed keeps it


async def test_wo2000_non_drive_link_with_no_video_still_skips(monkeypatch):
    import scripts.feed_tier3_auto_transcription as mod
    from app.platforms.base import ResolvedMeeting
    from scripts.feed_tier3_auto_transcription import _push_if_has_video

    url = "https://hamden.org/boe-meeting-agendas-minutes-2020"
    monkeypatch.setattr(mod, "detect_platform", lambda u: "direct_file")
    monkeypatch.setattr(
        mod,
        "get_finder",
        lambda platform: _FakeFinder(
            ResolvedMeeting(platform="direct_file", source_url=url)
        ),
    )
    outcome = await _push_if_has_video(session=None, url=url)
    assert outcome == f"[SKIP] no video found on re-resolve: {url}"


async def test_push_if_has_video_keeps_a_line_403d_only_from_this_runner(
    monkeypatch,
):
    """WO-1143: Granicus/Cablecast/Swagit refuse GitHub's IP ranges with a
    plain HTTP 403 even with the correct headers this probe already
    sends -- proven live reachable from an office connection
    (evansville.granicus.com, BACKLOG_DONE.md). Must not be dropped."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://evansville.granicus.com/MediaPlayer.php?view_id=1&clip_id=8744"
    result = _FakeResolvedMeeting(
        video_url="https://evansville.granicus.com/videos/8744.m3u8", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _blocked_probe(
        url, *, video_url=None, source_page_url=None, platform=None, video_format=None
    ):
        return _probe(
            reason="HLS master playlist returned HTTP 403",
            probe_method="hls-master+variant",
        )

    monkeypatch.setattr(mod, "probe_queue_entry", _blocked_probe)

    ingest_called = False

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        nonlocal ingest_called
        ingest_called = True
        return {"url": "/m/should-not-happen"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert not ingest_called
    assert outcome.startswith("[NOT-REACHABLE-FROM-GITHUB] hls-403")
    assert route_kept_line(outcome) == "not-reachable"


async def test_push_if_has_video_still_drops_a_genuinely_dead_404(monkeypatch):
    """Regression: this WO must not soften a real dead link into
    "kept" -- a 404 (removed recording) keeps dropping exactly as
    before."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://example.granicus.com/player/clip/404404"
    result = _FakeResolvedMeeting(
        video_url="https://example.com/gone.m3u8", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _dead_probe(
        url, *, video_url=None, source_page_url=None, platform=None, video_format=None
    ):
        return _probe(
            reason="HLS master playlist returned HTTP 404",
            probe_method="hls-master+variant",
        )

    monkeypatch.setattr(mod, "probe_queue_entry", _dead_probe)

    ingest_called = False

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        nonlocal ingest_called
        ingest_called = True
        return {"url": "/m/should-not-happen"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert not ingest_called
    assert outcome.startswith("[SKIP] reject-dead")
    assert route_kept_line(outcome) is None


async def test_push_if_has_video_keeps_a_youtube_bot_wall_that_reached_the_network(
    monkeypatch,
):
    """Defense-in-depth net: if the literal "Sign in to confirm you're not
    a bot" text ever reaches this probe (the guard didn't catch it
    first), it must still be kept, not dropped as reject-dead."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://newtriertwpil.portal.civicclerk.com/event/233/media"
    result = _FakeResolvedMeeting(
        video_url="https://www.youtube.com/watch?v=abc12345678", source_url=url
    )

    monkeypatch.setattr(mod, "detect_platform", lambda u: "civicclerk")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _bot_wall_probe(
        url, *, video_url=None, source_page_url=None, platform=None, video_format=None
    ):
        return _probe(
            reason="yt-dlp: ERROR: [youtube] abc12345678: Sign in to confirm "
            "you're not a bot",
            probe_method="yt-dlp-metadata",
        )

    monkeypatch.setattr(mod, "probe_queue_entry", _bot_wall_probe)

    ingest_called = False

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        nonlocal ingest_called
        ingest_called = True
        return {"url": "/m/should-not-happen"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await _push_if_has_video(session=None, url=url, source_url_override=None)

    assert not ingest_called
    assert outcome.startswith("[NOT-REACHABLE-FROM-GITHUB] youtube-bot-wall")
    assert route_kept_line(outcome) == "youtube"


def test_a_kept_403_line_goes_to_the_end_not_the_front_of_the_next_batch():
    """WO-1143: main() appends a kept NOT-REACHABLE-FROM-GITHUB line to
    the end of `remainder`, the same shape as no_owner_lines/
    youtube_lines -- so the next run's batch is filled from fresh,
    not-yet-tried lines first, and this line only comes up again once
    everything ahead of it has had a turn. It never blocks the 12 lines
    behind it (the queue's own "head")."""
    fresh_lines = [f"https://x{i}.granicus.com/player/clip/{i}" for i in range(20)]
    kept_403_line = (
        "https://evansville.granicus.com/MediaPlayer.php?view_id=1&clip_id=8744"
    )

    # Mirrors main()'s own `remainder = remainder + not_reachable_lines`.
    remainder_after_one_run = fresh_lines + [kept_403_line]

    batch, remainder = select_batch(remainder_after_one_run, lambda url: False, size=12)

    assert kept_403_line not in batch
    assert batch == fresh_lines[:12]
    assert remainder == fresh_lines[12:] + [kept_403_line]


async def test_push_if_has_video_accepts_cablecast_when_length_lookup_404s(monkeypatch):
    """Ryan 2026-10-05: Cablecast accepts a meeting when the probe fails
    (Weston FL shape: Reflect API answers 404)."""
    import scripts.feed_tier3_auto_transcription as mod
    from tests.aiohttp_mock import FakeResponse, mock_session

    page = "https://reflect-peg-westonfl.cablecast.tv/show/221?site=1"
    video = "https://peg-westonfl-cablecast.cablecast.tv/vod/221-Commission/vod.m3u8"
    result = _FakeResolvedMeeting(video_url=video, source_url=page)
    monkeypatch.setattr(mod, "detect_platform", lambda url: "cablecast")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _fake_ingest(
        session, payload, input_url_normalized, *, already_probed=False, caller=""
    ):
        return {"url": "/m/example-page"}

    monkeypatch.setattr(mod, "_ingest", _fake_ingest)
    routes = {
        "https://reflect-peg-westonfl.cablecast.tv/cablecastapi/v1/shows/221": FakeResponse(
            status=404, text=""
        ),
        "https://peg-westonfl-cablecast.cablecast.tv/cablecastapi/v1/shows/221": FakeResponse(
            status=404, text=""
        ),
    }
    with mock_session(routes, post_routes={}):
        outcome = await _push_if_has_video(session=None, url=page)
    assert "[OK]" in outcome


async def test_push_if_has_video_still_skips_non_cablecast_dead_link(monkeypatch):
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://example.granicus.com/player/clip/1"
    result = _FakeResolvedMeeting(video_url=url, source_url=url)
    monkeypatch.setattr(mod, "detect_platform", lambda u: "granicus")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)

    async def _dead(
        url, *, video_url=None, source_page_url=None, platform=None, video_format=None
    ):
        return ProbeResult(
            url=url,
            platform=platform,
            probe_method="t",
            duration_seconds=None,
            date=None,
            size_bytes=None,
            verdict="reject-dead",
            reason="HTTP 404",
            probe_seconds=0.01,
        )

    monkeypatch.setattr(mod, "probe_queue_entry", _dead)
    outcome = await _push_if_has_video(session=None, url=url)
    assert outcome.startswith("[SKIP] reject-dead")


async def test_main_refuses_to_run_without_ffprobe(tmp_path, monkeypatch):
    """WO-1983: with no ffprobe on PATH every direct-file probe fails and
    reads as a dead file, so the line is dropped. main() must stop first
    and leave the queue file exactly as it was."""
    queue = tmp_path / "queue.txt"
    queue.write_text("https://example.gov/meeting.mp3\t\tus:place:0000000\n")
    monkeypatch.setattr(_feed_tier3_mod, "QUEUE_FILE", queue)
    monkeypatch.setattr(_feed_tier3_mod.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit):
        await _feed_tier3_mod.main()
    assert queue.read_text() == "https://example.gov/meeting.mp3\t\tus:place:0000000\n"


@pytest.mark.parametrize(
    "page_title, expect_ingest",
    [
        ("Google Drive - Virus scan warning", True),
        ("Google Drive - Quota exceeded", False),
    ],
)
async def test_drive_scan_warning_page_is_ingested_for_render(
    monkeypatch, page_title, expect_ingest
):
    """2026-12-17: 55 of 77 Drive lines (Dec 12-16) got Drive's virus-scan
    warning page on GitHub and the Mac, yet the same files served video/mp4
    to another network, and the Render workers read Drive files (jobs
    14281, 14378). So a line that only hit that page is ingested and Render
    decides at pickup. Any other Drive page still waits. Synthetic probe
    result; its reason is the real text queue_probe writes. The URL is a
    real queue line's."""
    import scripts.feed_tier3_auto_transcription as mod
    from app.platforms.queue_probe import DRIVE_RETRY_MARKER

    url = "https://drive.google.com/file/d/10nrjv7irK00ws47c18DbwdiDFwMpR6Ud/view"
    media = (
        "https://drive.usercontent.google.com/download?"
        "id=10nrjv7irK00ws47c18DbwdiDFwMpR6Ud&export=download&confirm=t"
    )
    result = _FakeResolvedMeeting(video_url=media, source_url=url)

    async def _warning_probe(*args, **kwargs):
        return _probe(
            reason=f"{DRIVE_RETRY_MARKER}: it served a page "
            f"({page_title!r}) instead of the file",
            probe_method="head+ffprobe",
        )

    calls = []

    async def _fake_ingest(
        session,
        payload,
        input_url_normalized,
        *,
        already_probed=False,
        caller="",
        length_probe=None,
    ):
        # The real _ingest() probes a video-only payload again unless it is
        # handed a verdict; from GitHub that second probe gets the same
        # warning page (live 2026-12-17, run 50152126365).
        assert length_probe is not None, "_ingest would re-probe Drive"
        assert not length_probe.verdict.startswith("reject-")
        calls.append(payload)
        return {"url": "/m/example-page"}

    monkeypatch.setattr(mod, "detect_platform", lambda u: "direct_file")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _warning_probe)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(mod, "has_owner", lambda u: (True, "us:test:1", "pinned"))
    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await mod._push_if_has_video(session=None, url=url)

    if expect_ingest:
        assert outcome.startswith("[OK]"), outcome
        assert len(calls) == 1
    else:
        assert outcome.startswith("[RETRY-LATER] drive-not-served:"), outcome
        assert calls == []


async def test_accepted_drive_probe_is_handed_to_ingest(monkeypatch):
    """2026-12-18 run 50212094546: 18 of 18 Drive lines passed the feed's
    probe (accept, real duration), then _ingest()'s repeat probe got Drive's
    warning page. The feed must hand its accepted verdict to _ingest() so
    Drive is read once. Real queue URL; synthetic probe result."""
    import scripts.feed_tier3_auto_transcription as mod

    url = "https://drive.google.com/file/d/1gRPMRPTtWYtwI--i6AEjqtIqWiLsv1JH/view"
    media = (
        "https://drive.usercontent.google.com/download?"
        "id=1gRPMRPTtWYtwI--i6AEjqtIqWiLsv1JH&export=download&confirm=t"
    )
    result = _FakeResolvedMeeting(video_url=media, source_url=url)
    accepted = _probe(verdict="accept", reason="", probe_method="head+ffprobe")

    async def _accept_probe(*args, **kwargs):
        return accepted

    handed = []

    async def _fake_ingest(
        session,
        payload,
        input_url_normalized,
        *,
        already_probed=False,
        caller="",
        length_probe=None,
    ):
        assert length_probe is not None, "_ingest would read Drive a second time"
        handed.append(length_probe)
        return {"url": "/m/example-page"}

    monkeypatch.setattr(mod, "detect_platform", lambda u: "direct_file")
    monkeypatch.setattr(mod, "get_finder", lambda platform: _FakeFinder(result))
    monkeypatch.setattr(mod, "probe_queue_entry", _accept_probe)
    monkeypatch.setattr(mod, "append_probe_row", _noop_append_probe_row)
    monkeypatch.setattr(mod, "has_owner", lambda u: (True, "us:test:1", "pinned"))
    monkeypatch.setattr(mod, "_ingest", _fake_ingest)

    outcome = await mod._push_if_has_video(session=None, url=url)

    assert outcome.startswith("[OK]"), outcome
    assert handed == [accepted]


class _Refused(Exception):
    """Same shape as aiohttp.ClientResponseError: a numeric `status`."""

    def __init__(self, status):
        super().__init__(f"{status}, message='Forbidden'")
        self.status = status


class _RefusingFinder:
    def __init__(self, error):
        self.error = error

    async def resolve(self, url):
        raise self.error


@pytest.mark.parametrize(
    "status, tag, bucket",
    [
        (403, "[NOT-REACHABLE-FROM-GITHUB] page-403", "not-reachable"),
        (404, "[SKIP] resolve raised", None),
    ],
)
async def test_push_if_has_video_keeps_a_line_whose_page_403s(
    monkeypatch, status, tag, bucket
):
    """WO-2090: run 52922936721 (2026-12-31) dropped 4 eScribe council
    meetings because the page itself answered 403. A 404 still drops."""
    url = "https://pub-campbell.escribemeetings.com/Meeting.aspx?Id=39edefb9"
    monkeypatch.setattr(
        _feed_tier3_mod,
        "get_finder",
        lambda platform: _RefusingFinder(_Refused(status)),
    )
    outcome = await _push_if_has_video(session=None, url=url)
    assert outcome.startswith(tag)
    assert route_kept_line(outcome) == bucket


async def test_main_asks_a_refusing_host_once_and_keeps_all_its_lines(
    tmp_path, monkeypatch
):
    """WO-2090: after one page-403 the host's other lines are kept without
    another request; other hosts still get their turn."""
    refused = [
        f"https://pub-campbell.escribemeetings.com/Meeting.aspx?Id={i}"
        for i in range(3)
    ]
    other = "https://example.gov/meeting.mp3"
    queue = tmp_path / "queue.txt"
    queue.write_text("\n".join([refused[0], other, *refused[1:]]) + "\n")
    asked = []

    async def _push(session, url, *args, **kwargs):
        asked.append(url)
        if "escribemeetings" in url:
            return f"[NOT-REACHABLE-FROM-GITHUB] page-403: 403 ({url})"
        return f"[OK] {url} -> /m/x"

    monkeypatch.setattr(_feed_tier3_mod, "QUEUE_FILE", queue)
    monkeypatch.setattr(_feed_tier3_mod, "FEED_LOG_CSV", tmp_path / "log.csv")
    monkeypatch.setattr(_feed_tier3_mod, "REQUEST_DELAY_SECONDS", 0)
    monkeypatch.setattr(_feed_tier3_mod.shutil, "which", lambda name: "/bin/true")
    monkeypatch.setattr(_feed_tier3_mod, "_push_if_has_video", _push)
    # The depth report is best-effort; no address means it warns and moves on.
    monkeypatch.setattr(_feed_tier3_mod, "_base_url", lambda: "not-a-url")
    await _feed_tier3_mod.main()

    assert asked == [refused[0], other]
    assert queue.read_text().splitlines() == refused

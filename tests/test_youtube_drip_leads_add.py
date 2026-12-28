"""WO-1991: a lead is added at once, a transcript means no length check, and
a yt-dlp "reload" error consumes nothing.

Synthetic: no network and no YouTube. The error text is the real one from the
drip log of 2026-12-10 (videos OaNPgJw2Fjk and Gh6hRcUJ_Wk)."""

import asyncio

import scripts.feed_tier3_auto_transcription as feed_mod
import scripts.youtube_drip as yd
import scripts.youtube_leads_fetch as leads
from app.platforms.models import ResolvedMeeting, TranscriptSegment

RELOAD = (
    "[SKIP] reject-dead: yt-dlp: ERROR: [youtube] OaNPgJw2Fjk: The page needs "
    "to be reloaded. (https://www.youtube.com/watch?v=OaNPgJw2Fjk)"
)
VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _drip(tmp_path, monkeypatch, results):
    state = yd.State(tmp_path / "state.json")
    drip = yd.Drip(
        state,
        dry_run=False,
        lanes=("captions", "feed", "audio", "leads"),
        audio_per_day=3,
        spacing=0.0,
        model_size=None,
        cpu_threads=None,
        jitter=0.0,
    )
    calls = []

    async def fake_push(session, url, src, gov_id, **kw):
        calls.append((url, gov_id))
        return results.pop(0)

    monkeypatch.setattr(feed_mod, "_push_if_has_video", fake_push)
    return drip, calls


def _leads_files(tmp_path, monkeypatch, verdict):
    queue = tmp_path / "leads.csv"
    queue.write_text(
        "channel_url,gov_id,government,state,kind\n"
        "https://www.youtube.com/@example,us:test,Example,OH,channel\n"
    )
    monkeypatch.setattr(yd, "LEADS_QUEUE_CSV", queue)
    monkeypatch.setattr(yd, "LEADS_PROGRESS_PATH", tmp_path / "progress.json")
    monkeypatch.setattr(yd, "LEADS_RESULTS_PATH", tmp_path / "results.jsonl")
    buffer = tmp_path / "buffer.txt"
    monkeypatch.setattr(yd, "LOCAL_LEADS_QUEUE_BUFFER", buffer)
    monkeypatch.setattr(leads, "process_row", lambda row, wait=None: verdict)
    return buffer


LEAD_KEY = "leads|https://www.youtube.com/@example"


def _page_under(gov_id):
    async def lookup(session, slug):
        return {"slug": slug, "gov_id": gov_id}

    return lookup


def _progress(tmp_path):
    import json

    p = json.loads((tmp_path / "progress.json").read_text())
    return p["done_urls"], p["passed_govs"]


def _verdict(kind="pass", reason="ok"):
    return leads.Verdict(
        "https://www.youtube.com/@example",
        "us:test",
        "Example",
        "channel",
        kind,
        reason,
        picked_video_url=VIDEO if kind == "pass" else None,
    )


def test_a_lead_is_added_at_once(tmp_path, monkeypatch):
    drip, calls = _drip(tmp_path, monkeypatch, [f"[OK] {VIDEO} -> /m/x"])
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    monkeypatch.setattr(yd, "lookup_recent_page", _page_under("us:test"))
    assert asyncio.run(drip.lane_leads(None)) == (True, None)
    assert calls == [(VIDEO, "us:test")]
    assert drip.state.data["fed"][VIDEO].startswith("[OK]")
    assert not buffer.exists()
    assert _progress(tmp_path) == (["https://www.youtube.com/@example"], ["us:test"])


def test_a_reload_error_on_the_add_keeps_the_lead(tmp_path, monkeypatch):
    drip, _ = _drip(tmp_path, monkeypatch, [RELOAD])
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    assert asyncio.run(drip.lane_leads(None)) == (True, None)
    assert VIDEO not in drip.state.data["fed"]
    assert not buffer.exists()
    assert _progress(tmp_path) == ([], [])
    assert drip.state.is_deferred(LEAD_KEY)
    assert drip.state.data["strikes"].get(LEAD_KEY) is None  # YouTube's, not a strike


def test_a_reload_error_on_the_channel_keeps_the_lead(tmp_path, monkeypatch):
    drip, calls = _drip(tmp_path, monkeypatch, [])
    reason = "could not fetch channel: ERROR: The page needs to be reloaded."
    _leads_files(tmp_path, monkeypatch, _verdict("needs-human", reason))
    assert asyncio.run(drip.lane_leads(None)) == (True, None)
    assert not (tmp_path / "progress.json").exists()
    assert drip.state.is_deferred("leads|https://www.youtube.com/@example")


def test_a_reload_error_does_not_consume_a_queue_line(tmp_path, monkeypatch):
    drip, _ = _drip(tmp_path, monkeypatch, [RELOAD])
    queue = tmp_path / "queue.txt"
    queue.write_text(VIDEO + "\n")
    monkeypatch.setattr(yd, "QUEUE_FILE", queue)
    monkeypatch.setattr(yd, "needs_youtube_lines", lambda: [])
    assert asyncio.run(drip.lane_feed(None)) == (True, None)
    assert VIDEO not in drip.state.data["fed"]
    assert drip.state.is_deferred(f"feed|{VIDEO}")
    assert drip.current_item is None


def _push_with(monkeypatch, result):
    """Runs the real add step with everything outside it faked."""
    seen = {"probes": 0}

    class Finder:
        async def resolve(self, url):
            return result

    async def probe(*a, **k):
        seen["probes"] += 1
        raise AssertionError("the video must not be looked up again")

    async def ingest(session, payload, normalized, **kw):
        seen["length_probe"] = kw.get("length_probe")
        return {"url": "/m/x"}

    monkeypatch.setattr(feed_mod, "get_finder", lambda platform: Finder())
    monkeypatch.setattr(feed_mod, "probe_queue_entry", probe)
    monkeypatch.setattr(feed_mod, "append_probe_row", lambda *a, **k: None)
    monkeypatch.setattr(feed_mod, "_ingest", ingest)
    outcome = asyncio.run(feed_mod._push_if_has_video(None, VIDEO, None, "us:test"))
    return outcome, seen


def _meeting(**kw):
    return ResolvedMeeting(
        platform="youtube",
        source_url=VIDEO,
        video_url="https://www.youtube.com/embed/dQw4w9WgXcQ",
        video_format="youtube",
        **kw,
    )


def test_a_transcript_means_no_length_check(monkeypatch):
    segment = TranscriptSegment(start=0, end=30, text="Call to order.")
    outcome, seen = _push_with(
        monkeypatch, _meeting(segments=[segment], video_duration_seconds=30)
    )
    assert outcome.startswith("[OK]")
    assert seen == {"probes": 0, "length_probe": None}


def test_without_a_transcript_the_resolve_length_is_used(monkeypatch):
    outcome, seen = _push_with(monkeypatch, _meeting(video_duration_seconds=3600))
    assert outcome.startswith("[OK]")
    assert seen["probes"] == 0
    assert seen["length_probe"].verdict == "accept"


def test_a_short_video_with_no_transcript_is_still_refused(monkeypatch):
    outcome, seen = _push_with(monkeypatch, _meeting(video_duration_seconds=5))
    assert outcome.startswith("[SKIP] reject-short")
    assert "length_probe" not in seen  # never reached the ingest


# --- WO-2063: a government is done only once its page exists under its id ---
#
# Synthetic: no network and no YouTube. The add results copy the real
# strings _push_if_has_video() returns ("[FAIL] ingest failed: <url>
# (ingest failed (409): ...)", bulk_ingest._ingest()'s RuntimeError, and
# archive/main.py's 409 body). The `gov_id` keyword failure is the real one
# 26 lines hit on 2026-09-14, before PR #1182.

GOV_KWARG_FAIL = (
    f"[FAIL] ingest failed: {VIDEO} (_ingest() got an unexpected keyword "
    "argument 'gov_id')"
)
MISMATCH_409 = (
    f"[FAIL] ingest failed: {VIDEO} (ingest failed (409): "
    '{"detail":"gov_id mismatch with the existing page","existing_gov_id":'
    '"us:other","supplied_gov_id":"us:test"})'
)


def test_a_failed_add_leaves_the_government_open(tmp_path, monkeypatch):
    drip, _ = _drip(tmp_path, monkeypatch, [GOV_KWARG_FAIL])
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    assert asyncio.run(drip.lane_leads(None)) == (True, None)
    assert _progress(tmp_path) == ([], [])
    assert drip.state.data["strikes"][LEAD_KEY] == 1
    assert drip.state.is_deferred(LEAD_KEY)
    assert drip.current_item is None  # so tick() keeps the strike
    assert not buffer.exists()  # the lead itself is retried
    assert VIDEO not in drip.state.data["fed"]


def test_a_lead_that_keeps_failing_is_given_up(tmp_path, monkeypatch):
    drip, calls = _drip(tmp_path, monkeypatch, [GOV_KWARG_FAIL] * 3)
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    alerts = []
    monkeypatch.setattr(drip, "_alert", alerts.append)  # no macOS notification
    for _ in range(3):
        drip.state.data["deferred_until"].pop(LEAD_KEY, None)  # time passes
        asyncio.run(drip.lane_leads(None))
    assert len(calls) == 3
    done, passed = _progress(tmp_path)
    assert done == ["https://www.youtube.com/@example"]
    assert passed == []  # never done for the government
    assert LEAD_KEY not in drip.state.data["strikes"]
    assert buffer.read_text().startswith(VIDEO)  # the feed lane gets a try
    assert len(alerts) == 1


def test_a_409_gov_id_mismatch_is_held_for_a_person(tmp_path, monkeypatch):
    drip, _ = _drip(tmp_path, monkeypatch, [MISMATCH_409])
    _leads_files(tmp_path, monkeypatch, _verdict())
    held = tmp_path / "held.csv"
    monkeypatch.setattr(yd, "LEADS_ADD_HELD_CSV", held)
    asyncio.run(drip.lane_leads(None))
    done, passed = _progress(tmp_path)
    assert done == ["https://www.youtube.com/@example"]  # not retried
    assert passed == []
    assert "us:test" in held.read_text() and "409" in held.read_text()


def test_a_page_under_another_government_is_not_done(tmp_path, monkeypatch):
    drip, _ = _drip(tmp_path, monkeypatch, [f"[OK] {VIDEO} -> /m/x"])
    _leads_files(tmp_path, monkeypatch, _verdict())
    held = tmp_path / "held.csv"
    monkeypatch.setattr(yd, "LEADS_ADD_HELD_CSV", held)
    monkeypatch.setattr(yd, "lookup_recent_page", _page_under("us:other"))
    asyncio.run(drip.lane_leads(None))
    assert _progress(tmp_path)[1] == []
    assert "us:test" in held.read_text()


def test_a_block_on_the_add_does_not_consume_the_lead(tmp_path, monkeypatch):
    blocked = f"[SKIP] resolve raised: {VIDEO} (Sign in to confirm you're not a bot)"
    drip, _ = _drip(tmp_path, monkeypatch, [blocked])
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    touched, override = asyncio.run(drip.lane_leads(None))
    assert touched and override is not None
    assert _progress(tmp_path) == ([], [])
    assert drip.current_item == LEAD_KEY  # tick() strikes it
    assert not buffer.exists()


def test_an_earlier_page_for_the_video_counts_without_a_new_add(tmp_path, monkeypatch):
    drip, calls = _drip(tmp_path, monkeypatch, [])
    _leads_files(tmp_path, monkeypatch, _verdict())
    drip.state.data["fed"][VIDEO] = f"[OK] {VIDEO} -> /m/x"
    asyncio.run(drip.lane_leads(None))
    assert calls == []
    assert _progress(tmp_path)[1] == ["us:test"]


def test_an_earlier_fail_for_the_video_is_tried_again(tmp_path, monkeypatch):
    drip, calls = _drip(tmp_path, monkeypatch, [f"[OK] {VIDEO} -> /m/x"])
    _leads_files(tmp_path, monkeypatch, _verdict())
    monkeypatch.setattr(yd, "lookup_recent_page", _page_under(None))
    drip.state.data["fed"][VIDEO] = GOV_KWARG_FAIL
    asyncio.run(drip.lane_leads(None))
    assert calls == [(VIDEO, "us:test")]
    assert _progress(tmp_path)[1] == ["us:test"]


def test_lead_add_outcome():
    ok = f"[OK] {VIDEO} -> /m/x"
    assert yd.lead_add_outcome(ok, "us:a", "us:a") == "page"
    assert yd.lead_add_outcome(ok, "us:a", None) == "page"  # row not read
    assert yd.lead_add_outcome(ok, "us:a", "us:b") == "held"
    assert yd.lead_add_outcome(f"[OK] {VIDEO} -> (no url)", "us:a", None) == "failed"
    assert yd.lead_add_outcome(MISMATCH_409, "us:test", None) == "held"
    assert yd.lead_add_outcome("[SKIP] gov_id disagreement: x", "us:a", None) == "held"
    assert yd.lead_add_outcome(RELOAD, "us:a", None) == "reload"
    assert yd.lead_add_outcome(GOV_KWARG_FAIL, "us:test", None) == "failed"
    assert yd.lead_add_outcome("[SKIP] reject-dead: gone", "us:a", None) == "failed"

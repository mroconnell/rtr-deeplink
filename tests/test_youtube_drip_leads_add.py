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
    monkeypatch.setattr(yd, "QUEUE_FILE", tmp_path / "queue.txt")

    async def empty_archive(session, **kw):
        return yd.LeadsIndex()

    async def no_page(session, slug):
        return None

    monkeypatch.setattr(yd, "fetch_leads_index", empty_archive)
    monkeypatch.setattr(yd, "lookup_recent_page", no_page)
    monkeypatch.setattr(leads, "process_row", lambda row, *a: verdict)
    return buffer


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
    drip, calls = _drip(tmp_path, monkeypatch, [f"[OK] {VIDEO} -> (no url)"])
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    assert asyncio.run(drip.lane_leads(None)) == (True, None)
    assert calls == [(VIDEO, "us:test")]
    assert drip.state.data["fed"][VIDEO].startswith("[OK]")
    assert not buffer.exists()


def test_a_lead_that_cannot_be_added_goes_to_the_buffer(tmp_path, monkeypatch):
    drip, _ = _drip(tmp_path, monkeypatch, [RELOAD])
    buffer = _leads_files(tmp_path, monkeypatch, _verdict())
    assert asyncio.run(drip.lane_leads(None)) == (True, None)
    assert VIDEO not in drip.state.data["fed"]
    assert buffer.read_text().startswith(VIDEO)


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

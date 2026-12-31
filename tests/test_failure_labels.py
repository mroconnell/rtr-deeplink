"""WO-2091: one label per failure, the wait it sets, the lane list, and the
conductor's alarm.

Reasons marked "real" are copied from the tier-3 feed log or the workers'
own literals. The meetings are synthetic."""

from datetime import date, datetime, timedelta, timezone

import pytest

import scripts.feed_tier3_auto_transcription as feed
import worker.main
from app.platforms import failure_labels as fl
from app.platforms import lanes, media_probe
from app.platforms.models import ResolvedMeeting
from archive.db import crud
from archive.utils import email as email_utils

TODAY = date(2026, 12, 31)
NOW = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "reason, label",
    [
        # real feed-log texts
        ("reject-dead: HLS master playlist returned HTTP 403 (u)", fl.TRY_LATER),
        ("resolve raised: u (HTTP 500 for u)", fl.TRY_LATER),
        ("reject-dead: HLS variant playlist returned HTTP 404 (u)", fl.VIDEO_GONE),
        (
            "reject-dead: robots.txt disallows this media path (/) and the "
            "platform publishes no length we can read: u",
            fl.ROBOTS_TXT,
        ),
        ("yt-dlp: ERROR: Sign in to confirm you're not a bot", fl.HUMAN_CHECK),
        ("ffprobe could not read a duration from the media file", fl.UNKNOWN),
        # media_probe / worker literals
        ("ffmpeg timed out after 120s", fl.TOO_SLOW),
        ("remote server returned HTTP 503 (a real error reply)", fl.TRY_LATER),
        ("ffprobe exited 1: Server returned 404 Not Found", fl.VIDEO_GONE),
        ("ffprobe exited 1: Server returned 403 Forbidden", fl.TRY_LATER),
        (
            "Media duration doesn't look like a full meeting recording.",
            fl.BAD_RECORDING,
        ),
        (media_probe._short_chunk_reason(900, 12), fl.BAD_RECORDING),
        ("", fl.UNKNOWN),
        (None, fl.UNKNOWN),
    ],
)
def test_label_of(reason, label):
    assert fl.label_of(reason) == label


def test_no_video_depends_on_the_meetings_date():
    reason = "No usable audio or video source was found."
    assert fl.label_of(reason, meeting_date="2026-12-20", today=TODAY) == fl.NOT_POSTED
    assert fl.label_of(reason, meeting_date="2026-09-01", today=TODAY) == fl.UNKNOWN
    assert fl.label_of(reason, today=TODAY) == fl.UNKNOWN  # no date: no guess


def test_a_stored_label_wins_and_is_added_once():
    text = fl.with_label("No usable audio or video source was found.")
    assert text.startswith("[Unknown] ")
    assert fl.with_label(text) == text
    assert fl.label_of("[Not posted] ffmpeg timed out") == fl.NOT_POSTED


def test_retry_waits():
    days = [fl.retry_wait(fl.TRY_LATER, n).days for n in (1, 2, 3, 4, 40)]
    assert days == [1, 3, 7, 180, 180]
    assert [fl.retry_wait(fl.NOT_POSTED, n).days for n in (1, 4, 5)] == [7, 7, 180]
    assert fl.retry_wait(fl.ROBOTS_TXT, 1).days == fl.STOP_WAIT_DAYS
    assert set(fl.RETRY_DAYS) == set(fl.DEFINITIONS)
    # Ryan's rule: a definition is about 10 words or fewer.
    assert all(len(d.split()) <= 10 for d in fl.DEFINITIONS.values())


# --- lanes ----------------------------------------------------------------


@pytest.mark.parametrize(
    "args, lane",
    [
        (("granicus", "m3u8", "https://archive-stream.granicus.com/a.m3u8"), "render"),
        (("civicclerk", None, None), "render"),
        (("champds", "champds", "https://play.champds.com/x"), "render"),
        (("escribe", "mp4", "https://example.org/notvimeo.com/a.mp4"), "render"),
        (("primegov", "youtube", "https://www.youtube.com/embed/x"), "youtube-drip"),
        (("chicago", None, "https://player.vimeo.com/video/12345"), "vimeo-drip"),
        (("viebit", None, None), "nobody"),
    ],
)
def test_lane_for(args, lane):
    assert lanes.lane_for(*args) == lane
    assert crud.render_may_fetch(*args) is (lane == "render")


def _resolved(**kw):
    return ResolvedMeeting(platform="civicplus", source_url="https://x.gov/m/1", **kw)


def test_wrong_lane_reason_carries_its_own_label():
    vimeo = _resolved(
        video_url="https://player.vimeo.com/video/12345", video_format="vimeo"
    )
    assert fl.label_of(lanes.wrong_lane_reason(vimeo)) == fl.WRONG_LANE
    viebit = _resolved(video_url="https://a.viebit.com/v", video_format="viebit")
    assert fl.label_of(lanes.wrong_lane_reason(viebit)) == fl.ROBOTS_TXT
    mp4 = _resolved(video_url="https://x.gov/a.mp4", video_format="mp4")
    assert lanes.wrong_lane_reason(mp4) is None


async def _run_worker(monkeypatch, result, *, probe=None):
    """_generate_one_candidate() with a fake resolve. Returns (outcome,
    recorded failure reasons, stored payloads, probed URLs)."""
    reasons, stored, probed = [], [], []

    class _Finder:
        async def resolve(self, url):
            return result

    async def _fail(*, meeting_page_id, requester_email, error_message):
        reasons.append(error_message)

    async def _ingest(*, payload, input_url_normalized):
        stored.append(payload)

    async def _probe(url, *, source_page_url):
        probed.append(url)
        return probe

    monkeypatch.setattr(worker.main, "get_finder", lambda platform: _Finder())
    monkeypatch.setattr(worker.main, "probe_duration", _probe)
    monkeypatch.setattr(worker.main, "AUTO_GENERATION_ATTEMPTS", 1)
    monkeypatch.setattr(worker.main.crud, "create_failed_auto_transcription_job", _fail)
    monkeypatch.setattr(worker.main.crud, "ingest_resolution", _ingest)
    out = await worker.main._generate_one_candidate(
        {
            "meeting_page_id": 1,
            "slug": "s",
            "source_url": "https://x.gov/m/1",
            "platform": "civicplus",
            "gov_id": "us:place:1",
        }
    )
    return out, reasons, stored, probed


async def test_worker_hands_a_vimeo_video_it_only_just_found_to_the_mac(monkeypatch):
    vimeo = _resolved(
        video_url="https://player.vimeo.com/video/12345", video_format="vimeo"
    )
    _out, reasons, stored, probed = await _run_worker(monkeypatch, vimeo)
    assert probed == []  # Render never asks Vimeo for the video
    assert reasons[0].startswith("[Wrong lane]")
    # The page now carries the Vimeo address, so the Vimeo lane lists it.
    assert stored[0]["video_format"] == "vimeo"
    assert stored[0]["gov_id"] == "us:place:1"


async def test_worker_records_why_the_probe_failed(monkeypatch):
    url = "https://x.gov/a.mp4"
    monkeypatch.setitem(
        media_probe._PROBE_ERRORS, url, "ffprobe exited 1: Server returned 404"
    )
    mp4 = _resolved(video_url=url, video_format="mp4")
    _out, reasons, _stored, probed = await _run_worker(monkeypatch, mp4)
    assert probed == [url]
    assert reasons == [
        "[Video gone] Found a media source but couldn't read it. "
        "(ffprobe exited 1: Server returned 404)"
    ]


async def test_worker_labels_a_recent_meeting_with_no_video(monkeypatch):
    recent = (date.today() - timedelta(days=3)).isoformat()
    _out, reasons, _s, _p = await _run_worker(monkeypatch, _resolved(date=recent))
    assert reasons[0].startswith("[Not posted] ")


def test_probe_error_drops_the_link():
    media_probe._note_probe_error("k", "ffprobe exited 1: https://x/a?token=abc: 403")
    assert media_probe.last_probe_error("k") == "ffprobe exited 1: (link) 403"


# --- retry wait -----------------------------------------------------------


def test_cooldown_follows_the_newest_failures_label():
    def resting(reason, days):
        return crud._cooldown_active(
            [("failed", NOW - timedelta(days=days), reason)], NOW
        )

    assert resting("ffmpeg timed out after 120s", 0.9)
    assert not resting("ffmpeg timed out after 120s", 1.1)
    assert resting("[Not posted] none yet", 6.9)
    assert not resting("[Not posted] none yet", 7.1)
    assert resting("[Wrong lane] on Vimeo", 179)
    assert resting("[Robots.txt] no", 400)


# --- tier-3 feed ----------------------------------------------------------


@pytest.mark.parametrize(
    "result, day, label",
    [
        (
            "[SKIP] reject-dead: HLS master playlist returned HTTP 403 (u)",
            None,
            "Try later",
        ),
        ("[SKIP] reject-dead: ffprobe could not read a duration (u)", None, "Unknown"),
        ("[SKIP] no video found on re-resolve: u", "today", "Not posted"),
        ("[SKIP] no video found on re-resolve: u", "2020-01-01", None),
        ("[SKIP] no video found on re-resolve: u", None, None),
        ("[SKIP] reject-short: 12s (u)", None, None),
        ("[SKIP] gov_id disagreement: queue line says a (u)", None, None),
        ('[FAIL] ingest failed: u ({"detail":"unknown gov_id"})', None, None),
        (
            "[FAIL] ingest failed: u (ingest failed (500): Internal Server Error)",
            None,
            "Try later",
        ),
        ("[OK] u -> /m/x", None, None),
        ("[NO-OWNER] u", None, None),
    ],
)
def test_try_again_label(result, day, label):
    day = date.today().isoformat() if day == "today" else day
    assert feed.try_again_label(result, day) == label


async def test_feed_keeps_a_brief_failure_then_gives_up(monkeypatch, tmp_path):
    line = "https://x.gov/a.mp4\t\tus:place:1\tCouncil\t2026-12-01"
    queue, log = tmp_path / "q.txt", tmp_path / "log.csv"
    queue.write_text(line + "\n")
    asked = []
    clock = {"now": NOW}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    async def _push(session, url, *a, **k):
        asked.append(clock["now"])
        return f"[SKIP] reject-dead: HLS master playlist returned HTTP 503 ({url})"

    monkeypatch.setattr(feed, "datetime", _Clock)
    monkeypatch.setattr(feed, "QUEUE_FILE", queue)
    monkeypatch.setattr(feed, "FEED_LOG_CSV", log)
    monkeypatch.setattr(feed.shutil, "which", lambda name: "/bin/true")
    monkeypatch.setattr(feed, "_push_if_has_video", _push)
    monkeypatch.setattr(feed, "_base_url", lambda: "not-a-url")

    # Every six hours, as the workflow runs, for 13 days.
    for step in range(13 * 4):
        clock["now"] = NOW + timedelta(hours=6 * step)
        await feed.main()
        if not queue.read_text():
            break
        assert queue.read_text().strip() == line  # gov_id, title, date kept

    assert [(t - NOW).days for t in asked] == [0, 1, 4, 11]
    assert queue.read_text() == ""
    last = log.read_text().splitlines()[-1]
    assert "GAVE-UP" in last and "us:place:1" in last


# --- alarm ----------------------------------------------------------------


def _failure(slug, platform, reason, hours=1):
    return {
        "slug": slug,
        "platform": platform,
        "error_message": reason,
        "label": fl.label_of(reason),
        "failed_at": datetime.now(timezone.utc) - timedelta(hours=hours),
    }


async def test_alarm_needs_three_meetings_on_one_platform(monkeypatch):
    slow = "ffmpeg timed out after 120s"
    rows = [_failure(s, "granicus", slow) for s in ("a", "b", "b", "c")]
    rows += [_failure(s, "swagit", slow) for s in ("d", "e")]
    rows += [_failure(s, "iqm2", "[Bad recording] silent") for s in ("f", "g", "h")]
    rows += [_failure(s, "escribe", slow, hours=50) for s in ("i", "j", "k")]

    async def _rows(hours):
        return rows

    monkeypatch.setattr(crud, "list_recent_transcription_failures", _rows)
    alarms = await crud.list_failure_alarms()
    assert [(a["platform"], a["label"], a["pages"]) for a in alarms] == [
        ("granicus", "Too slow", 3)
    ]
    html = email_utils._render_failure_alarms(alarms)
    assert "granicus: Too slow" in html and "Nothing is paused" in html

"""WO-2035: the Vimeo Whisper lane's limit is a gap between Vimeo turns, not
a daily cap; a failed page gets at most 3 tries (1 when its audio is
silent) and is never queued again; a government the Archive already covers
gets no Whisper job; and a Vimeo refusal backs the drip off instead of
failing the page.

The failure texts come from the real Vimeo drip log
(tests/fixtures/youtube_drip/wo2035_vimeo_audio_excerpt.log, copied
verbatim from ~/.rtr/vimeo_drip/drip.log on 2026-12-17). The pages and
gov_ids are real (Hamburg Township MI, Meriden CT, Washington NC; read from
the live Archive on 2026-12-17); the process_one() results are synthetic but
use process_one()'s own result shape. Every test runs the lane through
tick(), as WO-2026 asks: a lane called directly skips the strike handling
tick() does around it."""

import asyncio
import re
import sys
import time as real_time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import youtube_drip as yd  # noqa: E402

LOG = Path(__file__).parent / "fixtures" / "youtube_drip"
LOG = LOG / "wo2035_vimeo_audio_excerpt.log"

HAMBURG = "us:cousub:2609336100"
HAMBURG_PC = "hamburg-mi-2026-09-16-09-16-2026-planning-commission"
HAMBURG_BOT = "hamburg-mi-2026-09-15-09-15-2026-board-of-trustees-regular-meeting"
HAMBURG_ZBA = "hamburg-mi-2026-09-09-09-09-2026-zoning-board-of-appeals"
HAMBURG_COVER = "hamburg-mi-2026-09-01-09-01-2026-board-of-trustees-regular-meeting"
MERIDEN = "meriden-ct-2026-10-09-wms-audio-test"
MERIDEN_GOV = "us:place:0946450"
WASHINGTON = "washington-nc-2024-03-11-city-council-live-3-11-24"
WASHINGTON_GOV = "us:place:3771220"
LUDINGTON = "2023-09-26-september-25th-2023-ludington-city-council-meeting"

# A Vimeo turn that worked at midnight: the plain fetch got the usual 401,
# the headless render worked (3 requests with oEmbed).
WORKED = [("fetch", 200), ("player-plain", 401), ("player-headless", "ok")]
# The 04:14 and 04:20 turns: plain 401 and the headless render challenged.
CHALLENGED = [("fetch", 200), ("player-plain", 401), ("player-headless", "challenge")]


def _log_detail(slug):
    """The detail of the newest vimeo-audio FAILED line for `slug`."""
    for line in reversed(LOG.read_text(encoding="utf-8").splitlines()):
        m = re.search(r"vimeo-audio FAILED +(\S+) -- (.*)$", line)
        if m and m.group(1) == slug:
            return m.group(2).strip()
    raise AssertionError(f"no FAILED line for {slug} in the fixture")


SILENT = _log_detail(HAMBURG_PC)
FFPROBE = _log_detail(HAMBURG_ZBA)


def test_fixture_holds_the_real_texts():
    assert SILENT == "transcription produced no usable segments"
    assert SILENT.startswith(yd.VIMEO_AUDIO_SILENT_TEXT)
    assert FFPROBE == "ffprobe couldn't read the media (unreachable, or not real media)"
    # The ZBA page failed the same way on 2026-12-14 and 2026-12-17.
    lines = LOG.read_text(encoding="utf-8").splitlines()
    assert sum(HAMBURG_ZBA in ln and "FAILED" in ln for ln in lines) == 2


class _Clock:
    """Stands in for the drip module's `time`: time() is set by the test."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(real_time, name)


def _item(slug, gov):
    return {
        "slug": slug,
        "platform": "vimeo",
        "external_id": "vimeo:1",
        "source_url_normalized": "https://vimeo.com/1",
        "video_url": "https://player.vimeo.com/video/1",
        "video_format": "vimeo",
        "gov_id": gov,
    }


def _setup(tmp_path, monkeypatch, *, coverage=None, wanted=None, captions=None):
    """A Vimeo drip with a fake clock, a fake Archive coverage list and fake
    jobs. `results` (set by the test) maps slug -> list of (result, requests)
    for the Whisper jobs; `calls` lists each job started."""
    from app.platforms import vimeo
    from scripts import fetch_vimeo_transcripts as vimeo_fetch
    from scripts import transcribe_backlog_locally as tbl

    clock = _Clock(1797500000.0)
    monkeypatch.setattr(yd, "time", clock)

    class _Date(yd.date):
        @classmethod
        def today(cls):
            return yd.date.fromtimestamp(clock.now)

    monkeypatch.setattr(yd, "date", _Date)

    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=False,
        lanes=("vimeo",),
        audio_per_day=3,
        spacing=300.0,
        model_size=None,
        cpu_threads=None,
    )
    drip.jitter = 0.0
    drip._get_engine = lambda: None
    drip.vimeo_coverage_path = tmp_path / "vimeo_coverage.json"
    calls, results = [], {}
    fetches = {"coverage": 0, "captions": 0}

    async def fake_coverage(session, **kw):
        fetches["coverage"] += 1
        if coverage is None:
            raise OSError("Archive down")
        return coverage

    async def fake_wanted(session):
        return list(wanted or [])

    async def fake_captions(session, page, *, dry_run):
        fetches["captions"] += 1
        status, detail, requests = captions(page)
        for r in requests:
            vimeo._note_request(*r)
        return {"slug": page["slug"], "status": status, "detail": detail}

    async def fake_job(session, engine, page, **kw):
        calls.append(page["slug"])
        result, requests = results[page["slug"]].pop(0)
        for r in requests:
            vimeo._note_request(*r)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(yd, "fetch_covered_gov_pages", fake_coverage)
    monkeypatch.setattr(vimeo_fetch, "_get_wanted", fake_wanted)
    monkeypatch.setattr(vimeo_fetch, "process_one", fake_captions)
    monkeypatch.setattr(tbl, "process_one", fake_job)
    return drip, clock, calls, results, fetches


def _ticks(drip, clock, tmp_path, times):
    """tick() at each clock time in one event loop (the Whisper job is a
    background task); returns each tick's sleep."""

    async def go():
        sleeps = []
        for t in times:
            clock.now = t
            sleeps.append(await drip.tick(None, tmp_path / "daily.csv"))
            await asyncio.sleep(0.01)  # the fake job finishes
        return sleeps

    return asyncio.run(go())


def _ok(slug):
    return {"slug": slug, "status": "ingested", "detail": "500 segments"}


def _skip(slug, detail):
    return {"slug": slug, "status": "skipped", "detail": detail}


# ---- the 5-minute gap, with no daily cap ----------------------------------


def test_gap_is_five_minutes_from_the_previous_start(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item("a", "us:place:1"), _item("b", "us:place:2")]
    results.update({"a": [(_ok("a"), WORKED)], "b": [(_ok("b"), WORKED)]})
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + 10, t0 + 299, t0 + 300])
    assert calls == ["a", "b"]  # b only at t0 + 300
    # The idle tick at t0+10 sleeps until the gap ends, not the full 15 min.
    assert 285 <= sleeps[1] <= 290
    assert d["vimeo_audio_last_start_at"] == t0 + 300
    assert d["vimeo_audio_done"] == {"a": "ingested"}  # b is still running


def test_gap_holds_across_a_restart(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item("a", "us:place:1"), _item("b", "us:place:2")]
    results.update({"a": [(_ok("a"), WORKED)], "b": [(_ok("b"), WORKED)]})
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 5])
    assert calls == ["a"]

    # Restart: a new Drip on the same state file, 1 minute later.
    again = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=False,
        lanes=("vimeo",),
        audio_per_day=3,
        spacing=300.0,
        model_size=None,
        cpu_threads=None,
    )
    again._get_engine = lambda: None
    again.vimeo_coverage_path = tmp_path / "vimeo_coverage.json"  # cache kept
    _ticks(again, clock, tmp_path, [t0 + 60])
    assert calls == ["a"]
    assert "next Vimeo turn allowed at" in again._wait_notes["vimeo-audio"]
    _ticks(again, clock, tmp_path, [t0 + 300])
    assert calls == ["a", "b"]


def test_no_daily_cap(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    slugs = [f"p{i}" for i in range(10)]
    d["vimeo_audio_queue"] = [_item(s, f"us:place:{i}") for i, s in enumerate(slugs)]
    results.update({s: [(_ok(s), WORKED)] for s in slugs})
    assert yd.VIMEO_AUDIO_DOWNLOADS_PER_DAY is None
    assert drip.vimeo_audio_per_day is None
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0 + 300 * i for i in range(11)])
    assert calls == slugs  # the old cap was 3, then 6
    assert d["today"]["vimeo_audio_downloads"] == 10


def test_a_turn_with_more_requests_waits_longer(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item("a", "us:place:1"), _item("b", "us:place:2")]
    many = WORKED + [("fetch", 200)] * 3  # 6 requests: 600 s
    results.update({"a": [(_ok("a"), many)], "b": [(_ok("b"), WORKED)]})
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + 300, t0 + 599, t0 + 600])
    assert calls == ["a", "b"]
    assert d["vimeo_audio_last_start_at"] == t0 + 600
    assert d["today"]["vimeo_requests"] >= 6


# ---- retry limits ----------------------------------------------------------


def test_silent_audio_fails_for_good_after_one_try(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item(MERIDEN, MERIDEN_GOV)]
    d["vimeo_done"][MERIDEN] = "needs_audio"
    results[MERIDEN] = [(_skip(MERIDEN, SILENT), WORKED)]
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + 3 * 86400])
    assert calls == [MERIDEN]
    assert d["vimeo_audio_done"] == {MERIDEN: "silent"}
    assert d["vimeo_audio_queue"] == []
    assert d["vimeo_done"][MERIDEN] == "needs_audio"


def test_ffprobe_failure_gets_three_tries_one_a_day(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item(HAMBURG_ZBA, HAMBURG)]
    d["vimeo_done"][HAMBURG_ZBA] = "needs_audio"
    results[HAMBURG_ZBA] = [(_skip(HAMBURG_ZBA, FFPROBE), WORKED)] * 3
    t0 = clock.now
    day = 86400 + 60
    times = [t0, t0 + 5, t0 + 600, t0 + 3600]  # day 1: one try only
    times += [t0 + day, t0 + day + 5, t0 + 2 * day, t0 + 2 * day + 5]
    times += [t0 + 3 * day, t0 + 4 * day]
    _ticks(drip, clock, tmp_path, times)
    assert calls == [HAMBURG_ZBA] * 3
    assert d["vimeo_audio_done"] == {HAMBURG_ZBA: "failed"}
    assert d["vimeo_audio_queue"] == []
    assert d["vimeo_done"][HAMBURG_ZBA] == "needs_audio"


def test_failed_pages_are_not_queued_again_at_start(tmp_path, monkeypatch):
    # The live state on 2026-12-17: Hamburg's pages finished on the Whisper
    # path, one still in the queue, the caption lane's entries popped (the
    # WO-1997 hand-back) and its set-aside over. Before WO-2035 the
    # transcript-wanted list then sent them through the caption lane again.
    wanted = [_item(HAMBURG_PC, HAMBURG), _item(HAMBURG_BOT, HAMBURG)]
    drip, clock, calls, results, fetches = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=wanted,
        captions=lambda p: ("needs_audio", "human check", WORKED),
    )
    d = drip.state.data
    d["vimeo_audio_done"] = {HAMBURG_PC: "skipped", HAMBURG_BOT: "skipped"}
    d["vimeo_audio_queue"] = [_item(HAMBURG_PC, HAMBURG)]
    d["strikes"] = {f"vimeo|{HAMBURG_PC}": 1}
    d["deferred_until"] = {f"vimeo|{HAMBURG_PC}": clock.now - 60}
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 300, t0 + 600])
    assert calls == []
    assert fetches["captions"] == 0  # not even a caption fetch
    assert d["vimeo_audio_queue"] == []
    assert d["vimeo_done"][HAMBURG_PC] == "needs_audio"
    assert d["vimeo_done"][HAMBURG_BOT] == "needs_audio"


# ---- coverage: one page per government, none for a covered one ------------


def test_covered_and_duplicate_pages_are_not_sent_to_whisper(tmp_path, monkeypatch):
    coverage = {HAMBURG: [HAMBURG_COVER], WASHINGTON_GOV: ["washington-nc-other"]}
    drip, clock, calls, results, fetches = _setup(
        tmp_path, monkeypatch, coverage=coverage
    )
    d = drip.state.data
    d["vimeo_audio_queue"] = [
        _item(HAMBURG_PC, HAMBURG),
        _item(WASHINGTON, WASHINGTON_GOV),
        _item(MERIDEN, MERIDEN_GOV),
        _item("meriden-second", MERIDEN_GOV),
        _item(LUDINGTON, "rtr:unknown:vimeo.com"),
    ]
    results[MERIDEN] = [(_skip(MERIDEN, SILENT), WORKED)]
    results[LUDINGTON] = [(_ok(LUDINGTON), WORKED)]
    results["meriden-second"] = [(_ok("meriden-second"), WORKED)]
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 300, t0 + 600, t0 + 900])
    # Hamburg and Washington are covered by other pages; the second Meriden
    # page waits until the first has a final result; the rtr:unknown page
    # names no government, so it is neither dropped nor held.
    assert calls == [MERIDEN, LUDINGTON, "meriden-second"]
    assert d["vimeo_audio_dropped"] == {
        HAMBURG_PC: f"covered by {HAMBURG_COVER}",
        WASHINGTON: "covered by washington-nc-other",
    }
    assert d["vimeo_audio_held"] == []
    assert fetches["coverage"] == 1  # read once, then cached


def test_caption_lane_does_not_queue_a_covered_government(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(
        tmp_path,
        monkeypatch,
        coverage={HAMBURG: [HAMBURG_COVER]},
        wanted=[_item(HAMBURG_BOT, HAMBURG)],
        captions=lambda p: ("needs_audio", "human check, no captions", WORKED),
    )
    d = drip.state.data
    _ticks(drip, clock, tmp_path, [clock.now])
    assert d["vimeo_done"][HAMBURG_BOT] == "needs_audio"
    assert d["vimeo_audio_queue"] == []
    assert d["vimeo_audio_dropped"] == {HAMBURG_BOT: f"covered by {HAMBURG_COVER}"}


def test_no_download_while_the_coverage_list_cannot_be_read(tmp_path, monkeypatch):
    drip, clock, calls, results, fetches = _setup(tmp_path, monkeypatch, coverage=None)
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item(MERIDEN, MERIDEN_GOV)]
    t0 = clock.now
    _ticks(drip, clock, tmp_path, [t0, t0 + 60, t0 + 1000])
    assert calls == []
    assert fetches["coverage"] == 2  # retried after 15 minutes, not every tick
    assert "coverage list could not be read" in drip._wait_notes["vimeo-audio"]


def test_fetch_covered_gov_pages_uses_the_archives_good_transcript_rule():
    # Synthetic rows in /internal/export/pages' shape; the garbled warning
    # is Charlotte MI's real one (charlotte-mi-2026-02-25-..., 2026-12-17).
    garbled = (
        "This transcript looks garbled at the source (not a parsing bug on our"
        " end) -- treat it as approximate."
    )

    def page(slug, gov, segments=10, warnings=()):
        return {
            "slug": slug,
            "gov_id": gov,
            "versions": [
                {
                    "is_default": True,
                    "segment_count": segments,
                    "transcript_warnings": list(warnings),
                }
            ],
        }

    pages = [
        [
            page("a1", "g:a"),
            page("a2", "g:a"),
            page("a3", "g:a"),
            page("charlotte", "us:place:2614820", warnings=[garbled]),
        ],
        [page("empty", "g:b", segments=0), page("none", None)],
    ]

    class Resp:
        def __init__(self, body):
            self.body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        async def json(self):
            return self.body

    class Session:
        def __init__(self):
            self.params = []

        def get(self, url, params, headers, timeout):
            self.params.append(params)
            i = len(self.params) - 1
            return Resp({"pages": pages[i], "next_after_id": 5 if i == 0 else None})

    s = Session()
    govs = asyncio.run(yd.fetch_covered_gov_pages(s))
    assert govs == {"g:a": ["a1", "a2"]}
    assert all(p["has_transcript"] == "true" for p in s.params)
    assert [p["after_id"] for p in s.params] == [0, 5]


# ---- Vimeo refusals --------------------------------------------------------


def test_media_refusal_is_a_block_not_a_page_failure(tmp_path, monkeypatch):
    import logging

    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item("a", "us:place:1")]

    async def refused_job(session, engine, page, **kw):
        calls.append(page["slug"])
        from app.platforms import vimeo

        for r in WORKED:
            vimeo._note_request(*r)
        # the 2026-12-17 04:14 ffprobe line, on the media URL
        logging.getLogger("media_probe").warning(
            "ffprobe failed (1) for https://vod-adaptive-ak.vimeocdn.com/x.m3u8:"
            " Server returned 401 Unauthorized (authorization failed)"
        )
        return _skip(page["slug"], FFPROBE)

    from scripts import transcribe_backlog_locally as tbl

    monkeypatch.setattr(tbl, "process_one", refused_job)
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + 300])
    assert sleeps[1] == 900.0  # the ladder's first step
    assert d["vimeo_blocked_until"] == t0 + 5 + 900
    assert d["vimeo_block_level"] == 1
    assert d["today"]["vimeo_blocks"] == 1
    assert "a" not in d["vimeo_audio_done"]  # never a page failure
    assert "vimeo-audio|a" not in d.get("strikes", {})
    assert [p["slug"] for p in d["vimeo_audio_queue"]] == ["a"]
    assert calls == ["a"]  # nothing during the block
    assert "Vimeo refused" in drip._wait_notes["vimeo-audio"]


def test_headless_challenge_on_two_pages_in_a_row_is_a_block(tmp_path, monkeypatch):
    from scripts import transcribe_backlog_locally as tbl

    drip, clock, calls, results, _f = _setup(tmp_path, monkeypatch, coverage={})
    d = drip.state.data
    no_media = _skip("x", tbl.VIMEO_NO_MEDIA_URL_REASON)
    d["vimeo_audio_queue"] = [
        _item(LUDINGTON, "rtr:unknown:vimeo.com"),
        _item("gander-nl-2020-05-22-special-meeting-of-council-1", "ca:csd:1006009"),
    ]
    results[LUDINGTON] = [(no_media, CHALLENGED)]
    results["gander-nl-2020-05-22-special-meeting-of-council-1"] = [
        (no_media, CHALLENGED)
    ]
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + 5, t0 + 300, t0 + 305])
    assert len(calls) == 2
    # The first challenge: not the page's fault, no strike, no block yet.
    assert d["vimeo_headless_challenge_streak"] == 2
    assert sleeps[1] < 900
    # The second in a row: a Vimeo block.
    assert sleeps[3] == 900.0
    assert d["vimeo_block_level"] == 1
    assert d["vimeo_audio_done"] == {}
    assert not any(k.startswith("vimeo-audio|") for k in d.get("strikes", {}))
    assert len(d["vimeo_audio_queue"]) == 2


def test_caption_lane_429_still_climbs_the_ladder(tmp_path, monkeypatch):
    drip, clock, calls, results, _f = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=[_item("p", "us:place:1")],
        captions=lambda p: (
            "blocked",
            "player page returned a challenge (HTTP 429)",
            [("player-plain", 429)],
        ),
    )
    d = drip.state.data
    t0 = clock.now
    sleeps = _ticks(drip, clock, tmp_path, [t0, t0 + 900, t0 + 2700])
    assert sleeps == [900.0, 1800.0, 3600.0]
    assert d["vimeo_block_level"] == 3


def test_a_headless_render_that_works_resets_the_challenge_streak(
    tmp_path, monkeypatch
):
    drip, clock, calls, results, _f = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=[_item("p", "us:place:1"), _item("q", "us:place:2")],
        captions=lambda p: ("ingested", "captions", WORKED),
    )
    d = drip.state.data
    d["vimeo_headless_challenge_streak"] = 1
    _ticks(drip, clock, tmp_path, [clock.now])
    assert d["vimeo_headless_challenge_streak"] == 0
    assert d["vimeo_block_level"] == 0


# ---- the run loop's wait ---------------------------------------------------


def test_sleep_wakes_when_the_vimeo_job_ends_and_runs_only_that_lane(
    tmp_path, monkeypatch
):
    drip, clock, calls, results, fetches = _setup(
        tmp_path,
        monkeypatch,
        coverage={},
        wanted=[_item("w", "us:place:9")],
        captions=lambda p: ("ingested", "captions", WORKED),
    )
    d = drip.state.data
    d["vimeo_audio_queue"] = [_item("a", "us:place:1"), _item("b", "us:place:2")]
    d["vimeo_done"]["w"] = "ingested"  # the caption lane has nothing

    async def slow_ok(session, engine, page, **kw):
        calls.append(page["slug"])
        await asyncio.sleep(0.05)
        return _ok(page["slug"])

    from scripts import transcribe_backlog_locally as tbl

    monkeypatch.setattr(tbl, "process_one", slow_ok)

    async def go():
        t0 = clock.now
        await drip.tick(None, tmp_path / "daily.csv")  # starts a
        clock.now = t0 + 400  # the gap has passed by the time a ends
        await drip.sleep(900)  # returns when a's job ends, not after 900 s
        assert drip._turn_due_at is not None
        before = fetches["captions"]
        await drip.tick(None, tmp_path / "daily.csv")  # Whisper lane only
        assert fetches["captions"] == before
        return t0

    asyncio.run(go())
    assert calls == ["a", "b"]
    assert d["vimeo_audio_done"]["a"] == "ingested"

"""WO-2028: one extra try for resting pages that have a video Render can
fetch (archive/db/crud.py's list_second_chance_candidates(), and
worker/main.py's _second_chance_pass()).

The DB tests run against the shared SQLite fixture (tests/conftest.py).
They insert TranscriptionJob rows with hand-set timestamps and move
crud.SECOND_CHANCE_CUTOFF relative to "now", so they do not depend on the
date the suite runs. The page payloads reuse the Granicus/Vimeo shapes
other tests in this suite already ingest; the hosts are placeholders.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import worker.main
from archive.db import crud
from archive.db.engine import async_session
from archive.db.models import MeetingPage, TranscriptionJob

NOW = datetime.now(timezone.utc)


def _page(tag: str, **over) -> dict:
    payload = {
        "platform": "granicus",
        "source_url": f"https://example.granicus.com/player/clip/wo2028-{tag}",
        "external_id": f"granicus:wo2028-{tag}",
        "title": "T",
        "date": "2026-01-01",
        "jurisdiction": "City of Test",
        "video_url": f"https://archive-stream.example.com/{tag}.mp4",
        "video_format": "mp4",
        "segments": [],
        "agenda_items": [],
        "transcript_language": None,
        "transcript_warnings": [],
    }
    payload.update(over)
    return payload


async def _ingest(payload: dict) -> int:
    await crud.ingest_resolution(payload, payload["source_url"])
    slug = (await crud.lookup_page_for_url(payload["source_url"]))["slug"]
    async with async_session() as session:
        return (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()


async def _job(page_id: int, status: str, created: datetime, updated: datetime):
    async with async_session() as session:
        session.add(
            TranscriptionJob(
                meeting_page_id=page_id,
                requester_email="auto@example.com",
                status=status,
                media_url="",
                media_kind="video",
                probed_duration_seconds=0,
                chunk_size_seconds=1,
                total_chunks=1,
                error_message="Found a media source but couldn't read it.",
                priority=crud.PRIORITY_LOW,
                created_at=created,
                updated_at=updated,
            )
        )
        await session.commit()


async def _candidate_ids() -> set:
    return {
        c["meeting_page_id"]
        for c in await crud.list_second_chance_candidates(limit=10_000)
    }


# --- pure rules -----------------------------------------------------------


def test_media_ok_rejects_drip_mac_and_forbidden_hosts():
    ok = crud._second_chance_media_ok
    assert ok("granicus", "m3u8", "https://archive-stream.granicus.com/a.m3u8")
    assert ok("direct_file", None, "https://cdn.example.org/a.mp4")
    assert not ok("granicus", "m3u8", None)
    assert not ok("civicclerk", "youtube", "https://www.youtube.com/embed/x")
    assert not ok("vimeo", "vimeo", "https://player.vimeo.com/video/1")
    assert not ok("viebit", None, "https://acpl.viebit.com/embed/vod?v=1")
    assert not ok("unknown", "", "https://delano.viebit.com/embed/vod?v=1")
    assert not ok("hyland", "pdf", "https://example.org/a.pdf")


def test_due_needs_newest_failed_all_jobs_before_cutoff_and_resting(monkeypatch):
    monkeypatch.setattr(crud, "SECOND_CHANCE_CUTOFF", NOW + timedelta(days=1))
    old = NOW - timedelta(days=3)
    recent = NOW - timedelta(hours=2)
    due = crud._second_chance_due
    assert due([("failed", recent, old)], NOW)
    # newest job completed: a finished try is an answer, not a failure
    assert not due([("completed", recent, old)], NOW)
    # out of cooldown already: the ordinary search takes it
    assert not due([("failed", NOW - timedelta(days=40), old)], NOW)
    # a job made on/after the cutoff is the extra try itself: cap reached
    after = NOW + timedelta(days=2)
    assert not due([("failed", after, after), ("failed", recent, old)], NOW)
    assert not due([], NOW)


# --- DB -------------------------------------------------------------------


async def test_lists_resting_failed_page_with_video(monkeypatch):
    monkeypatch.setattr(crud, "SECOND_CHANCE_CUTOFF", NOW + timedelta(days=1))
    pid = await _ingest(_page("due"))
    await _job(pid, "failed", NOW - timedelta(days=5), NOW - timedelta(hours=1))
    assert pid in await _candidate_ids()
    cand = next(
        c
        for c in await crud.list_second_chance_candidates(10_000)
        if c["meeting_page_id"] == pid
    )
    assert set(cand) == {
        "meeting_page_id",
        "slug",
        "source_url",
        "platform",
        "gov_id",
        "video_url",
    }


async def test_page_that_already_had_its_extra_try_is_not_listed(monkeypatch):
    cutoff = NOW - timedelta(days=1)
    monkeypatch.setattr(crud, "SECOND_CHANCE_CUTOFF", cutoff)
    pid = await _ingest(_page("used"))
    await _job(pid, "failed", NOW - timedelta(days=5), NOW - timedelta(days=4))
    # the extra try, made after the cutoff, failed too: rests for good
    await _job(pid, "failed", NOW - timedelta(hours=3), NOW - timedelta(hours=2))
    assert pid not in await _candidate_ids()


async def test_skips_no_video_vimeo_and_completed(monkeypatch):
    monkeypatch.setattr(crud, "SECOND_CHANCE_CUTOFF", NOW + timedelta(days=1))
    no_video = await _ingest(_page("novideo", video_url=None, video_format=None))
    vimeo = await _ingest(
        _page(
            "vimeo",
            video_url="https://player.vimeo.com/video/123",
            video_format="vimeo",
        )
    )
    completed = await _ingest(_page("completed"))
    for pid in (no_video, vimeo):
        await _job(pid, "failed", NOW - timedelta(days=5), NOW - timedelta(hours=1))
    await _job(
        completed, "completed", NOW - timedelta(days=5), NOW - timedelta(hours=1)
    )
    ids = await _candidate_ids()
    assert not ids & {no_video, vimeo, completed}


async def test_page_never_tried_is_not_listed(monkeypatch):
    """No job history means it is not resting -- the ordinary search owns it."""
    monkeypatch.setattr(crud, "SECOND_CHANCE_CUTOFF", NOW + timedelta(days=1))
    pid = await _ingest(_page("fresh"))
    assert pid not in await _candidate_ids()


# --- worker ---------------------------------------------------------------


def _enable(monkeypatch, backlog=(), second=()):
    monkeypatch.setattr(worker.main, "BULK_TOPUP_ENABLED", True)
    monkeypatch.setattr(
        worker.main, "AUTO_TRANSCRIPTION_REQUESTER_EMAIL", "auto@example.com"
    )

    async def _backlog(limit, **kw):
        return list(backlog)

    async def _second(limit):
        return list(second)[:limit]

    monkeypatch.setattr(
        worker.main.crud, "list_transcription_backlog_candidates", _backlog
    )
    monkeypatch.setattr(worker.main.crud, "list_second_chance_candidates", _second)


def _cand(i):
    return {
        "meeting_page_id": i,
        "slug": f"rest-{i}",
        "source_url": f"https://example.com/{i}",
        "platform": "granicus",
        "video_url": f"https://example.com/{i}.mp4",
        "gov_id": None,
    }


async def test_second_chance_fills_only_leftover_slots(monkeypatch):
    monkeypatch.setattr(worker.main, "BULK_TOPUP_JOB_LIMIT", 3)
    backlog = [
        {
            "meeting_page_id": 100,
            "slug": "main-100",
            "source_url_normalized": "https://example.com/100",
            "platform": "granicus",
            "video_url": None,
            "video_format": "m3u8",
            "gov_id": None,
        }
    ]
    _enable(monkeypatch, backlog=backlog, second=[_cand(i) for i in range(5)])
    tried = []

    async def _generate(candidate):
        tried.append(candidate["slug"])
        return worker.main._RESULT_CREATED

    monkeypatch.setattr(worker.main, "_generate_one_candidate", _generate)
    assert await worker.main.maybe_generate_batch_auto_jobs() == 3
    assert tried == ["main-100", "rest-0", "rest-1"]


async def test_second_chance_records_a_job_when_gate_makes_none(monkeypatch):
    """An ingest or an unhandled error makes no job, so the pass records
    one: otherwise the page would be offered again every pass."""
    _enable(monkeypatch, second=[_cand(1), _cand(2), _cand(3)])
    results = iter([worker.main._RESULT_INGESTED, None, worker.main._RESULT_FAILED])

    async def _generate(candidate):
        r = next(results)
        if r is None:
            raise RuntimeError("boom")
        return r

    recorded = []

    async def _record(*, meeting_page_id, requester_email, error_message):
        recorded.append((meeting_page_id, error_message))
        return {}

    monkeypatch.setattr(worker.main, "_generate_one_candidate", _generate)
    monkeypatch.setattr(
        worker.main.crud, "create_failed_auto_transcription_job", _record
    )
    assert await worker.main.maybe_generate_batch_auto_jobs() == 0
    assert [r[0] for r in recorded] == [1, 2]
    assert "boom" in recorded[1][1]


async def test_second_chance_not_reached_when_main_pass_is_capped(monkeypatch):
    backlog = [
        {
            "meeting_page_id": 100,
            "slug": "main-100",
            "source_url_normalized": "https://example.com/100",
            "platform": "granicus",
            "video_url": None,
            "video_format": "m3u8",
            "gov_id": None,
        }
    ]
    _enable(monkeypatch, backlog=backlog, second=[_cand(1)])
    tried = []

    async def _generate(candidate):
        tried.append(candidate["slug"])
        return worker.main._RESULT_CAPPED

    monkeypatch.setattr(worker.main, "_generate_one_candidate", _generate)
    assert await worker.main.maybe_generate_batch_auto_jobs() == 0
    assert tried == ["main-100"]


# --- WO-2041: every worker pick path skips media Render can never read ----
#
# Synthetic pages, same payload shape as _page() above. The hosts are the
# real embed hosts each platform uses (player.vimeo.com, *.viebit.com,
# youtube.com/embed); nothing is fetched.

_UNREADABLE = {
    "vimeo": {
        "platform": "vimeo",
        "video_url": "https://player.vimeo.com/video/2041",
        "video_format": "vimeo",
    },
    "viebit": {
        "platform": "viebit",
        "video_url": "https://delano.viebit.com/embed/vod?v=2041",
        "video_format": "viebit",
    },
    "youtube": {
        "platform": "primegov",
        "video_url": "https://www.youtube.com/embed/wo2041",
        "video_format": "youtube",
    },
}


def test_render_may_fetch_rules():
    ok = crud.render_may_fetch
    assert ok("granicus", "m3u8", "https://archive-stream.granicus.com/a.m3u8")
    # no stored video: the re-resolve may still find a file
    assert ok("escribe", None, None)
    # a PDF page may later gain a video; only the extra try skips it
    assert ok("hyland", "pdf", "https://example.org/a.pdf")
    for kind in _UNREADABLE.values():
        assert not ok(kind["platform"], kind["video_format"], kind["video_url"])
    # the embed alone is enough, whatever the platform/format say
    assert not ok("legistar", "mp4", "https://youtu.be/x")
    assert not ok("unknown", "", "https://acpl.viebit.com/embed/vod?v=1")


async def _ingest_unreadable() -> dict:
    return {
        name: await _ingest(_page(f"wo2041-{name}", **over))
        for name, over in _UNREADABLE.items()
    }


async def test_backlog_list_drops_unreadable_only_when_asked():
    ids = await _ingest_unreadable()
    readable = await _ingest(_page("wo2041-readable"))
    for_worker = {
        c["meeting_page_id"]
        for c in await crud.list_transcription_backlog_candidates(
            render_fetchable_only=True
        )
    }
    assert readable in for_worker
    assert not for_worker & set(ids.values())
    # the drip lanes and the local script still see every one of them
    default = {
        c["meeting_page_id"] for c in await crud.list_transcription_backlog_candidates()
    }
    assert set(ids.values()) | {readable} <= default


async def test_ordinary_finder_skips_what_render_may_not_fetch(monkeypatch):
    """Wiring test: with the helper turning down every page but one, the
    finder must return that one. The helper's own rules are covered by
    test_render_may_fetch_rules()."""
    await _ingest_unreadable()
    readable_url = "https://archive-stream.example.com/wo2041-only.mp4"
    readable = await _ingest(_page("wo2041-only", video_url=readable_url))
    real = crud.render_may_fetch
    seen = []

    def _only_mine(platform, video_format, video_url):
        seen.append(video_url)
        return video_url == readable_url and real(platform, video_format, video_url)

    monkeypatch.setattr(crud, "render_may_fetch", _only_mine)
    cand = await crud.find_auto_transcription_candidate()
    assert cand is not None and cand["meeting_page_id"] == readable
    assert all(u != readable_url for u in seen[:-1])


async def test_batch_topup_asks_for_fetchable_pool_and_skips_unreadable(
    monkeypatch,
):
    rows = [
        {
            "meeting_page_id": i,
            "slug": name,
            "source_url_normalized": f"https://example.com/{name}",
            "gov_id": None,
            **over,
        }
        for i, (name, over) in enumerate(_UNREADABLE.items())
    ]
    rows.append(
        {
            "meeting_page_id": 99,
            "slug": "readable",
            "source_url_normalized": "https://example.com/readable",
            "platform": "granicus",
            "video_url": "https://archive-stream.example.com/r.mp4",
            "video_format": "mp4",
            "gov_id": None,
        }
    )
    monkeypatch.setattr(worker.main, "BULK_TOPUP_ENABLED", True)
    monkeypatch.setattr(
        worker.main, "AUTO_TRANSCRIPTION_REQUESTER_EMAIL", "auto@example.com"
    )
    asked = {}

    async def _backlog(limit, **kw):
        asked.update(kw)
        return rows

    async def _second(limit):
        return []

    monkeypatch.setattr(
        worker.main.crud, "list_transcription_backlog_candidates", _backlog
    )
    monkeypatch.setattr(worker.main.crud, "list_second_chance_candidates", _second)
    tried = []

    async def _generate(candidate):
        tried.append(candidate["slug"])
        return worker.main._RESULT_CREATED

    monkeypatch.setattr(worker.main, "_generate_one_candidate", _generate)
    await worker.main.maybe_generate_batch_auto_jobs()
    assert asked.get("render_fetchable_only") is True
    assert tried == ["readable"]


async def test_second_chance_still_skips_unreadable(monkeypatch):
    monkeypatch.setattr(crud, "SECOND_CHANCE_CUTOFF", NOW + timedelta(days=1))
    ids = await _ingest_unreadable()
    for pid in ids.values():
        await _job(pid, "failed", NOW - timedelta(days=5), NOW - timedelta(hours=1))
    assert not await _candidate_ids() & set(ids.values())

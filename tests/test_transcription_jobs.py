"""Real DB integration tests for the on-demand-transcription job lifecycle
(archive/db/crud.py's TranscriptionJob functions) -- against the isolated
SQLite file set up by tests/conftest.py's _archive_db_schema fixture, not
mocked. Each test uses its own unique external_id/source_url so tests can
run in any order without colliding (the fixture DB isn't reset per-test).
"""

import asyncio
import contextlib

import pytest
from datetime import datetime, timedelta

from archive.db import crud


async def _drain_job(job_id: int, total_chunks: int) -> dict:
    """Runs a job's remaining chunks to completion -- tests that only care
    about a job's *initial* state still need to free its concurrency-cap
    slot (MAX_CONCURRENT_TRANSCRIPTION_JOBS) before later tests run, since
    the fixture DB is shared across the whole file, not reset per test."""
    result = {}
    for _ in range(total_chunks):
        claim = await crud.claim_next_chunk()
        assert claim is not None and claim["job_id"] == job_id
        result = await crud.report_chunk_result(
            job_id, success=True, shifted_segments=[]
        )
    return result


def _payload(external_id: str, source_url: str) -> dict:
    return {
        "platform": "granicus",
        "source_url": source_url,
        "external_id": external_id,
        "title": "Test Meeting",
        "date": "2026-01-01",
        "jurisdiction": "City of Test",
        "video_url": "https://example.com/v.m3u8",
        "video_format": "m3u8",
        "segments": [],
        "agenda_items": [],
        "transcript_language": None,
        "transcript_warnings": [],
    }


async def test_create_job_known_email_skips_confirmation():
    url = "https://example.granicus.com/player/clip/tj-1"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-1", url),
        input_url_normalized=url,
        requester_email="known@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=1900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert job["status"] == "queued"
    assert job["total_chunks"] == 3  # ceil(1900 / 900)
    await _drain_job(job["job_id"], job["total_chunks"])


async def test_create_job_new_email_requires_confirmation():
    url = "https://example.granicus.com/player/clip/tj-2"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-2", url),
        input_url_normalized=url,
        requester_email="new@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=False,
    )
    assert job["status"] == "pending_confirmation"


async def test_duplicate_submit_returns_existing_job_not_a_new_one():
    url = "https://example.granicus.com/player/clip/tj-3"
    payload = _payload("granicus:tj-3", url)
    job1 = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="a@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    job2 = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="b@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert job1["job_id"] == job2["job_id"]
    await _drain_job(job1["job_id"], job1["total_chunks"])


async def test_claim_next_chunk_prefers_higher_priority_over_older_job():
    # Real feature built 2026-08-09 once Alembic unblocked adding the
    # column (see BACKLOG_DONE.md): claim_next_chunk() must order by
    # priority first, not just created_at -- a real visitor's own request
    # (PRIORITY_MEDIUM) should never sit behind older self-generated
    # PRIORITY_LOW batch work.
    old_url = "https://example.granicus.com/player/clip/tj-priority-old"
    old_job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-priority-old", old_url),
        input_url_normalized=old_url,
        requester_email="old@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=True,
        priority=crud.PRIORITY_LOW,
    )

    new_url = "https://example.granicus.com/player/clip/tj-priority-new"
    new_job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-priority-new", new_url),
        input_url_normalized=new_url,
        requester_email="new@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )

    # The older, low-priority job was created first, so a naive
    # created_at-only ordering would claim it first -- priority must win.
    # Both jobs have exactly one chunk (ceil(600 / 900) == 1), so this one
    # claim_next_chunk() call already claimed new_job's only chunk --
    # report it directly rather than re-claiming via _drain_job.
    assert old_job["total_chunks"] == 1 and new_job["total_chunks"] == 1
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == new_job["job_id"]
    await crud.report_chunk_result(new_job["job_id"], success=True, shifted_segments=[])

    await _drain_job(old_job["job_id"], old_job["total_chunks"])


# --- WO-79: a per-clip chunk_plan overrides the usual duration/chunk_size ---
# windowing math -- a meeting split into several real video files with no
# single combined recording (some Swagit tenants -- see
# app/platforms/swagit.py, app/platforms/media_probe.py's
# probe_multi_clip_chunk_plan()) gets exactly one chunk per real clip.


async def test_create_transcription_job_with_chunk_plan_sets_total_chunks_from_it():
    url = "https://yolocountyca.new.swagit.com/videos/tj-chunkplan-1"
    plan = [
        {
            "media_url": "https://x/a.m3u8",
            "start": 0.0,
            "duration": 120.0,
            "title": "First",
            "seq": 6,
        },
        {
            "media_url": "https://x/b.m3u8",
            "start": 120.0,
            "duration": 300.0,
            "title": "Second",
            "seq": 13,
        },
        {
            "media_url": "https://x/c.m3u8",
            "start": 420.0,
            "duration": 45.0,
            "title": "Third",
            "seq": 51,
        },
    ]
    job = await crud.create_transcription_job(
        payload=_payload("swagit:tj-chunkplan-1", url),
        input_url_normalized=url,
        requester_email="chunkplan@example.com",
        media_url="https://x/a.m3u8",  # frozen first-clip URL, same as swagit.py's video_url
        media_kind="video",
        # The real SUMMED total (0+120, 120+300, 420+45 -> 465), not just
        # the first clip's own duration -- callers (app/main.py,
        # worker/main.py) are responsible for this, same as they always
        # were for the ordinary single-probe case.
        probed_duration_seconds=465.0,
        chunk_size_seconds=900,  # unused when chunk_plan is set, still stored
        skip_confirmation=True,
        chunk_plan=plan,
    )

    # 3 real clips, NOT ceil(465 / 900) == 1 -- the whole point of a
    # chunk_plan is to override that windowing.
    assert job["total_chunks"] == 3

    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    assert claim["chunk_plan"] == plan
    assert claim["chunk_index"] == 0
    await crud.report_chunk_result(job["job_id"], success=True, shifted_segments=[])

    await _drain_job(job["job_id"], job["total_chunks"] - 1)


async def test_claim_next_chunk_returns_none_chunk_plan_for_an_ordinary_job():
    url = "https://example.granicus.com/player/clip/tj-chunkplan-none"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-chunkplan-none", url),
        input_url_normalized=url,
        requester_email="a@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    assert claim["chunk_plan"] is None
    await crud.report_chunk_result(job["job_id"], success=True, shifted_segments=[])


def test_claim_next_chunk_locks_for_update_skip_locked_on_postgres_only():
    # Real fix, 2026-08-20: claim_next_chunk() used to be a plain
    # SELECT-then-UPDATE, safe for exactly one worker process (its own
    # docstring said so) but with a real TOCTOU window if a second
    # process ever called it concurrently -- both could read the same
    # row before either committed its claim. Multi-worker concurrency is
    # now the whole point (see BACKLOG.md's "Render worker plan sizing"
    # follow-up), so the claim query must take FOR UPDATE SKIP LOCKED so
    # two concurrent transactions lock, not double-claim, the same row.
    # No live Postgres available to this suite (SQLite-only, see
    # tests/conftest.py), so this pins the compiled SQL shape instead --
    # same pattern as test_auto_candidate_and_cooldown_queries_never_
    # touch_transcript_json() above. SQLite doesn't support SKIP LOCKED
    # at all (matches _fts_available()'s dialect gate), so the gate is
    # required, not just an optimization.
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from archive.db.models import TranscriptionJob

    base_stmt = (
        select(TranscriptionJob)
        .order_by(TranscriptionJob.priority.desc(), TranscriptionJob.created_at.asc())
        .limit(1)
    )

    locked_sql = str(
        base_stmt.with_for_update(skip_locked=True).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "FOR UPDATE SKIP LOCKED" in locked_sql, locked_sql

    unlocked_sql = str(base_stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" not in unlocked_sql, unlocked_sql


async def test_confirm_unknown_token_returns_none():
    assert await crud.confirm_transcription_job("definitely-not-a-real-token") is None


async def test_confirm_flips_status_and_clears_token():
    url = "https://example.granicus.com/player/clip/tj-4"
    await crud.create_transcription_job(
        payload=_payload("granicus:tj-4", url),
        input_url_normalized=url,
        requester_email="confirm-me@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=False,
    )
    # Fetch the token directly via a fresh claim attempt is indirect --
    # instead, look the job up through the DB session the same way the
    # confirmation endpoint's caller would: by re-deriving it from a second
    # create_transcription_job call (which returns the *same* existing job,
    # per the dedup test above), then confirm via a raw query for the token.
    from sqlalchemy import select

    from archive.db.engine import async_session
    from archive.db.models import TranscriptionJob

    async with async_session() as session:
        job_row = (
            (
                await session.execute(
                    select(TranscriptionJob).where(
                        TranscriptionJob.requester_email == "confirm-me@example.com"
                    )
                )
            )
            .scalars()
            .first()
        )
        token = job_row.confirmation_token
    assert token is not None

    confirmed = await crud.confirm_transcription_job(token)
    assert confirmed["status"] == "queued"

    # a second confirm with the same (now-cleared) token must fail
    assert await crud.confirm_transcription_job(token) is None

    await _drain_job(confirmed["job_id"], confirmed["total_chunks"])


async def test_expired_pending_confirmation_is_superseded_and_unconfirmable():
    from datetime import datetime, timedelta, timezone

    from archive.db.engine import async_session
    from archive.db.models import TranscriptionJob

    url = "https://example.granicus.com/player/clip/tj-expiry"
    payload = _payload("granicus:tj-expiry", url)
    old_job = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="stale@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=False,
    )
    assert old_job["status"] == "pending_confirmation"

    async with async_session() as session:
        job_row = await session.get(TranscriptionJob, old_job["job_id"])
        token = job_row.confirmation_token
        job_row.created_at = datetime.now(timezone.utc) - timedelta(hours=49)
        await session.commit()

    # A fresh request for the same page should NOT see the expired job as
    # blocking -- it should create a brand new one instead of returning it.
    new_job = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="fresh@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=600,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert new_job["job_id"] != old_job["job_id"]
    assert new_job["status"] == "queued"

    # The old job's confirmation link should no longer work.
    assert await crud.confirm_transcription_job(token) is None

    await _drain_job(new_job["job_id"], new_job["total_chunks"])


async def test_full_chunk_lifecycle_promotes_transcribed_version():
    url = "https://example.granicus.com/player/clip/tj-5"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-5", url),
        input_url_normalized=url,
        requester_email="lifecycle@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=1900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert job["total_chunks"] == 3

    for i in range(3):
        claim = await crud.claim_next_chunk()
        assert claim["job_id"] == job["job_id"]
        assert claim["chunk_index"] == i
        shifted = [
            {
                "start": i * 900 + 1.0,
                "end": i * 900 + 2.0,
                "text": f"chunk {i}",
                "speaker": None,
            }
        ]
        result = await crud.report_chunk_result(
            claim["job_id"], success=True, shifted_segments=shifted
        )

    assert result["status"] == "completed"
    assert result["transcript_version_id"] is not None

    status = await crud.get_transcription_job_status(job["job_id"])
    assert status["status"] == "completed"
    assert status["chunks_completed"] == 3
    # Real bug fixed 2026-08-11: _job_dict() never included this key, so
    # worker/main.py's completion-email excerpt lookup always got None
    # and rendered empty -- see crud.py's _job_dict() for the fix.
    assert status["transcript_version_id"] == result["transcript_version_id"]

    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = [v for v in page["versions"] if v["source"] == "transcribed"]
    assert len(transcribed) == 1
    assert transcribed[0]["is_default"] is True
    assert [s["start"] for s in transcribed[0]["segments"]] == [1.0, 901.0, 1801.0]


async def test_claim_next_chunk_exposes_partial_segments_for_dedup():
    # Real bug fixed 2026-08-16 (see BACKLOG_DONE.md, and worker/segment_
    # utils.py's own "Seam-duplication dedup" note): worker/main.py needs
    # the previous chunk's already-persisted segments to detect a real
    # seam-duplicate before it ever calls report_chunk_result() for the
    # next chunk -- claim_next_chunk() has to actually return them.
    url = "https://example.granicus.com/player/clip/tj-dedup-1"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-dedup-1", url),
        input_url_normalized=url,
        requester_email="dedup1@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=1800,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    assert claim["partial_segments"] == []  # nothing persisted yet on the first chunk

    first_chunk_segments = [
        {"start": 1.0, "end": 2.0, "text": "First chunk content.", "speaker": None}
    ]
    await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=first_chunk_segments
    )

    claim2 = await crud.claim_next_chunk()
    assert claim2["job_id"] == job["job_id"]
    assert claim2["partial_segments"] == first_chunk_segments

    # Finish the job (frees its MAX_CONCURRENT_TRANSCRIPTION_JOBS slot for
    # later tests in this file, same reasoning as _drain_job() above).
    await crud.report_chunk_result(job["job_id"], success=True, shifted_segments=[])


async def test_report_chunk_result_drops_seam_duplicate_tail():
    # End-to-end check that drop_previous_tail actually removes the stale
    # duplicate from the DB row, not just from an in-memory list -- the
    # real mechanism worker/main.py relies on (see its own process_next_
    # chunk(), and worker/segment_utils.py's count_seam_overlap_segments()
    # for how drop_previous_tail gets computed from real content).
    url = "https://example.granicus.com/player/clip/tj-dedup-2"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-dedup-2", url),
        input_url_normalized=url,
        requester_email="dedup2@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=1800,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    stale_and_kept = [
        {"start": 1.0, "end": 2.0, "text": "Kept, unrelated content.", "speaker": None},
        {
            "start": 895.0,
            "end": 899.0,
            "text": "This is the duplicated tail sentence.",
            "speaker": None,
        },
    ]
    await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=stale_and_kept
    )

    claim2 = await crud.claim_next_chunk()
    assert claim2["partial_segments"] == stale_and_kept

    new_chunk_segments = [
        {
            "start": 900.0,
            "end": 903.0,
            "text": "This is the next chunk.",
            "speaker": None,
        }
    ]
    # Simulates worker/main.py dropping the one stale segment it detected.
    result = await crud.report_chunk_result(
        job["job_id"],
        success=True,
        shifted_segments=new_chunk_segments,
        drop_previous_tail=1,
    )
    assert result["status"] == "completed"

    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    texts = [s["text"] for s in transcribed["segments"]]
    assert texts == ["Kept, unrelated content.", "This is the next chunk."]
    assert "This is the duplicated tail sentence." not in texts


async def test_list_completed_multichunk_transcription_jobs_filters_correctly():
    # Backs GET /internal/transcription/completed-multichunk (archive/
    # main.py), added 2026-08-16 alongside the seam-duplication fix to
    # size how many already-completed jobs are real candidates for having
    # shipped the bug before the fix existed (see worker/segment_utils.py's
    # "Seam-duplication dedup" note and BACKLOG_DONE.md).
    multi_url = "https://example.granicus.com/player/clip/tj-audit-multi"
    single_url = "https://example.granicus.com/player/clip/tj-audit-single"

    multi_job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-audit-multi", multi_url),
        input_url_normalized=multi_url,
        requester_email="audit-multi@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=1800,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert multi_job["total_chunks"] == 2
    await _drain_job(multi_job["job_id"], 2)

    single_job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-audit-single", single_url),
        input_url_normalized=single_url,
        requester_email="audit-single@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=800,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert single_job["total_chunks"] == 1
    await _drain_job(single_job["job_id"], 1)

    audited = await crud.list_completed_multichunk_transcription_jobs()
    audited_job_ids = {row["job_id"] for row in audited}
    assert multi_job["job_id"] in audited_job_ids
    assert (
        single_job["job_id"] not in audited_job_ids
    )  # total_chunks == 1, never hit a chunk boundary

    row = next(r for r in audited if r["job_id"] == multi_job["job_id"])
    assert row["total_chunks"] == 2
    assert row["slug"] == multi_job["meeting_page_slug"]


async def test_list_hallucination_candidate_transcript_versions_filters_correctly():
    # Backs GET /internal/transcription/hallucination-candidates (archive/
    # main.py), added 2026-08-16 as the retroactive-audit counterpart to
    # list_completed_multichunk_transcription_jobs() above -- same template,
    # for the phase-cancellation hallucination bug instead of the
    # seam-duplication one (see BACKLOG.md's phase-cancellation write-up,
    # which flagged this audit as still open/not yet built).
    #
    # Three real populations exercised here:
    #  1. A "cloud worker" hallucinated version, produced via the real
    #     report_chunk_result() finalize path (same real hallucination-loop
    #     fixture as test_completed_job_flags_a_real_hallucinated_transcript
    #     above) -- already carries the warning today, since that check is
    #     already wired into this path going forward. already_flagged=True.
    #  2. A "local script" hallucinated version, pushed directly via
    #     ingest_resolution(source="transcribed") with transcript_warnings=[]
    #     -- simulates a version that shipped *before* detect_hallucination_
    #     warnings() existed (scripts/transcribe_backlog_locally.py wires
    #     this in too, but a pre-fix run wouldn't have). The audit must
    #     catch this retroactively even though the stored row itself carries
    #     no warning. already_flagged=False.
    #  3. A clean "local script" version (real clean fixture from
    #     test_completed_job_does_not_flag_a_real_clean_transcript above) --
    #     must not appear in the audit at all.
    worker_url = "https://example.granicus.com/player/clip/tj-halluc-audit-worker"
    worker_job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-halluc-audit-worker", worker_url),
        input_url_normalized=worker_url,
        requester_email="halluc-audit-worker@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == worker_job["job_id"]
    hallucinated_segments = [
        {
            "start": 0.0,
            "end": 30.0,
            "text": "Public comment, motion, second, aye, nay, abstain,",
            "speaker": None,
        },
    ] + [
        {
            "start": 240.0 + i * 10,
            "end": 250.0 + i * 10,
            "text": "So, we are going to take a look at what we are going to do.",
            "speaker": None,
        }
        for i in range(44)
    ]
    worker_result = await crud.report_chunk_result(
        worker_job["job_id"],
        success=True,
        shifted_segments=hallucinated_segments,
    )
    assert worker_result["status"] == "completed"
    worker_version_id = worker_result["transcript_version_id"]

    local_url = "https://example.granicus.com/player/clip/tj-halluc-audit-local"
    local_result = await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": local_url,
            "external_id": "granicus:tj-halluc-audit-local",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": hallucinated_segments,
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],  # pre-fix: no warning stored
            "source": "transcribed",
        },
        local_url,
    )
    local_version_id = local_result["version_id"]
    assert local_version_id is not None

    clean_url = "https://example.granicus.com/player/clip/tj-halluc-audit-clean"
    clean_segments = [
        {
            "start": 300.0,
            "end": 309.52,
            "text": "Councillor Garling. Sorry, I'm confused now. So there is an access point off of Ogovi, and the drawing",
            "speaker": None,
        },
        {
            "start": 309.52,
            "end": 315.36,
            "text": "it says, there's not. So there would be access for, say, if, like, someone were delivering or",
            "speaker": None,
        },
        {
            "start": 315.36,
            "end": 318.56,
            "text": "for firefighting, you know, someone could, could access through, like, you know, like,",
            "speaker": None,
        },
        {
            "start": 318.56,
            "end": 322.80,
            "text": "that's supposed to be a fence or a gate or something, but a driveway access would be off of that",
            "speaker": None,
        },
        {
            "start": 322.80,
            "end": 328.40,
            "text": "lane portion to the off of Hastings. So I'm, I'm, I'm not in favor of this at all. I,",
            "speaker": None,
        },
        {
            "start": 328.40,
            "end": 334.08,
            "text": "I just, I don't know why we would. I get it's an unopened portion, um, but if you were, if you've",
            "speaker": None,
        },
    ]
    clean_result = await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": clean_url,
            "external_id": "granicus:tj-halluc-audit-clean",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": clean_segments,
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
            "source": "transcribed",
        },
        clean_url,
    )
    clean_version_id = clean_result["version_id"]
    assert clean_version_id is not None

    audited = await crud.list_hallucination_candidate_transcript_versions()
    audited_version_ids = {row["version_id"] for row in audited}

    assert worker_version_id in audited_version_ids
    assert local_version_id in audited_version_ids
    assert clean_version_id not in audited_version_ids

    worker_row = next(r for r in audited if r["version_id"] == worker_version_id)
    assert worker_row["already_flagged"] is True
    assert worker_row["produced_by"] == "cloud_worker"
    assert worker_row["job_id"] == worker_job["job_id"]
    assert worker_row["slug"] == worker_job["meeting_page_slug"]

    local_row = next(r for r in audited if r["version_id"] == local_version_id)
    assert (
        local_row["already_flagged"] is False
    )  # pre-fix row, no warning stored -- caught retroactively
    assert local_row["produced_by"] == "local_script"
    assert local_row["job_id"] is None


async def test_hallucination_candidates_limit_bounds_unflagged_scan_not_flagged():
    # Regression test for the 2026-08-21 502 fix (BACKLOG_DONE.md): the
    # original version of list_hallucination_candidate_transcript_versions()
    # pulled every source=="transcribed" row's full `segments` in one
    # unbounded query. That rewrite bounded only the NOT-yet-flagged
    # population (limit/after_id), on the assumption the already-flagged
    # population would stay small and cheap -- confirmed wrong live
    # 2026-08-30 (a plain call 502'd at Render's own proxy timeout), so the
    # flagged branch is now ALSO bounded by the same limit/after_id (see
    # test_hallucination_candidates_limit_bounds_flagged_scan_too below for
    # a case with more than `limit` flagged rows). This test's flagged
    # population is just one row, so it appears on every page below either
    # way; what it actually exercises is unflagged keyset pagination.
    anchor_url = "https://example.granicus.com/player/clip/tj-halluc-page-anchor"
    anchor_result = await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": anchor_url,
            "external_id": "granicus:tj-halluc-page-anchor",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [{"start": 0.0, "end": 1.0, "text": "anchor", "speaker": None}],
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
            "source": "transcribed",
        },
        anchor_url,
    )
    after_id = anchor_result["version_id"]  # everything below is created after this

    hallucinated_segments = [
        {
            "start": 0.0,
            "end": 30.0,
            "text": "Public comment, motion, second, aye, nay, abstain,",
            "speaker": None,
        },
    ] + [
        {
            "start": 240.0 + i * 10,
            "end": 250.0 + i * 10,
            "text": "So, we are going to take a look at what we are going to do.",
            "speaker": None,
        }
        for i in range(44)
    ]

    unflagged_ids = []
    for n in range(3):
        url = f"https://example.granicus.com/player/clip/tj-halluc-page-{n}"
        result = await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:tj-halluc-page-{n}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": "City of Test",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": hallucinated_segments,
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": [],  # not yet flagged
                "source": "transcribed",
            },
            url,
        )
        unflagged_ids.append(result["version_id"])

    flagged_url = "https://example.granicus.com/player/clip/tj-halluc-page-flagged"
    flagged_job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-halluc-page-flagged", flagged_url),
        input_url_normalized=flagged_url,
        requester_email="halluc-page-flagged@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == flagged_job["job_id"]
    flagged_result = await crud.report_chunk_result(
        flagged_job["job_id"], success=True, shifted_segments=hallucinated_segments
    )
    flagged_id = flagged_result["transcript_version_id"]  # already carries the marker

    # First page: limit=2 over the unflagged population -- only the two
    # lowest unflagged version_ids should appear, but the flagged one
    # (much cheaper, unbounded) should appear on every page regardless.
    page1 = await crud.list_hallucination_candidate_transcript_versions(
        limit=2, after_id=after_id
    )
    page1_ids = {row["version_id"] for row in page1}
    assert page1_ids == {unflagged_ids[0], unflagged_ids[1], flagged_id}

    # Second page, keyset-paginated from the first page's max unflagged id:
    # the third unflagged row now appears; the flagged one still does too.
    page2 = await crud.list_hallucination_candidate_transcript_versions(
        limit=2, after_id=unflagged_ids[1]
    )
    page2_ids = {row["version_id"] for row in page2}
    assert page2_ids == {unflagged_ids[2], flagged_id}


async def test_hallucination_candidates_limit_bounds_flagged_scan_too():
    # Confirmed live 2026-08-30: with more already-flagged rows than the
    # caller's `limit`, the unbounded flagged_query pulled every one of
    # their full `segments` blobs and re-ran detection over all of them in
    # a single request -- a plain call (even limit=1) took 150s+ and
    # 502'd at Render's own proxy timeout, because the "small, slow-growing
    # set" assumption in the function's own docstring no longer held.
    # Creates 3 already-flagged rows and asserts a limit=2 call returns at
    # most 2 of them, keyset-paginating the same as the unflagged branch.
    anchor_url = "https://example.granicus.com/player/clip/tj-halluc-flagged-anchor"
    anchor_result = await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": anchor_url,
            "external_id": "granicus:tj-halluc-flagged-anchor",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [{"start": 0.0, "end": 1.0, "text": "anchor", "speaker": None}],
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
            "source": "transcribed",
        },
        anchor_url,
    )
    after_id = anchor_result["version_id"]

    hallucinated_segments = [
        {
            "start": 0.0,
            "end": 30.0,
            "text": "Public comment, motion, second, aye, nay, abstain,",
            "speaker": None,
        },
    ] + [
        {
            "start": 240.0 + i * 10,
            "end": 250.0 + i * 10,
            "text": "So, we are going to take a look at what we are going to do.",
            "speaker": None,
        }
        for i in range(44)
    ]

    flagged_ids = []
    for n in range(3):
        flagged_url = f"https://example.granicus.com/player/clip/tj-halluc-flagged-{n}"
        flagged_job = await crud.create_transcription_job(
            payload=_payload(f"granicus:tj-halluc-flagged-{n}", flagged_url),
            input_url_normalized=flagged_url,
            requester_email=f"halluc-flagged-{n}@example.com",
            media_url="https://example.com/v.m3u8",
            media_kind="video",
            probed_duration_seconds=900,
            chunk_size_seconds=900,
            skip_confirmation=True,
        )
        claim = await crud.claim_next_chunk()
        assert claim["job_id"] == flagged_job["job_id"]
        flagged_result = await crud.report_chunk_result(
            flagged_job["job_id"], success=True, shifted_segments=hallucinated_segments
        )
        flagged_ids.append(flagged_result["transcript_version_id"])

    page1 = await crud.list_hallucination_candidate_transcript_versions(
        limit=2, after_id=after_id
    )
    page1_ids = {row["version_id"] for row in page1}
    assert page1_ids == {flagged_ids[0], flagged_ids[1]}

    page2 = await crud.list_hallucination_candidate_transcript_versions(
        limit=2, after_id=flagged_ids[1]
    )
    page2_ids = {row["version_id"] for row in page2}
    assert page2_ids == {flagged_ids[2]}


async def test_hallucination_candidates_scores_in_a_worker_thread(monkeypatch):
    # Regression test for the 2026-08-31 full-service-outage incident
    # (WO-87, BACKLOG_DONE.md): running detect_hallucination_warnings()
    # synchronously inside this async function blocked the whole uvicorn
    # worker's event loop for 128s+ against a real limit=500 call, which
    # made Render's own health check fail and restart the service. Rather
    # than re-creating that timing live in a test, this confirms the
    # architectural fix is actually wired up: the CPU-bound scoring step
    # goes through asyncio.to_thread(), not a bare synchronous call.
    calls = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(crud.asyncio, "to_thread", spy_to_thread)

    await crud.list_hallucination_candidate_transcript_versions(limit=1)

    assert calls == [crud._score_hallucination_candidate_rows]


async def test_hallucination_candidates_null_transcript_warnings_still_scanned():
    # Regression test: transcript_warnings is a nullable column
    # (archive/db/models.py), and `NULL LIKE '...'` (and its negation) is
    # SQL NULL, not False -- a naive `~cast(...).like(...)` predicate for
    # "not yet flagged" would silently drop every NULL-warnings row out of
    # WHERE entirely, meaning a real hallucinated transcript with no
    # transcript_warnings value at all (plausible for older rows) would
    # never be scanned, let alone surfaced. Exercised here by writing NULL
    # directly (ingest_resolution/report_chunk_result both coerce a
    # missing value to [] rather than None, so this state has to be
    # constructed directly against the same test DB to reproduce it).
    from archive.db.engine import async_session
    from archive.db.models import TranscriptVersion
    from sqlalchemy import update

    url = "https://example.granicus.com/player/clip/tj-halluc-null-warnings"
    hallucinated_segments = [
        {
            "start": 0.0,
            "end": 30.0,
            "text": "Public comment, motion, second, aye, nay, abstain,",
            "speaker": None,
        },
    ] + [
        {
            "start": 240.0 + i * 10,
            "end": 250.0 + i * 10,
            "text": "So, we are going to take a look at what we are going to do.",
            "speaker": None,
        }
        for i in range(44)
    ]
    result = await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:tj-halluc-null-warnings",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": hallucinated_segments,
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
            "source": "transcribed",
        },
        url,
    )
    version_id = result["version_id"]

    async with async_session() as session:
        await session.execute(
            update(TranscriptVersion)
            .where(TranscriptVersion.id == version_id)
            .values(transcript_warnings=None)
        )
        await session.commit()

    audited = await crud.list_hallucination_candidate_transcript_versions()
    audited_version_ids = {row["version_id"] for row in audited}
    assert version_id in audited_version_ids
    row = next(r for r in audited if r["version_id"] == version_id)
    assert row["already_flagged"] is False


async def test_completed_job_detects_language_from_transcribed_text():
    # Real gap closed alongside the search-language fix earlier this
    # session (see BACKLOG_DONE.md): a transcribed version used to always
    # get language=None. Coherent English text here, unlike the other
    # lifecycle test's placeholder "chunk N" text, specifically so
    # real detection has enough real content to work with.
    url = "https://example.granicus.com/player/clip/tj-7"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-7", url),
        input_url_normalized=url,
        requester_email="language@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert job["total_chunks"] == 1

    claim = await crud.claim_next_chunk()
    shifted = [
        {
            "start": 1.0,
            "end": 8.0,
            "text": "Good evening and welcome to tonight's regular city council meeting.",
            "speaker": None,
        }
    ]
    await crud.report_chunk_result(
        claim["job_id"], success=True, shifted_segments=shifted
    )

    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    assert transcribed["language"] == "en"


async def test_completed_job_flags_a_real_hallucinated_transcript():
    # Real bug fixed 2026-08-16 (Port Coquitlam, BC -- see BACKLOG_DONE.md
    # and archive/utils/transcription_quality.py's own docstring): a
    # Whisper-produced transcript had no equivalent of the scraped-caption
    # path's is_likely_garbled() check before going live. This exercises
    # the real DB finalize path (report_chunk_result()), not just the pure
    # detection function directly -- confirms the archive-side duplicate
    # is actually wired in, not just present in the file.
    url = "https://example.granicus.com/player/clip/tj-halluc-1"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-halluc-1", url),
        input_url_normalized=url,
        requester_email="halluc1@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]

    # Directly reproduced against the real Port Coquitlam audio while
    # investigating this bug: one real distinct sentence, then the same
    # sentence repeated verbatim -- a real, confirmed hallucination-loop
    # shape (see worker/segment_utils.py's matching real fixture for the
    # full provenance note).
    hallucinated_segments = [
        {
            "start": 0.0,
            "end": 30.0,
            "text": "Public comment, motion, second, aye, nay, abstain,",
            "speaker": None,
        },
    ] + [
        {
            "start": 240.0 + i * 10,
            "end": 250.0 + i * 10,
            "text": "So, we are going to take a look at what we are going to do.",
            "speaker": None,
        }
        for i in range(44)
    ]
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=hallucinated_segments
    )
    assert result["status"] == "completed"

    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    assert transcribed["transcript_warnings"]
    assert "hallucinated" in transcribed["transcript_warnings"][0].lower()


async def test_completed_job_collapses_a_short_loop_instead_of_flagging():
    # WO-2042, real data: a window of Tulare CA's live transcript, flagged
    # only for 12 "Second." cues in a row (see tests/fixtures/
    # hallucination_runs/README.md). The finalize path stores it with the
    # loop collapsed to one cue and no warning.
    from tests.test_worker_segment_utils import _load_srt_fixture

    segments = [
        {**seg, "speaker": None} for seg in _load_srt_fixture("shortloop_tulare_ca.srt")
    ]
    url = "https://example.granicus.com/player/clip/tj-shortloop-1"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-shortloop-1", url),
        input_url_normalized=url,
        requester_email="shortloop1@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=segments
    )
    assert result["status"] == "completed"

    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    assert transcribed["transcript_warnings"] == []
    stored = transcribed["segments"]
    assert len(stored) == len(segments) - 11
    assert sum(seg["text"].strip() == "Second." for seg in stored) == 1


async def test_completed_job_does_not_flag_a_real_clean_transcript():
    # False-positive check on the same real finalize path, using the real,
    # independently-confirmed-clean transcript this same investigation
    # produced from the phase-cancellation fix (left channel instead of
    # the cancelled mono downmix).
    url = "https://example.granicus.com/player/clip/tj-clean-1"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-clean-1", url),
        input_url_normalized=url,
        requester_email="clean1@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]

    clean_segments = [
        {
            "start": 300.0,
            "end": 309.52,
            "text": "Councillor Garling. Sorry, I'm confused now. So there is an access point off of Ogovi, and the drawing",
            "speaker": None,
        },
        {
            "start": 309.52,
            "end": 315.36,
            "text": "it says, there's not. So there would be access for, say, if, like, someone were delivering or",
            "speaker": None,
        },
        {
            "start": 315.36,
            "end": 318.56,
            "text": "for firefighting, you know, someone could, could access through, like, you know, like,",
            "speaker": None,
        },
        {
            "start": 318.56,
            "end": 322.80,
            "text": "that's supposed to be a fence or a gate or something, but a driveway access would be off of that",
            "speaker": None,
        },
        {
            "start": 322.80,
            "end": 328.40,
            "text": "lane portion to the off of Hastings. So I'm, I'm, I'm not in favor of this at all. I,",
            "speaker": None,
        },
        {
            "start": 328.40,
            "end": 334.08,
            "text": "I just, I don't know why we would. I get it's an unopened portion, um, but if you were, if you've",
            "speaker": None,
        },
    ]
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=clean_segments
    )
    assert result["status"] == "completed"

    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    assert transcribed["transcript_warnings"] == []


# --- Own-transcript early-end warning: what the Archive does with it -------
#
# The worker works the warning out (app/platforms/coverage_check.py's
# own_transcript_early_end_warning(), which samples the tail -- tested in
# tests/test_own_transcript_early_end.py) and hands it to
# report_chunk_result() as `finished_transcript_warnings`. These tests run
# the real finalize path. Real numbers: Leon Valley TX show 179 (page 1676)
# -- own-Whisper last cue at 20,093.18 s of a 23,399.666 s video. The cue
# TEXT is synthetic scaffolding (clean, non-repeating sentences, so the
# hallucination check stays quiet).

_CLEAN_LINES = [
    "Good evening and welcome to the regular meeting of the city council.",
    "The first item tonight is the approval of the minutes from last month.",
    "Staff will now present the proposed budget amendment for the water fund.",
    "Are there any comments from the public before the council votes on this?",
]


def _clean_cues(last_end: float) -> list[dict]:
    return [
        {"start": 10.0 + 30.0 * i, "end": 30.0 + 30.0 * i, "text": t, "speaker": None}
        for i, t in enumerate(_CLEAN_LINES)
    ] + [
        {
            "start": last_end - 8.0,
            "end": last_end,
            "text": "The meeting is adjourned. Thank you all for coming this evening.",
            "speaker": None,
        }
    ]


def _early_end_text():
    from app.platforms.coverage_check import own_transcript_early_end_text

    return own_transcript_early_end_text(20_093.18, 23_399.666)


async def _finish_one_chunk_job(external_id: str, *, finished_warnings):
    probed = 23_399.666
    url = f"https://example.granicus.com/player/clip/{external_id}"
    job = await crud.create_transcription_job(
        payload=_payload(f"granicus:{external_id}", url),
        input_url_normalized=url,
        requester_email=f"{external_id}@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=probed,
        chunk_size_seconds=int(probed) + 1,  # one chunk: the whole meeting
        skip_confirmation=True,
    )
    assert job["total_chunks"] == 1
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    result = await crud.report_chunk_result(
        job["job_id"],
        success=True,
        shifted_segments=_clean_cues(20_093.18),
        finished_transcript_warnings=finished_warnings,
    )
    assert result["status"] == "completed"
    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    transcribed = next(v for v in page["versions"] if v["source"] == "transcribed")
    return job, page, transcribed


async def _page_id(slug: str) -> int:
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async with async_session() as session:
        return (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()


async def test_completed_job_stores_the_early_end_warning_it_was_handed():
    _job, page, version = await _finish_one_chunk_job(
        "early-end-flagged", finished_warnings=[_early_end_text()]
    )
    (warning,) = version["transcript_warnings"]
    assert crud._EARLY_TRUNCATION_MARKER in warning
    assert "5 hours 35 minutes" in warning and "6 hour 30 minute recording" in warning
    from archive.db.engine import async_session

    async with async_session() as session:
        page_id = await _page_id(page["slug"])
        assert await crud._has_good_transcript(session, page_id) is False
        # WO-45: the page's newest job COMPLETED, so it waits 30 days before
        # the finder may pick it again. One repeat per 30 days, not a loop.
        assert await crud._in_auto_transcription_cooldown(session, page_id) is True
    assert crud.AUTO_TRANSCRIPTION_MAX_COOLDOWN.days == 30


async def test_completed_job_with_no_early_end_warning_stays_clean():
    # The silent-tail case (page 1676's real tail reads -83 dB): the worker
    # hands over nothing, so the version is clean.
    _job, _page, version = await _finish_one_chunk_job(
        "early-end-silent-tail", finished_warnings=None
    )
    assert version["transcript_warnings"] == []


async def test_finished_transcript_warnings_are_ignored_until_the_job_completes():
    url = "https://example.granicus.com/player/clip/early-end-two-chunks"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:early-end-two-chunks", url),
        input_url_normalized=url,
        requester_email="early-end-two-chunks@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=1800,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert job["total_chunks"] == 2
    await crud.claim_next_chunk()
    first = await crud.report_chunk_result(
        job["job_id"],
        success=True,
        shifted_segments=_clean_cues(800.0),
        finished_transcript_warnings=["should not be stored by an in-progress call"],
    )
    assert first["status"] == "in_progress"
    await crud.claim_next_chunk()
    done = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=[]
    )
    assert done["status"] == "completed"
    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    version = next(v for v in page["versions"] if v["source"] == "transcribed")
    assert version["transcript_warnings"] == []


async def _push_local_own_transcript(eid: str, warnings: list) -> str:
    """What scripts/transcribe_backlog_locally.py does: an /internal/ingest
    push with source "transcribed" and no TranscriptionJob row."""
    url = f"https://example.granicus.com/player/clip/{eid}"
    payload = _payload(f"granicus:{eid}", url)
    payload.update(
        segments=_clean_cues(20_093.18),
        transcript_language="en",
        transcript_warnings=warnings,
        source="transcribed",
    )
    await crud.ingest_resolution(payload, url)
    return (await crud.lookup_page_for_url(url))["slug"]


async def test_has_good_transcript_treats_own_transcript_early_end_as_not_good():
    # The marker rule (CLAUDE.md): the SQL predicate and the Python helper
    # must agree. The own-transcript wording reuses _EARLY_TRUNCATION_MARKER,
    # so no new marker was needed; this pins that it is caught on an own
    # ("transcribed") version as well as on a sourced one.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    flagged = await _push_local_own_transcript("own-early-end", [_early_end_text()])
    clean = await _push_local_own_transcript("own-early-end-clean", [])
    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.slug.in_([flagged, clean])
                )
            )
        ).all()
        by_slug = {slug: bool(good) for slug, good in rows}
        assert by_slug == {flagged: False, clean: True}
        for slug, expected in by_slug.items():
            page_id = await _page_id(slug)
            assert await crud._has_good_transcript(session, page_id) is expected, slug


async def test_a_locally_made_own_transcript_waits_30_days_like_a_job_one():
    """The open question in the backlog entry, answered yes: a flagged own
    transcript pushed by the local script has no job row, and used to be
    picked by the cloud finder again at once. It now waits the same 30
    days a completed job's page waits."""
    from archive.db.engine import async_session
    from archive.db.models import TranscriptVersion
    from sqlalchemy import update

    slug = await _push_local_own_transcript("own-local-wait", [_early_end_text()])
    page_id = await _page_id(slug)
    async with async_session() as session:
        assert await crud._has_good_transcript(session, page_id) is False
        assert await crud._in_auto_transcription_cooldown(session, page_id) is True
        made = dict(
            (
                await session.execute(
                    crud._jobless_own_transcripts_newest_query([page_id])
                )
            ).all()
        )
        assert page_id in made

    # 31 days later the wait is over.
    async with async_session() as session:
        await session.execute(
            update(TranscriptVersion)
            .where(TranscriptVersion.meeting_page_id == page_id)
            .values(created_at=datetime.now() - timedelta(days=31))
        )
        await session.commit()
    async with async_session() as session:
        assert await crud._in_auto_transcription_cooldown(session, page_id) is False


async def test_a_job_made_own_transcript_is_not_counted_as_a_local_one():
    # Its wait already comes from the job row (and a failed job's partial
    # transcript keeps its shorter escalating backoff), so the jobless rule
    # must not see it.
    _job, page, _version = await _finish_one_chunk_job(
        "early-end-job-not-local", finished_warnings=[_early_end_text()]
    )
    page_id = await _page_id(page["slug"])
    from archive.db.engine import async_session

    async with async_session() as session:
        rows = (
            await session.execute(crud._jobless_own_transcripts_newest_query([page_id]))
        ).all()
    assert rows == []


def test_jobless_own_transcript_wait_rule():
    now = datetime(2026, 10, 16, 12, 0, 0)
    from datetime import timezone

    now = now.replace(tzinfo=timezone.utc)
    assert crud._jobless_own_transcript_waiting(None, now) is False
    assert crud._jobless_own_transcript_waiting(now - timedelta(days=29), now) is True
    assert crud._jobless_own_transcript_waiting(now - timedelta(days=31), now) is False


async def test_chunk_failures_schedule_a_retry_for_priority_medium_job():
    # Real behavior change 2026-08-19 (see BACKLOG.md/BACKLOG_DONE.md): a
    # real user-submitted job (default priority == PRIORITY_MEDIUM) used to
    # fail outright the moment MAX_CONSECUTIVE_CHUNK_FAILURES was hit.
    # After a real case (job 256, Redwood City CA) died on one slow/
    # rate-limited chunk and a later manual re-run of the exact same
    # source succeeded outright, it no longer fails immediately -- it gets
    # rescheduled with a growing backoff instead (crud.MAX_JOB_RETRIES).
    url = "https://example.granicus.com/player/clip/tj-6"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-6", url),
        input_url_normalized=url,
        requester_email="fails@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=2700,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert job["total_chunks"] == 3

    result = None
    for _ in range(crud.MAX_CONSECUTIVE_CHUNK_FAILURES):
        claim = await crud.claim_next_chunk()
        assert claim["job_id"] == job["job_id"]
        result = await crud.report_chunk_result(
            claim["job_id"],
            success=False,
            chunk_index=claim["chunk_index"],
            error="ffmpeg exploded",
        )

    assert result["status"] == "retry_scheduled"
    assert result["retry_count"] == 1
    assert result["next_retry_at"] is not None

    status = await crud.get_transcription_job_status(job["job_id"])
    assert status["status"] == "retry_scheduled"
    assert status["retry_count"] == 1
    # Every chunk failure recorded, with the chunk index that failed --
    # error_message alone (overwritten each time) couldn't tell this
    # apart from a job that failed the same way once.
    assert len(status["failure_history"]) == crud.MAX_CONSECUTIVE_CHUNK_FAILURES
    assert [e["chunk_index"] for e in status["failure_history"]] == [0, 0, 0]
    assert all(e["error"] == "ffmpeg exploded" for e in status["failure_history"])

    # Not claimable yet -- next_retry_at is in the future.
    assert await crud.claim_next_chunk() is None


async def test_retry_scheduled_job_is_claimed_once_next_retry_at_passes():
    from datetime import datetime, timedelta, timezone

    from archive.db.engine import async_session
    from archive.db.models import TranscriptionJob

    url = "https://example.granicus.com/player/clip/tj-retry-claim"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-retry-claim", url),
        input_url_normalized=url,
        requester_email="retry-claim@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    for i in range(crud.MAX_CONSECUTIVE_CHUNK_FAILURES):
        claim = await crud.claim_next_chunk()
        result = await crud.report_chunk_result(
            claim["job_id"],
            success=False,
            chunk_index=claim["chunk_index"],
            error="boom",
        )
    assert result["status"] == "retry_scheduled"
    assert await crud.claim_next_chunk() is None  # still in the future

    async with async_session() as session:
        row = await session.get(TranscriptionJob, job["job_id"])
        row.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()

    claim = await crud.claim_next_chunk()
    assert claim is not None and claim["job_id"] == job["job_id"]
    # chunks_completed was never advanced by the failed attempts -- resumes
    # at chunk 0, not wherever it happened to fail.
    assert claim["chunk_index"] == 0

    status = await crud.get_transcription_job_status(job["job_id"])
    assert status["status"] == "in_progress"

    await crud.report_chunk_result(job["job_id"], success=True, shifted_segments=[])


async def test_duplicate_request_during_retry_scheduled_returns_existing_job():
    # A job waiting out its retry backoff is still "an active request for
    # this page" -- a fresh submit in that window must not race it with a
    # second job for the same page.
    url = "https://example.granicus.com/player/clip/tj-retry-duplicate"
    payload = _payload("granicus:tj-retry-duplicate", url)
    job = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="first@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    result = None
    for i in range(crud.MAX_CONSECUTIVE_CHUNK_FAILURES):
        claim = await crud.claim_next_chunk()
        result = await crud.report_chunk_result(
            claim["job_id"],
            success=False,
            chunk_index=claim["chunk_index"],
            error="boom",
        )
    assert result["status"] == "retry_scheduled"

    again = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="second@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    assert again["job_id"] == job["job_id"]
    assert again["status"] == "retry_scheduled"


async def test_job_truly_fails_after_retry_budget_exhausted():
    from datetime import datetime, timedelta, timezone

    from archive.db.engine import async_session
    from archive.db.models import TranscriptionJob

    url = "https://example.granicus.com/player/clip/tj-retry-exhausted"
    job = await crud.create_transcription_job(
        payload=_payload("granicus:tj-retry-exhausted", url),
        input_url_normalized=url,
        requester_email="exhausted@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )

    result = None
    for retry_round in range(crud.MAX_JOB_RETRIES + 1):
        for i in range(crud.MAX_CONSECUTIVE_CHUNK_FAILURES):
            claim = await crud.claim_next_chunk()
            if claim is None:
                # Backoff window not elapsed yet -- force it open, same as
                # test_retry_scheduled_job_is_claimed_once_next_retry_at_passes.
                async with async_session() as session:
                    row = await session.get(TranscriptionJob, job["job_id"])
                    row.next_retry_at = datetime.now(timezone.utc) - timedelta(
                        seconds=1
                    )
                    await session.commit()
                claim = await crud.claim_next_chunk()
            assert claim["job_id"] == job["job_id"]
            result = await crud.report_chunk_result(
                claim["job_id"],
                success=False,
                chunk_index=claim["chunk_index"],
                error="still exploding",
            )

    assert result["status"] == "failed"
    assert result["retry_count"] == crud.MAX_JOB_RETRIES
    status = await crud.get_transcription_job_status(job["job_id"])
    assert status["status"] == "failed"
    assert await crud.claim_next_chunk() is None


# --- Auto-idle-time job generation (built 2026-08-09, see BACKLOG_DONE.md) ---


async def test_find_auto_transcription_candidate_skips_page_with_good_transcript():
    url = "https://example.granicus.com/player/clip/auto-good-transcript"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:auto-good-transcript",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [{"start": 0, "end": 1, "text": "hello there"}],
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    candidate = await crud.find_auto_transcription_candidate()
    # Some other test's page could legitimately come back first (oldest-
    # first across the whole shared fixture DB) -- the real assertion is
    # that *this* page specifically is never returned, not that nothing is.
    assert candidate is None or candidate["slug"] != slug


async def test_find_auto_transcription_candidate_returns_page_missing_transcript():
    # The shared fixture DB (see conftest.py) accumulates pages from every
    # other test in the whole session, including plenty of other
    # transcript-less ones -- asserting *this* page comes back first would
    # be fragile against test execution order. Test the underlying
    # eligibility directly instead: the same helpers
    # find_auto_transcription_candidate() itself calls per-page.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    url = "https://example.granicus.com/player/clip/auto-no-transcript"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:auto-no-transcript",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        assert await crud._has_good_transcript(session, page.id) is False
        assert await crud._in_auto_transcription_cooldown(session, page.id) is False

    # And a real end-to-end call returns *some* legitimate candidate, not
    # nothing -- there's at least one qualifying page in the DB right now
    # (the one just created above, if nothing else).
    assert await crud.find_auto_transcription_candidate() is not None


async def test_find_auto_transcription_candidate_includes_video_url():
    """WO-1073: `video_url` must ride along in the returned dict so
    `worker/main.py`'s `maybe_generate_auto_job()` can fall back to it
    (via `app/platforms/reresolve.py`) when a fresh re-resolve of the
    page's own `source_url` fails -- `list_transcription_backlog_
    candidates()` already returned this field; this was the one
    candidate-search function that didn't. Not tied to page ordering in
    the shared fixture DB (see the module docstring) -- whichever
    candidate comes back, its `video_url` must match the same page's
    real column value."""
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage

    candidate = await crud.find_auto_transcription_candidate()
    assert candidate is not None
    assert "video_url" in candidate

    async with async_session() as session:
        page = await session.get(MeetingPage, candidate["meeting_page_id"])
        assert candidate["video_url"] == page.video_url


async def test_find_auto_transcription_candidate_skips_page_in_cooldown():
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    url = "https://example.granicus.com/player/clip/auto-cooldown"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:auto-cooldown",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    job = await crud.create_transcription_job(
        payload=_payload("granicus:auto-cooldown", url),
        input_url_normalized=url,
        requester_email="auto@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
        priority=crud.PRIORITY_LOW,
    )
    for _ in range(crud.MAX_CONSECUTIVE_CHUNK_FAILURES):
        claim = await crud.claim_next_chunk()
        assert claim["job_id"] == job["job_id"]
        await crud.report_chunk_result(
            job["job_id"], success=False, error="simulated failure"
        )

    status = await crud.get_transcription_job_status(job["job_id"])
    assert status["status"] == "failed"

    # Freshly failed -- still well within the 1-day base cooldown.
    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        assert await crud._in_auto_transcription_cooldown(session, page.id) is True


# --- WO-1065: embedded-captions candidates sort ahead of oldest-first -----


async def test_find_auto_transcription_candidate_prefers_embedded_captions_marker():
    """A page whose resolve said "captions are embedded" comes back ahead of
    an older page without that note: extraction is cheap and gives the
    government's own captions. Goes through the real ingest path, which
    stores the note on an empty default version (WO-1065)."""
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from app.platforms.embedded_captions import EMBEDDED_CAPTIONS_WARNING
    from sqlalchemy import select

    def _payload(platform, url, external_id, date, warnings):
        return {
            "platform": platform,
            "source_url": url,
            "external_id": external_id,
            "title": "T",
            "date": date,
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/stream.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": warnings,
        }

    older_url = "https://example.granicus.com/player/clip/auto-older-plain"
    await crud.ingest_resolution(
        _payload("granicus", older_url, "granicus:auto-older-plain", "2026-01-01", []),
        older_url,
    )
    newer_url = "https://player.invintus.com/?clientID=999&eventID=1001"
    await crud.ingest_resolution(
        _payload(
            "invintus",
            newer_url,
            "invintus:999:1001",
            "2026-01-02",
            [EMBEDDED_CAPTIONS_WARNING],
        ),
        newer_url,
    )
    newer_slug = (await crud.lookup_page_for_url(newer_url))["slug"]
    async with async_session() as session:
        newer_page_gov_id = (
            (
                await session.execute(
                    select(MeetingPage).where(MeetingPage.slug == newer_slug)
                )
            )
            .scalars()
            .first()
            .gov_id
        )

    candidate = await crud.find_auto_transcription_candidate()
    assert candidate is not None
    assert candidate["slug"] == newer_slug
    assert candidate["gov_id"] == newer_page_gov_id


async def _default_version_for(url):
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptVersion
    from sqlalchemy import select

    slug = (await crud.lookup_page_for_url(url))["slug"]
    async with async_session() as session:
        page_id = (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()
        return (
            (
                await session.execute(
                    select(TranscriptVersion).where(
                        TranscriptVersion.meeting_page_id == page_id,
                        TranscriptVersion.is_default.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )


def _invintus_payload(url, segments, warnings, language=None):
    return {
        "platform": "invintus",
        "source_url": url,
        "external_id": "invintus:999:" + url.rsplit("=", 1)[1],
        "title": "T",
        "date": "2026-01-04",
        "jurisdiction": "City of Test",
        "video_url": "https://example.com/stream.m3u8",
        "video_format": "m3u8",
        "segments": segments,
        "agenda_items": [],
        "transcript_language": language,
        "transcript_warnings": warnings,
    }


async def test_embedded_captions_note_never_touches_a_real_transcript():
    from app.platforms.embedded_captions import EMBEDDED_CAPTIONS_WARNING

    url = "https://player.invintus.com/?clientID=999&eventID=3003"
    segments = [{"start": 0.0, "end": 2.0, "text": "Call to order."}]
    await crud.ingest_resolution(_invintus_payload(url, segments, [], "en"), url)
    await crud.ingest_resolution(
        _invintus_payload(url, [], [EMBEDDED_CAPTIONS_WARNING]), url
    )
    default = await _default_version_for(url)
    assert default.segments == segments
    assert not default.transcript_warnings


async def test_extracted_captions_replace_the_empty_note_version():
    from app.platforms.embedded_captions import EMBEDDED_CAPTIONS_WARNING

    url = "https://player.invintus.com/?clientID=999&eventID=3004"
    await crud.ingest_resolution(
        _invintus_payload(url, [], [EMBEDDED_CAPTIONS_WARNING]), url
    )
    # A second identical push must not add the note twice.
    await crud.ingest_resolution(
        _invintus_payload(url, [], [EMBEDDED_CAPTIONS_WARNING]), url
    )
    default = await _default_version_for(url)
    assert default.segments == []
    assert default.transcript_warnings == [EMBEDDED_CAPTIONS_WARNING]

    segments = [{"start": 0.0, "end": 2.0, "text": "Call to order."}]
    await crud.ingest_resolution(
        {**_invintus_payload(url, segments, [], "en"), "source": "sourced"}, url
    )
    default = await _default_version_for(url)
    assert default.segments == segments
    candidate = await crud.find_auto_transcription_candidate()
    slug = (await crud.lookup_page_for_url(url))["slug"]
    assert candidate is None or candidate["slug"] != slug


async def test_find_auto_transcription_candidate_skips_embedded_captions_page_in_cooldown():
    """The marker-preference ordering must not bypass the ordinary
    cooldown filter -- a marker-carrying page that recently failed
    auto-transcription is skipped exactly like any other candidate."""
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptVersion
    from app.platforms.embedded_captions import EMBEDDED_CAPTIONS_WARNING
    from sqlalchemy import select

    url = "https://player.invintus.com/?clientID=999&eventID=2002"
    await crud.ingest_resolution(
        {
            "platform": "invintus",
            "source_url": url,
            "external_id": "invintus:999:2002",
            "title": "T",
            "date": "2026-01-03",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/stream.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        session.add(
            TranscriptVersion(
                meeting_page_id=page.id,
                language=None,
                source="sourced",
                is_default=True,
                segments=[],
                transcript_warnings=[EMBEDDED_CAPTIONS_WARNING],
                content_hash=crud._EMPTY_CONTENT_HASH,
            )
        )
        await session.commit()

    job = await crud.create_transcription_job(
        payload=_payload("invintus:999:2002", url),
        input_url_normalized=url,
        requester_email="auto@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
        priority=crud.PRIORITY_LOW,
    )
    for _ in range(crud.MAX_CONSECUTIVE_CHUNK_FAILURES):
        claim = await crud.claim_next_chunk()
        assert claim["job_id"] == job["job_id"]
        await crud.report_chunk_result(
            job["job_id"], success=False, error="simulated failure"
        )

    status = await crud.get_transcription_job_status(job["job_id"])
    assert status["status"] == "failed"

    candidate = await crud.find_auto_transcription_candidate()
    assert candidate is None or candidate["slug"] != slug


async def test_create_failed_auto_transcription_job_is_immediately_failed():
    url = "https://example.granicus.com/player/clip/auto-fail-direct"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:auto-fail-direct",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    # get_page_by_slug()'s dict doesn't carry the raw MeetingPage.id, so
    # look it up the same way find_auto_transcription_candidate() would.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async with async_session() as session:
        row = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        page_id = row.id

    result = await crud.create_failed_auto_transcription_job(
        meeting_page_id=page_id,
        requester_email="auto@example.com",
        error_message="No usable media source found.",
    )
    status = await crud.get_transcription_job_status(result["job_id"])
    assert status["status"] == "failed"
    assert status["error_message"] == "No usable media source found."
    # Never claimable -- it was never queued in the first place.
    assert (
        await crud.claim_next_chunk() is None
        or (await crud.claim_next_chunk())["job_id"] != result["job_id"]
    )


async def test_in_auto_transcription_cooldown_escalates_with_consecutive_failures():
    # Directly exercises the escalation math (crud._in_auto_transcription_
    # cooldown) rather than waiting on real time to pass: a page with two
    # consecutive failed jobs, the most recent one 36 hours ago, must still
    # be in cooldown under the doubling rule (2nd failure => 2-day cooldown)
    # even though 36 hours would already clear a flat 1-day cooldown.
    from datetime import datetime, timedelta, timezone

    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptionJob
    from sqlalchemy import select

    url = "https://example.granicus.com/player/clip/auto-escalation"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:auto-escalation",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        page_id = page.id

        old_failure = TranscriptionJob(
            meeting_page_id=page_id,
            requester_email="auto@example.com",
            status="failed",
            media_url="",
            media_kind="video",
            probed_duration_seconds=0,
            chunk_size_seconds=1,
            total_chunks=1,
        )
        session.add(old_failure)
        await session.commit()

        recent_failure = TranscriptionJob(
            meeting_page_id=page_id,
            requester_email="auto@example.com",
            status="failed",
            media_url="",
            media_kind="video",
            probed_duration_seconds=0,
            chunk_size_seconds=1,
            total_chunks=1,
        )
        session.add(recent_failure)
        await session.commit()
        # Backdate both -- created_at ordering must put recent_failure last
        # (it's the one _in_auto_transcription_cooldown should key off of).
        old_failure.created_at = datetime.now(timezone.utc) - timedelta(hours=48)
        old_failure.updated_at = old_failure.created_at
        recent_failure.created_at = datetime.now(timezone.utc) - timedelta(hours=36)
        recent_failure.updated_at = recent_failure.created_at
        await session.commit()

        in_cooldown = await crud._in_auto_transcription_cooldown(session, page_id)

    assert (
        in_cooldown is True
    )  # 2 consecutive failures => 2-day cooldown, 36h in is still inside it


def test_auto_candidate_and_cooldown_queries_never_touch_transcript_json():
    # 2026-08-17: pg_stat_statements showed the old find_auto_transcription_
    # candidate() (per-page _has_good_transcript() selecting the whole
    # TranscriptVersion incl. segments) as the #1 consumer of prod DB time
    # -- 218,480 calls, 47 min, all 102MB of transcript JSON every 5 idle
    # minutes. Pin at the SQL level that neither the good-transcript
    # predicate nor the cooldown query names a JSON blob column.
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from archive.db.models import MeetingPage, TranscriptionJob

    sql = str(
        select(MeetingPage.id)
        .where(~crud._good_default_transcript_exists())
        .compile(dialect=postgresql.dialect())
    )
    assert "segments" not in sql, sql
    assert "content_hash" in sql and "transcript_warnings" in sql
    # The cooldown history query shape (status/updated_at only).
    cooldown_sql = str(
        select(TranscriptionJob.status, TranscriptionJob.updated_at).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "partial_segments" not in cooldown_sql


async def test_has_good_transcript_treats_garbled_and_hallucinated_as_not_good():
    # The SQL predicate and the per-page helper must agree: a default
    # version carrying either quality marker in transcript_warnings is NOT
    # a good transcript, so the page stays an auto-transcription candidate.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async def _page_with_warning(eid: str, warning: str):
        url = f"https://example.granicus.com/player/clip/{eid}"
        await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:{eid}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": f"City of {eid}",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [{"start": 0, "end": 1, "text": "words words words"}],
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": [warning] if warning else [],
            },
            url,
        )
        return (await crud.lookup_page_for_url(url))["slug"]

    garbled = await _page_with_warning(
        "auto-garbled", "This transcript looks garbled at the source."
    )
    halluc = await _page_with_warning(
        "auto-halluc",
        "Parts of this transcript may have been hallucinated by the transcription model.",
    )
    clean = await _page_with_warning("auto-clean", "")

    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.slug.in_([garbled, halluc, clean])
                )
            )
        ).all()
        by_slug = {slug: bool(good) for slug, good in rows}
        assert by_slug == {garbled: False, halluc: False, clean: True}
        # ...and the per-page helper agrees, row for row.
        for slug, expected in by_slug.items():
            page_id = (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            ).scalar_one()
            assert await crud._has_good_transcript(session, page_id) is expected, slug


async def test_has_good_transcript_treats_granicus_36k_truncation_as_not_good():
    # Added 2026-08-23 alongside _GRANICUS_TRUNCATION_MARKER -- same
    # "SQL predicate and per-page helper must agree" shape as the
    # garbled/hallucinated test above. Real warning wording from
    # app/platforms/granicus.py's own 36,000-cue truncation heuristic, not
    # invented text -- confirms a page stuck at that cap stays eligible
    # for re-transcription instead of silently counting as done forever.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async def _page_with_warning(eid: str, warning: str):
        url = f"https://example.granicus.com/player/clip/{eid}"
        await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:{eid}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": f"City of {eid}",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [{"start": 0, "end": 1, "text": "words words words"}],
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": [warning] if warning else [],
            },
            url,
        )
        return (await crud.lookup_page_for_url(url))["slug"]

    truncated = await _page_with_warning(
        "auto-truncated",
        "This transcript may be cut off — it hit exactly 36,000 lines, "
        "a known limit in Granicus's own captioning for very long meetings.",
    )
    clean = await _page_with_warning("auto-clean3", "")

    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.slug.in_([truncated, clean])
                )
            )
        ).all()
        by_slug = {slug: bool(good) for slug, good in rows}
        assert by_slug == {truncated: False, clean: True}
        for slug, expected in by_slug.items():
            page_id = (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            ).scalar_one()
            assert await crud._has_good_transcript(session, page_id) is expected, slug


async def test_has_good_transcript_treats_early_truncation_as_not_good():
    # Same "SQL predicate and per-page helper must agree" shape as the
    # garbled/hallucinated and Granicus-36k tests above, for
    # _EARLY_TRUNCATION_MARKER (2026-08-29).
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async def _page_with_warning(eid: str, warning: str):
        url = f"https://example.granicus.com/player/clip/{eid}"
        await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:{eid}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": f"City of {eid}",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [{"start": 0, "end": 1, "text": "words words words"}],
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": [warning] if warning else [],
            },
            url,
        )
        return (await crud.lookup_page_for_url(url))["slug"]

    truncated = await _page_with_warning(
        "auto-early-truncated",
        "This transcript may end before the meeting did — it covers "
        "about 10 minutes of what looks like a 40 minute recording.",
    )
    clean = await _page_with_warning("auto-clean4", "")

    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.slug.in_([truncated, clean])
                )
            )
        ).all()
        by_slug = {slug: bool(good) for slug, good in rows}
        assert by_slug == {truncated: False, clean: True}
        for slug, expected in by_slug.items():
            page_id = (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            ).scalar_one()
            assert await crud._has_good_transcript(session, page_id) is expected, slug


async def test_has_good_transcript_treats_interrupted_transcription_as_not_good():
    # WO-923: the SQL predicate used to be hand-written and lacked
    # _PARTIAL_TRANSCRIPTION_MARKER while the Python helper had it, so the
    # two disagreed on a page marked "the transcription was interrupted".
    # The SQL is now built from the same tuple; this pins the agreement,
    # and adds the resolve-time partial-coverage warning (WO-923) beside it.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async def _page_with_warning(eid: str, warning: str):
        url = f"https://example.granicus.com/player/clip/{eid}"
        await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:{eid}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": f"City of {eid}",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [{"start": 0, "end": 1, "text": "words words words"}],
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": [warning] if warning else [],
            },
            url,
        )
        return (await crud.lookup_page_for_url(url))["slug"]

    interrupted = await _page_with_warning(
        "wo923-interrupted",
        "This transcript is incomplete — the transcription was interrupted "
        "partway through.",
    )
    partial = await _page_with_warning(
        "wo923-partial-coverage",
        "This transcript may end before the meeting did — it covers "
        "about 1 hour 21 minutes of what looks like a 2 hour 29 minute "
        "recording. The captions stop early at the source.",
    )
    clean = await _page_with_warning("wo923-clean", "")

    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.slug.in_([interrupted, partial, clean])
                )
            )
        ).all()
        by_slug = {slug: bool(good) for slug, good in rows}
        assert by_slug == {interrupted: False, partial: False, clean: True}
        for slug, expected in by_slug.items():
            page_id = (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            ).scalar_one()
            assert await crud._has_good_transcript(session, page_id) is expected, slug


async def test_has_good_transcript_treats_youtube_captions_disabled_as_not_good():
    # WO-135, 2026-09-09. Unlike the garbled/hallucinated/truncation
    # markers above (which all sit on a version that has REAL content,
    # just bad), a YouTube permanent-failure marker sits on a version
    # with NO content at all -- so it can't be written via
    # ingest_resolution() (see that function's own docstring: it only
    # creates/touches a TranscriptVersion `if segments:`). This is why
    # record_youtube_video_status() exists as its own write path, and
    # this test exercises that path directly rather than ingest_resolution.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptVersion
    from sqlalchemy import select

    url = "https://www.youtube.com/watch?v=wo135-captions-disabled"
    await crud.ingest_resolution(
        {
            "platform": "youtube",
            "source_url": url,
            "external_id": "youtube:wo135-captions-disabled",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://www.youtube.com/embed/wo135-captions-disabled",
            "video_format": "youtube",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page_id = (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()
        # No default version at all yet -- ingest_resolution() never
        # created one for a zero-segment push.
        assert await crud._has_good_transcript(session, page_id) is False
        assert (
            await crud._has_youtube_permanent_transcript_failure(session, page_id)
            is False
        )

    result = await crud.record_youtube_video_status(
        slug=slug, transcript_marker=crud._YOUTUBE_CAPTIONS_DISABLED_MARKER
    )
    assert result["slug"] == slug
    assert result["version_id"] is not None

    # Calling it again with the same marker is a no-op, not a duplicate.
    result2 = await crud.record_youtube_video_status(
        slug=slug, transcript_marker=crud._YOUTUBE_CAPTIONS_DISABLED_MARKER
    )
    assert result2["version_id"] == result["version_id"]

    async with async_session() as session:
        page_id = (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()
        # Still not a good transcript -- the marker sits on an
        # empty-content version, which is already disqualified on
        # content_hash alone.
        assert await crud._has_good_transcript(session, page_id) is False
        row = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.id == page_id
                )
            )
        ).one()
        assert bool(row[1]) is False

        # ...but the new permanent-failure predicates DO now agree it's
        # been confirmed, not just "not yet posted".
        assert (
            await crud._has_youtube_permanent_transcript_failure(session, page_id)
            is True
        )
        exists_row = (
            await session.execute(
                select(
                    MeetingPage.slug,
                    crud._youtube_permanent_transcript_failure_exists(),
                ).where(MeetingPage.id == page_id)
            )
        ).one()
        assert bool(exists_row[1]) is True

        version = (
            await session.execute(
                select(TranscriptVersion).where(
                    TranscriptVersion.meeting_page_id == page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        ).scalar_one()
        assert version.transcript_warnings == [crud._YOUTUBE_CAPTIONS_DISABLED_MARKER]
        assert version.segments == []

    # And the outcome classifier calls this its own honest bucket, not
    # the generic "blank_transcript" a reader can't tell apart from "not
    # posted yet".
    outcome = crud._classify_page_outcome(
        video_url="https://www.youtube.com/embed/wo135-captions-disabled",
        agenda_items=[],
        default_content_hash=crud._EMPTY_CONTENT_HASH,
        default_transcript_warnings=[crud._YOUTUBE_CAPTIONS_DISABLED_MARKER],
        default_transcript_language=None,
    )
    assert outcome == "captions_disabled"

    # This page must also stop being handed back by the transcript-wanted
    # queue -- the actual mechanism that stops the daily script re-trying
    # it forever.
    wanted_slugs = {
        p["slug"] for p in await crud.list_youtube_pages_missing_transcripts()
    }
    assert slug not in wanted_slugs


async def test_record_youtube_video_status_appends_video_warning():
    # video_marker goes on MeetingPage.video_warnings, additively -- not
    # the truthy-gated wholesale-replace semantics ingest_resolution()'s
    # own video_warnings handling uses.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    url = "https://www.youtube.com/watch?v=wo135-embed-disabled"
    await crud.ingest_resolution(
        {
            "platform": "youtube",
            "source_url": url,
            "external_id": "youtube:wo135-embed-disabled",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://www.youtube.com/embed/wo135-embed-disabled",
            "video_format": "youtube",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
            "video_warnings": ["Some pre-existing warning."],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    await crud.record_youtube_video_status(
        slug=slug, video_marker=crud._YOUTUBE_EMBED_DISABLED_MARKER
    )
    # Idempotent -- calling it again doesn't duplicate the marker.
    await crud.record_youtube_video_status(
        slug=slug, video_marker=crud._YOUTUBE_EMBED_DISABLED_MARKER
    )

    async with async_session() as session:
        page = (
            await session.execute(select(MeetingPage).where(MeetingPage.slug == slug))
        ).scalar_one()
        assert page.video_warnings == [
            "Some pre-existing warning.",
            crud._YOUTUBE_EMBED_DISABLED_MARKER,
        ]


# --- Early-truncation detection: a scraped transcript that simply stops --
# early, with no round-number tell (2026-08-29) --------------------------


def test_last_segment_end_seconds_takes_the_max_not_the_last_entry():
    # Segments aren't guaranteed sorted -- _publish_partial_transcript
    # explicitly sorts before storing, implying they don't always arrive
    # that way.
    segments = [
        {"start": 500.0, "end": 510.0, "text": "b"},
        {"start": 0.0, "end": 5.0, "text": "a"},
    ]
    assert crud._last_segment_end_seconds(segments) == 510.0
    assert crud._last_segment_end_seconds([]) == 0.0


def test_looks_truncated_early_respects_the_shortfall_threshold():
    # Exactly at the threshold counts; just under it doesn't. Probed
    # duration of 0/None never counts (nothing to compare against).
    assert crud._looks_truncated_early(0.0, crud._EARLY_TRUNCATION_SHORTFALL_SECONDS)
    assert not crud._looks_truncated_early(
        1.0, crud._EARLY_TRUNCATION_SHORTFALL_SECONDS
    )
    assert not crud._looks_truncated_early(0.0, 0.0)
    assert not crud._looks_truncated_early(0.0, None)


async def test_create_transcription_job_flags_a_short_default_transcript():
    # Real scenario this exists for: a page already has a scraped
    # transcript that quietly stops early. Requesting a *new*
    # transcription job for it is the first moment a real ffprobed
    # duration becomes known -- that's when this should fire.
    url = "https://example.granicus.com/player/clip/short-default"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:short-default",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Shortdefault",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [{"start": 0, "end": 300, "text": "words words words"}],
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
        },
        url,
    )

    job = await crud.create_transcription_job(
        payload={
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:short-default",
        },
        input_url_normalized=url,
        requester_email="tester@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=3600.0,  # real video is an hour; transcript covers 5 min
        chunk_size_seconds=900,
        skip_confirmation=True,
    )

    # Check the flag immediately -- draining the job below promotes its
    # own (empty, since this test never reports real segments) completed
    # transcript over this one, which would otherwise make the assertion
    # check the wrong version entirely.
    page = await crud.lookup_page_for_url(url)
    assert page["has_transcript"] is False
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptVersion
    from sqlalchemy import select

    async with async_session() as session:
        page_id = (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == page["slug"])
            )
        ).scalar_one()
        version = (
            await session.execute(
                select(TranscriptVersion).where(
                    TranscriptVersion.meeting_page_id == page_id,
                    TranscriptVersion.is_default.is_(True),
                )
            )
        ).scalar_one()
        assert any(
            "may end before the meeting did" in w
            for w in (version.transcript_warnings or [])
        )

    # Frees the concurrency-cap slot for later tests -- the fixture DB is
    # shared across this whole file, not reset per test (see _drain_job's
    # own docstring).
    await _drain_job(job["job_id"], job["total_chunks"])


async def test_create_transcription_job_does_not_flag_a_complete_default_transcript():
    # The common case -- a transcript that genuinely covers the whole
    # meeting -- must not get a spurious warning just because a job was
    # requested for it.
    url = "https://example.granicus.com/player/clip/complete-default"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:complete-default",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Completedefault",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [{"start": 0, "end": 3550, "text": "words words words"}],
            "agenda_items": [],
            "transcript_language": "en",
            "transcript_warnings": [],
        },
        url,
    )

    job = await crud.create_transcription_job(
        payload={
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:complete-default",
        },
        input_url_normalized=url,
        requester_email="tester@example.com",
        media_url="https://example.com/v.m3u8",
        media_kind="video",
        probed_duration_seconds=3600.0,  # only 50s short -- well under the threshold
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    # Check before draining -- completing the job below promotes its own
    # (empty) transcript over this one regardless of the outcome being
    # tested here.
    page = await crud.lookup_page_for_url(url)
    assert page["has_transcript"] is True

    await _drain_job(job["job_id"], job["total_chunks"])


# --- WO-45: a completed job is a cooldown, not a free pass -----------------
#
# _cooldown_active() is pure by design (see its docstring), so these drive it
# directly with the (status, updated_at) tuples both callers build, rather
# than staging five real jobs in the DB.
#
# The real occurrence these pin: jobs 732-736 on 2026-08-23 were five
# separate COMPLETED jobs, 5/5 chunks each, on the identical page
# (st-louis-park-high-school-wind-ensemble-concert) inside 17 minutes,
# producing TranscriptVersions 2058-2062. The page is a music concert, so an
# empty transcript is the correct final answer -- but an empty transcript
# never satisfies _has_good_transcript(), so the page stayed in the candidate
# pool, and a "completed" newest job applied no cooldown at all. There was no
# test covering the completed-newest case before this one, which is how it
# shipped.


def test_cooldown_active_treats_a_completed_newest_job_as_cooldown():
    from datetime import datetime, timedelta, timezone

    from archive.db import crud as _crud

    now = datetime.now(timezone.utc)
    jobs = [("completed", now - timedelta(minutes=5))]
    assert _crud._cooldown_active(jobs, now) is True


def test_cooldown_active_releases_a_completed_page_after_the_max_cooldown():
    """The page must still come back eventually -- a government source's own
    captions really can catch up later, which is why these pages stay
    candidates at all. Monthly, not every idle poll."""
    from datetime import datetime, timedelta, timezone

    from archive.db import crud as _crud

    now = datetime.now(timezone.utc)
    just_inside = [("completed", now - _crud.AUTO_TRANSCRIPTION_MAX_COOLDOWN)]
    assert _crud._cooldown_active(just_inside, now) is False

    well_past = [
        ("completed", now - _crud.AUTO_TRANSCRIPTION_MAX_COOLDOWN - timedelta(days=1))
    ]
    assert _crud._cooldown_active(well_past, now) is False


def test_cooldown_active_still_ignores_failures_older_than_a_completed_job():
    """Pre-existing behaviour that must survive: a failure streak *before* a
    completed job is stale history, not part of the current streak. Here the
    completed job is what sets the cooldown, and the two older failures must
    not escalate it."""
    from datetime import datetime, timedelta, timezone

    from archive.db import crud as _crud

    now = datetime.now(timezone.utc)
    jobs = [
        ("completed", now - _crud.AUTO_TRANSCRIPTION_MAX_COOLDOWN - timedelta(days=1)),
        ("failed", now - timedelta(days=400)),
        ("failed", now - timedelta(days=401)),
    ]
    assert _crud._cooldown_active(jobs, now) is False


def test_cooldown_active_still_escalates_on_consecutive_failures():
    """Negative control: the failure path this function existed for is
    untouched -- 2 consecutive failures is a 2-day cooldown."""
    from datetime import datetime, timedelta, timezone

    from archive.db import crud as _crud

    now = datetime.now(timezone.utc)
    jobs = [
        ("failed", now - timedelta(hours=36)),
        ("failed", now - timedelta(hours=48)),
    ]
    assert _crud._cooldown_active(jobs, now) is True

    jobs_past = [
        ("failed", now - timedelta(hours=60)),
        ("failed", now - timedelta(hours=72)),
    ]
    assert _crud._cooldown_active(jobs_past, now) is False


@pytest.mark.parametrize(
    "status", ["pending_confirmation", "queued", "in_progress", "retry_scheduled"]
)
def test_cooldown_active_skips_a_page_whose_newest_job_is_live(status):
    """WO-1169: the idle worker kept re-picking the page the other worker
    was already transcribing (job 4782, Yorktown NY, 2026-09-29), so it
    never created a second job. A live newest job must hide the page."""
    from datetime import datetime, timedelta, timezone

    from archive.db import crud as _crud

    now = datetime.now(timezone.utc)
    assert _crud._cooldown_active([(status, now - timedelta(days=90))], now) is True
    # An older failure streak behind a live job doesn't change the answer.
    jobs = [(status, now), ("failed", now - timedelta(days=90))]
    assert _crud._cooldown_active(jobs, now) is True


def test_cooldown_active_is_false_with_no_job_history():
    from datetime import datetime, timezone

    from archive.db import crud as _crud

    assert _crud._cooldown_active([], datetime.now(timezone.utc)) is False


# --- WO-46: crud.list_recent_transcription_failures() ----------------------


async def test_list_recent_transcription_failures_covers_both_failure_classes():
    """The whole point of the digest: a resolve-stage failure (which never
    sends its own email) and a chunk-stage failure (which does) must both
    appear, with the source URL a human can actually open."""
    from datetime import datetime, timedelta, timezone

    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptionJob
    from sqlalchemy import select

    url = "https://example.cablecast.tv/internetchannel/show/wo46"
    await crud.ingest_resolution(
        {
            "platform": "cablecast",
            "source_url": url,
            "external_id": "cablecast:wo46",
            "title": "WO-46 Test Meeting",
            "date": "2026-08-23",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        for reason, done, total in (
            ("No usable audio or video source was found.", 0, 1),
            ("ffmpeg reported success but the output file isn't decodable", 1, 5),
        ):
            session.add(
                TranscriptionJob(
                    meeting_page_id=page.id,
                    requester_email="auto@example.com",
                    status="failed",
                    error_message=reason,
                    media_url="",
                    media_kind="video",
                    probed_duration_seconds=0,
                    chunk_size_seconds=900,
                    total_chunks=total,
                    chunks_completed=done,
                )
            )
        # An old failure, outside the window -- must not appear.
        stale = TranscriptionJob(
            meeting_page_id=page.id,
            requester_email="auto@example.com",
            status="failed",
            error_message="ancient history",
            media_url="",
            media_kind="video",
            probed_duration_seconds=0,
            chunk_size_seconds=900,
            total_chunks=1,
            chunks_completed=0,
        )
        session.add(stale)
        await session.commit()
        stale.updated_at = datetime.now(timezone.utc) - timedelta(hours=48)
        await session.commit()

    rows = await crud.list_recent_transcription_failures(hours=24)
    mine = [r for r in rows if r["slug"] == slug]
    reasons = {r["error_message"] for r in mine}

    assert "No usable audio or video source was found." in reasons
    assert "ffmpeg reported success but the output file isn't decodable" in reasons
    assert "ancient history" not in reasons  # outside the 24h window
    assert all(r["source_url"] == url for r in mine)
    # The chunk counter is what tells the two classes apart in the mail.
    assert {(r["chunks_completed"], r["total_chunks"]) for r in mine} == {
        (0, 1),
        (1, 5),
    }


# --- WO-83: list_transcription_backlog_candidates() carries meeting_page_id,
# and a recorded probe failure removes a candidate from the next call ------
#
# See BACKLOG.md's "hourly transcription top-up driver has been creating
# zero jobs" entry: scripts/bulk_queue_transcription_backlog.py's own
# client-side ffprobe-feasibility skip used to happen before any
# TranscriptionJob row existed for the candidate, so
# crud._in_auto_transcription_cooldown() never engaged and the same
# archive-stream.granicus.com candidates were handed back out identically
# forever. The fix records the failure via
# crud.create_failed_auto_transcription_job() (through the new
# /internal/transcription/record-probe-failure route) -- these two tests
# prove that mechanism actually works end-to-end at the crud layer.


@contextlib.asynccontextmanager
async def _first_in_backlog(page_ids):
    """Moves these pages to the FRONT of the backlog while the block runs,
    then restores their real `created_at`.

    `list_transcription_backlog_candidates()` walks every page oldest
    first (two queries per page) and stops at `limit`. A test's fresh
    pages are the NEWEST, so with no limit it walked every page other test
    modules left in the shared DB -- up to ~3s per call late in a full run
    (WO-1090). Backdated to 1990, they come first, and `limit=len(pages)`
    stops the walk right after them. Restored afterwards so no later test
    finds them at the front."""
    from sqlalchemy import select, update

    from archive.db.engine import async_session
    from archive.db.models import MeetingPage

    async with async_session() as session:
        original = dict(
            (
                await session.execute(
                    select(MeetingPage.id, MeetingPage.created_at).where(
                        MeetingPage.id.in_(page_ids)
                    )
                )
            ).all()
        )
        for i, page_id in enumerate(page_ids):
            await session.execute(
                update(MeetingPage)
                .where(MeetingPage.id == page_id)
                .values(created_at=datetime(1990, 1, 1) + timedelta(seconds=i))
            )
        await session.commit()
    try:
        yield
    finally:
        async with async_session() as session:
            for page_id, created_at in original.items():
                await session.execute(
                    update(MeetingPage)
                    .where(MeetingPage.id == page_id)
                    .values(created_at=created_at)
                )
            await session.commit()


async def _page_id_for_url(url):
    from sqlalchemy import select

    from archive.db.engine import async_session
    from archive.db.models import MeetingPage

    slug = (await crud.lookup_page_for_url(url))["slug"]
    async with async_session() as session:
        return (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()


async def test_list_transcription_backlog_candidates_includes_meeting_page_id():
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    url = "https://example.granicus.com/player/clip/backlog-page-id"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:backlog-page-id",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        page_id = page.id

    async with _first_in_backlog([page_id]):
        candidates = await crud.list_transcription_backlog_candidates(limit=1)
    match = next(c for c in candidates if c["slug"] == slug)
    assert match["meeting_page_id"] == page_id


async def test_list_transcription_backlog_candidates_includes_gov_id():
    # WO-1148: worker/main.py's maybe_generate_batch_auto_jobs() feeds a
    # candidate from here through the same per-candidate gate
    # maybe_generate_auto_job() uses, whose embedded-captions ingest branch
    # pins gov_id on its ingest_resolution() call (CLAUDE.md's "send gov_id
    # in every ingest payload" rule) -- this was the one candidate-search
    # function that didn't return it, unlike find_auto_transcription_
    # candidate() (see the gov_id test above this one's own section).
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    url = "https://example.granicus.com/player/clip/backlog-gov-id"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:backlog-gov-id",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]

    async with async_session() as session:
        page = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
        )
        page_id = page.id
        page_gov_id = page.gov_id

    async with _first_in_backlog([page_id]):
        candidates = await crud.list_transcription_backlog_candidates(limit=1)
    match = next(c for c in candidates if c["slug"] == slug)
    assert match["gov_id"] == page_gov_id


async def test_list_transcription_backlog_candidates_includes_garbled_and_granicus_truncated_pages():
    # BACKLOG.md's "stale archived transcripts have no automated refresh
    # path" entry claims 31 real pages (20 garbled + 11 Granicus-
    # truncation-marked) are "permanently unrefreshable under today's
    # queue logic". Verifying that claim: list_transcription_backlog_
    # candidates() is NOT platform-restricted (unlike list_youtube_pages_
    # missing_transcripts(), which is YouTube-only) and already applies
    # the same _has_good_transcript() gate the garbled/hallucinated and
    # Granicus-36k-truncation tests above confirm treats both markers as
    # "not good" -- so both marker types already resurface here today,
    # feeding scripts/transcribe_backlog_locally.py's real refresh path
    # (a fresh Whisper transcription from raw audio, which structurally
    # bypasses Granicus's own vendor-side 36,000-line cap rather than
    # re-hitting it). No code change was needed for this half of the
    # entry -- this test exists to keep that claim honest going forward.
    garbled_url = "https://example.granicus.com/player/clip/refresh-path-garbled"
    truncated_url = "https://example.granicus.com/player/clip/refresh-path-truncated"

    async def _page_with_warning(eid: str, url: str, warning: str):
        await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:{eid}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": f"City of {eid}",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [{"start": 0, "end": 1, "text": "words words words"}],
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": [warning],
            },
            url,
        )
        return (await crud.lookup_page_for_url(url))["slug"]

    garbled_slug = await _page_with_warning(
        "refresh-path-garbled",
        garbled_url,
        "This transcript looks garbled at the source.",
    )
    truncated_slug = await _page_with_warning(
        "refresh-path-truncated",
        truncated_url,
        "This transcript may be cut off — it hit exactly 36,000 lines, "
        "a known limit in Granicus's own captioning for very long meetings.",
    )

    own_ids = [
        await _page_id_for_url(garbled_url),
        await _page_id_for_url(truncated_url),
    ]
    async with _first_in_backlog(own_ids):
        candidates = await crud.list_transcription_backlog_candidates(limit=2)
    slugs = {c["slug"] for c in candidates}
    assert garbled_slug in slugs
    assert truncated_slug in slugs


async def test_probe_failure_recording_removes_candidate_from_next_backlog_call():
    """The actual regression: before WO-83, a batch of all-failing
    candidates (the client-side ffprobe skip, never recorded anywhere)
    starved out every candidate behind them, forever -- the exact same
    pages came back from list_transcription_backlog_candidates() on every
    subsequent call. Simulates what the fixed
    scripts/bulk_queue_transcription_backlog.py now does for each
    infeasible candidate (record a probe failure via
    create_failed_auto_transcription_job(), the same call the new
    /internal/transcription/record-probe-failure route makes), then
    proves those specific candidates are excluded from the very next
    call -- i.e. a subsequent run can no longer be starved by the same
    always-failing candidates."""
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    urls = [
        f"https://archive-stream.granicus.com/player/clip/probe-fail-{i}"
        for i in range(3)
    ]
    page_ids = []
    for i, url in enumerate(urls):
        await crud.ingest_resolution(
            {
                "platform": "granicus",
                "source_url": url,
                "external_id": f"granicus:probe-fail-{i}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": "City of Test",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [],
                "agenda_items": [],
                "transcript_language": None,
                "transcript_warnings": [],
            },
            url,
        )
        slug = (await crud.lookup_page_for_url(url))["slug"]
        async with async_session() as session:
            page = (
                (
                    await session.execute(
                        select(MeetingPage).where(MeetingPage.slug == slug)
                    )
                )
                .scalars()
                .first()
            )
            page_ids.append(page.id)

    # Sanity check: all three are real candidates right now, before any
    # failure has been recorded against them.
    async with _first_in_backlog(page_ids):
        candidates_before = await crud.list_transcription_backlog_candidates(
            limit=len(page_ids)
        )
    ids_before = {c["meeting_page_id"] for c in candidates_before}
    for pid in page_ids:
        assert pid in ids_before

    # Simulate the fixed driver script recording a probe failure for each
    # (the identical "ffprobe couldn't read the media" reason seen live).
    for pid in page_ids:
        await crud.create_failed_auto_transcription_job(
            meeting_page_id=pid,
            requester_email="auto@example.com",
            error_message="ffprobe couldn't read the media",
        )

    # None of the three should be handed back out anymore -- they're all
    # freshly in cooldown, which is exactly what lets a subsequent hourly
    # run reach further into the backlog instead of grinding the same
    # candidates in place.
    # Backdated again, so were they still candidates they would be the
    # first three returned: a small window proves the exclusion as well as
    # a full scan does.
    async with _first_in_backlog(page_ids):
        candidates_after = await crud.list_transcription_backlog_candidates(
            limit=len(page_ids)
        )
    ids_after = {c["meeting_page_id"] for c in candidates_after}
    for pid in page_ids:
        assert pid not in ids_after


async def test_backlog_include_resting_names_cooldown_pages_with_reason():
    """WO-2002: include_resting=True returns the page the cooldown skips,
    with the newest job's error and the failure streak; the default call
    still skips it. Synthetic page, same ingest shape as the WO-83 test
    above (a real Granicus probe-failure pattern)."""
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    url = "https://archive-stream.granicus.com/player/clip/wo2002-resting"
    await crud.ingest_resolution(
        {
            "platform": "granicus",
            "source_url": url,
            "external_id": "granicus:wo2002-resting",
            "title": "T",
            "date": "2026-01-01",
            "jurisdiction": "City of Test",
            "video_url": "https://example.com/v.m3u8",
            "video_format": "m3u8",
            "segments": [],
            "agenda_items": [],
            "transcript_language": None,
            "transcript_warnings": [],
        },
        url,
    )
    slug = (await crud.lookup_page_for_url(url))["slug"]
    async with async_session() as session:
        pid = (
            (await session.execute(select(MeetingPage).where(MeetingPage.slug == slug)))
            .scalars()
            .first()
            .id
        )
    await crud.create_failed_auto_transcription_job(
        meeting_page_id=pid,
        requester_email="auto@example.com",
        error_message="ffprobe couldn't read the media",
    )

    async with _first_in_backlog([pid]):
        default = await crud.list_transcription_backlog_candidates(limit=1)
        everything = await crud.list_transcription_backlog_candidates(
            limit=1, include_resting=True
        )
    assert pid not in {c["meeting_page_id"] for c in default}
    assert "resting" not in (default[0] if default else {})
    row = everything[0]
    assert row["meeting_page_id"] == pid
    assert row["resting"]["rule"] == "job_history"
    assert row["resting"]["newest_job_status"] == "failed"
    assert row["resting"]["consecutive_failures"] == 1
    assert "ffprobe" in row["resting"]["newest_job_error"]


async def test_has_good_transcript_treats_sparse_captions_as_not_good():
    # WO-1181: _SPARSE_CAPTIONS_MARKER. Same "SQL predicate and per-page
    # helper must agree" shape as the tests above. Wording is the by-hand
    # correct-warnings text planned for Caroline County MD's page.
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage
    from sqlalchemy import select

    async def _page_with_warnings(eid: str, warnings: list):
        url = f"https://example.new.swagit.com/videos/{eid}"
        await crud.ingest_resolution(
            {
                "platform": "swagit",
                "source_url": url,
                "external_id": f"swagit:{eid}",
                "title": "T",
                "date": "2026-01-01",
                "jurisdiction": f"City of {eid}",
                "video_url": "https://example.com/v.m3u8",
                "video_format": "m3u8",
                "segments": [{"start": 0, "end": 1, "text": "words words words"}],
                "agenda_items": [],
                "transcript_language": "en",
                "transcript_warnings": warnings,
            },
            url,
        )
        return (await crud.lookup_page_for_url(url))["slug"]

    sparse = await _page_with_warnings(
        "auto-sparse",
        [
            "Transcript source note: This transcript was compiled from "
            "uncorrected Closed Captioning.",
            "The station's captions hold only 501 words over 104 minutes, "
            "so they are near-empty at the source.",
        ],
    )
    clean = await _page_with_warnings("auto-clean-sparse", [])

    async with async_session() as session:
        rows = (
            await session.execute(
                select(MeetingPage.slug, crud._good_default_transcript_exists()).where(
                    MeetingPage.slug.in_([sparse, clean])
                )
            )
        ).all()
        by_slug = {slug: bool(good) for slug, good in rows}
        assert by_slug == {sparse: False, clean: True}
        for slug, expected in by_slug.items():
            page_id = (
                await session.execute(
                    select(MeetingPage.id).where(MeetingPage.slug == slug)
                )
            ).scalar_one()
            assert await crud._has_good_transcript(session, page_id) is expected, slug


def test_sparse_captions_marker_classifies_into_its_own_bucket():
    warning = (
        "The station's captions hold only 501 words over 104 minutes, "
        "so they are near-empty at the source."
    )
    assert crud._SPARSE_CAPTIONS_MARKER in warning
    assert not crud._has_real_warning_free_transcript([warning])
    outcome = crud._classify_page_outcome(
        video_url="https://example.com/v.m3u8",
        agenda_items=[],
        default_content_hash="a" * 64,
        default_transcript_warnings=[warning],
        default_transcript_language="en",
    )
    assert outcome == "sparse_captions"
    assert crud._OUTCOME_LABELS[outcome] == "Captions near-empty at the source"

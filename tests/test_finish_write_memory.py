"""The transcript-finishing write must not hold every version's full
segments at once (WO-1996, 2026-12-13: both cloud workers OOM-killed at
2 GB on the last chunk of Hamilton OH's 2026-08-12 council meeting, while
every step before the write measured under 0.5 GB).

Covers the two helpers that used to load every TranscriptVersion row of a
page: promote_transcript_version() (now one UPDATE) and
_page_segment_texts() (one version at a time, three fields kept). Same
isolated SQLite fixture DB as tests/test_list_pages_search.py.
"""

from sqlalchemy import select

from archive.db import crud
from archive.db.engine import async_session
from archive.db.models import MeetingPage, TranscriptVersion


def _payload(url: str) -> dict:
    return {
        "platform": "granicus",
        "source_url": url,
        "external_id": "granicus:" + url.rsplit("/", 1)[-1],
        "title": "Finish Write Memory Test Meeting",
        "date": "2026-01-01",
        "jurisdiction": "City of Search Test",
        "video_url": "https://example.com/v.m3u8",
        "video_format": "m3u8",
        "segments": [
            {
                "start": 0,
                "end": 1,
                "text": "first version text",
                "words": [{"word": "first", "start": 0, "end": 0.3}],
                "avg_logprob": -0.2,
            }
        ],
        "agenda_items": [],
        "transcript_language": "en",
        "transcript_warnings": [],
    }


async def _page_and_versions(session, url):
    page = (
        (
            await session.execute(
                select(MeetingPage).where(MeetingPage.source_url_normalized == url)
            )
        )
        .scalars()
        .first()
    )
    return page


async def test_promote_flips_flags_and_keeps_loaded_versions_in_step():
    url = "https://example.granicus.com/player/clip/finish-write-memory-promote"
    await crud.ingest_resolution(_payload(url), url)

    async with async_session() as session:
        page = await _page_and_versions(session, url)
        old = (
            (
                await session.execute(
                    select(TranscriptVersion).where(
                        TranscriptVersion.meeting_page_id == page.id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert old.is_default is True
        new = TranscriptVersion(
            meeting_page_id=page.id,
            language="en",
            source="transcribed",
            is_default=False,
            segments=[{"start": 0, "end": 1, "text": "second version text"}],
            transcript_warnings=[],
            content_hash="finish-write-memory-second",
        )
        session.add(new)
        await session.flush()
        await crud.promote_transcript_version(session, page.id, new.id)

        # Objects already in this session see the new flags without a
        # refresh -- the completion path reads them before committing.
        assert new.is_default is True
        assert old.is_default is False
        await session.commit()

    async with async_session() as session:
        flags = dict(
            (
                await session.execute(
                    select(TranscriptVersion.id, TranscriptVersion.is_default).where(
                        TranscriptVersion.meeting_page_id == page.id
                    )
                )
            ).all()
        )
    assert flags == {old.id: False, new.id: True}


async def test_page_segment_texts_keeps_only_corpus_fields_per_version():
    url = "https://example.granicus.com/player/clip/finish-write-memory-texts"
    await crud.ingest_resolution(_payload(url), url)

    async with async_session() as session:
        page = await _page_and_versions(session, url)
        session.add(
            TranscriptVersion(
                meeting_page_id=page.id,
                language="en",
                source="transcribed",
                is_default=False,
                segments=[{"start": 5, "end": 6, "text": "second", "words": []}],
                transcript_warnings=[],
                content_hash="finish-write-memory-texts-2",
            )
        )
        await session.flush()
        got = await crud._page_segment_texts(session, page.id)

    assert got == [
        [{"start": 0, "end": 1, "text": "first version text"}],
        [{"start": 5, "end": 6, "text": "second"}],
    ]


async def test_prune_script_keeps_default_newest_and_captions():
    """scripts/prune_transcript_versions.py (WO-1996): on a page with many
    near-copy Whisper versions it keeps the default, the newest N and any
    non-Whisper version, unlinks jobs from what it deletes, and leaves a
    dry run untouched. Synthetic rows; the shape is the real
    TranscriptVersion/TranscriptionJob schema."""
    from datetime import datetime, timedelta, timezone

    from archive.db.models import TranscriptionJob
    from scripts.prune_transcript_versions import prune_page, versions_to_delete

    url = "https://example.granicus.com/player/clip/finish-write-memory-prune"
    await crud.ingest_resolution(_payload(url), url)
    base = datetime(2026, 10, 1, tzinfo=timezone.utc)
    async with async_session() as session:
        page = await _page_and_versions(session, url)
        caption = (
            (
                await session.execute(
                    select(TranscriptVersion).where(
                        TranscriptVersion.meeting_page_id == page.id
                    )
                )
            )
            .scalars()
            .one()
        )
        caption.source = "sourced"
        whisper = []
        for i in range(8):
            v = TranscriptVersion(
                meeting_page_id=page.id,
                language="en",
                source="transcribed",
                is_default=False,
                segments=[{"start": 0, "end": 1, "text": f"copy {i}"}],
                transcript_warnings=[],
                content_hash=f"prune-{i}",
                created_at=base + timedelta(days=i),
            )
            session.add(v)
            whisper.append(v)
        await session.flush()
        await crud.promote_transcript_version(session, page.id, whisper[0].id)
        job = TranscriptionJob(
            meeting_page_id=page.id,
            requester_email="auto@example.com",
            status="failed",
            media_url="",
            media_kind="video",
            probed_duration_seconds=0,
            chunk_size_seconds=1,
            total_chunks=1,
            transcript_version_id=whisper[1].id,
        )
        session.add(job)
        await session.commit()
        page_id, ids = page.id, [v.id for v in whisper]
        caption_id, job_id = caption.id, job.id

    dry = await prune_page(page_id, keep_newest=3, apply=False)
    assert (dry["versions"], dry["delete"]) == (9, 4)

    done = await prune_page(page_id, keep_newest=3, apply=True)
    assert done["applied"] is True
    async with async_session() as session:
        left = set(
            (
                await session.execute(
                    select(TranscriptVersion.id).where(
                        TranscriptVersion.meeting_page_id == page_id
                    )
                )
            )
            .scalars()
            .all()
        )
        unlinked = await session.get(TranscriptionJob, job_id)
    # default (copy 0), newest 3 (copies 5-7), the caption version.
    assert left == {caption_id, ids[0], ids[5], ids[6], ids[7]}
    assert unlinked.transcript_version_id is None

    assert versions_to_delete([(1, True, "transcribed", base)], 5) == []

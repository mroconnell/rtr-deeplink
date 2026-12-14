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

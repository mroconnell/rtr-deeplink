"""WO-2042: "no sound" and "source no longer available" notes, and the rule
that stops the 30-day retries on those pages.

The pages behind this (WO-2040, measured 2026-12-18): 13 recordings silent
on every track at the source, 9 iQM2 pages whose host refuses the
connection, 8 other dead sources. Page shapes below follow the real ones:
an empty default version (segments [], what a silent job leaves) or no
version at all (what a never-readable source leaves). URLs are shape only,
never fetched.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from archive.db import crud
from archive.db.engine import async_session
from archive.db.models import MeetingPage

_NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def test_the_marker_strings_are_in_the_reader_warnings():
    assert crud._NO_SOUND_MARKER in crud.NO_SOUND_WARNING
    assert crud._SOURCE_UNAVAILABLE_MARKER in crud.SOURCE_UNAVAILABLE_WARNING
    # Not quality markers: the page simply has no transcript.
    for marker in crud._SOURCE_GONE_MARKERS:
        assert marker not in crud._NOT_GOOD_MARKERS


def test_the_wait_runs_180_days_from_the_later_of_marking_and_newest_job():
    marked = _NOW - timedelta(days=200)
    warnings = [crud.NO_SOUND_WARNING]
    assert not crud._source_gone_waiting(warnings, marked, None, _NOW)
    assert crud._source_gone_waiting(warnings, marked, _NOW - timedelta(days=10), _NOW)
    assert crud._source_gone_waiting(warnings, _NOW - timedelta(days=179), None, _NOW)
    assert not crud._source_gone_waiting([], _NOW, _NOW, _NOW)


def test_the_report_bucket_names_the_reason():
    outcome = crud._classify_page_outcome(
        video_url="https://MediaHTTP.IQM2.com/X/1_480.mp4",
        agenda_items=[{"title": "Call to order"}],
        default_content_hash=crud._EMPTY_CONTENT_HASH,
        default_transcript_warnings=[crud.SOURCE_UNAVAILABLE_WARNING],
        default_transcript_language=None,
    )
    assert outcome == "source_gone"
    assert "source_gone" in crud._OUTCOME_LABELS and "source_gone" in crud._OUTCOME_RANK


def _payload(key: str, video_url: str) -> dict:
    return {
        "platform": "iqm2",
        "source_url": f"https://wo2042{key}.iqm2.com/Citizens/SplitView.aspx?MeetingID=1",
        "external_id": f"iqm2:wo2042-{key}",
        "title": "Town Council Regular Meeting",
        "date": "2020-01-21",
        "jurisdiction": "Fort Myers Beach, FL",
        "video_url": video_url,
        "video_format": "mp4",
        "segments": [],
        "agenda_items": [],
        "transcript_language": None,
        "transcript_warnings": [],
    }


async def _marked_page(key: str, warning: str) -> tuple[str, int]:
    payload = _payload(key, f"https://MediaHTTP.IQM2.com/WO2042{key}/1548_480.mp4")
    await crud.ingest_resolution(payload, payload["source_url"])
    slug = (await crud.lookup_page_for_url(payload["source_url"]))["slug"]
    await crud.record_youtube_video_status(slug=slug, transcript_marker=warning)
    async with async_session() as session:
        page_id = (
            await session.execute(
                select(MeetingPage.id).where(MeetingPage.slug == slug)
            )
        ).scalar_one()
    return slug, page_id


async def _sql_waiting(page_id: int, now: datetime) -> bool:
    async with async_session() as session:
        return bool(
            (
                await session.execute(
                    select(crud._source_gone_waiting_exists(now)).where(
                        MeetingPage.id == page_id
                    )
                )
            ).scalar()
        )


async def test_a_marked_page_is_skipped_by_every_candidate_search():
    slug, page_id = await _marked_page("a", crud.SOURCE_UNAVAILABLE_WARNING)
    now = datetime.now(timezone.utc)

    # Raw SQL (the cloud worker's single and second-chance searches).
    assert await _sql_waiting(page_id, now)
    assert not await _sql_waiting(page_id, now + timedelta(days=181))
    # Python (the local batch list and the dashboard's resting view).
    async with async_session() as session:
        assert await crud._in_auto_transcription_cooldown(session, page_id)
        detail = await crud._resting_detail(session, page_id)
    assert detail["rule"] == "source_gone"
    listed = await crud.list_transcription_backlog_candidates()
    assert slug not in {c["slug"] for c in listed}
    resting = await crud.list_transcription_backlog_candidates(include_resting=True)
    assert slug in {c["slug"] for c in resting}


async def test_a_new_video_file_clears_the_note_but_a_new_signature_does_not():
    slug, page_id = await _marked_page("b", crud.NO_SOUND_WARNING)
    base = "https://MediaHTTP.IQM2.com/WO2042b/1548_480.mp4"

    payload = _payload("b", base + "?token=fresh")
    await crud.ingest_resolution(payload, payload["source_url"])
    assert await _sql_waiting(page_id, datetime.now(timezone.utc))

    payload = _payload("b", "https://archive-video.granicus.com/wo2042b/new.mp4")
    await crud.ingest_resolution(payload, payload["source_url"])
    assert not await _sql_waiting(page_id, datetime.now(timezone.utc))
    page = await crud.get_page_by_slug(slug)
    default = next(v for v in page["versions"] if v["is_default"])
    assert default["transcript_warnings"] == []


async def test_an_empty_re_check_keeps_the_no_sound_note():
    # A silent recording re-checked after 180 days finds no speech again:
    # the new empty version keeps the note, so the page waits another 180.
    url = "https://wo2042c.granicus.com/MediaPlayer.php?clip_id=1"
    payload = {**_payload("c", "https://archive-stream.granicus.com/x/c.mp4")}
    payload.update(platform="granicus", source_url=url, external_id="granicus:wo2042c")
    job = await crud.create_transcription_job(
        payload=payload,
        input_url_normalized=url,
        requester_email="wo2042c@example.com",
        media_url="https://archive-stream.granicus.com/x/c.mp4",
        media_kind="video",
        probed_duration_seconds=900,
        chunk_size_seconds=900,
        skip_confirmation=True,
    )
    await crud.record_youtube_video_status(
        slug=job["meeting_page_slug"], transcript_marker=crud.NO_SOUND_WARNING
    )
    claim = await crud.claim_next_chunk()
    assert claim["job_id"] == job["job_id"]
    result = await crud.report_chunk_result(
        job["job_id"], success=True, shifted_segments=[]
    )
    assert result["status"] == "completed"
    page = await crud.get_page_by_slug(job["meeting_page_slug"])
    default = next(v for v in page["versions"] if v["is_default"])
    assert default["id"] == result["transcript_version_id"]
    assert default["transcript_warnings"] == [crud.NO_SOUND_WARNING]

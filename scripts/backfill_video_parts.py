"""Backfill `meeting_pages.video_parts` for meetings recorded as several
video files, so their pages play every file in order and deep links past
the first file work.

Why (2026-12-09): WO-79 taught transcription to stitch a Swagit meeting
published as per-agenda-item clips (Yolo County CA, White Plains NY,
Apple Valley MN). The transcript covers the whole meeting, but the page
stored only the first clip, so a transcript line from clip 2 seeked past
the end of clip 1. `MeetingPage.video_parts` now holds the list of files,
and meeting_page.js plays them in a row.

Where the list comes from. Each multi-clip transcription job froze a
chunk plan (`transcription_jobs.chunk_plan`) that already measured every
clip: its address, where it starts in meeting time and how long it is.
`crud.video_parts_from_chunk_plan()` turns that into the page's list. No
government site, video host or YouTube is contacted.

Pages it cannot fill. A page that carries swagit.py's "This meeting is
split into N separate video segments" warning but never had a multi-clip
job has no measurements here. The script counts those. They fill on their
next re-ingest (the resolver sends `video_segments`), for example with
`scripts/backfill_archived_pages.py --platform swagit --dry-run` first.
The page player reads each file's length itself when it is not stored.

Same safety properties as the other in-DB backfills here: dry run by
default (`--apply` writes), **commit per row**, and **skip rows already
set**, so a re-run only touches pages still without parts.

Run it from the Archive service's Render Shell, not from a laptop against
the production database (CLAUDE.md's standing decision).

Usage (from the repo root, with DATABASE_URL set to the Archive database):
    python scripts/backfill_video_parts.py                 # dry run
    python scripts/backfill_video_parts.py --limit 20      # dry run, first 20
    python scripts/backfill_video_parts.py --apply
"""

import argparse
import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MULTI_CLIP_WARNING_PREFIX = "This meeting is split into "


def newest_parts_by_page(job_rows) -> dict[int, list[dict]]:
    """{page_id: parts} from (page_id, chunk_plan) rows ordered newest job
    first. The newest job whose plan names two or more files wins."""
    from archive.db.crud import video_parts_from_chunk_plan

    found: dict[int, list[dict]] = {}
    for page_id, chunk_plan in job_rows:
        if page_id in found:
            continue
        parts = video_parts_from_chunk_plan(chunk_plan)
        if parts:
            found[page_id] = parts
    return found


def has_split_warning(video_warnings) -> bool:
    return any(
        isinstance(w, str) and w.startswith(MULTI_CLIP_WARNING_PREFIX)
        for w in (video_warnings or [])
    )


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write. Without it this only reports (the default).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only write (or report) the first N pages found, by id",
    )
    args = parser.parse_args()

    load_dotenv()

    from sqlalchemy import select

    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptionJob

    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"video_parts backfill -- {mode}")

    async with async_session() as session:
        # Python-side emptiness check, never `IS NOT NULL`: an ordinary
        # job's chunk_plan is stored as JSON `null`, not SQL NULL (see
        # TranscriptionJob.chunk_plan's comment).
        job_rows = (
            await session.execute(
                select(TranscriptionJob.meeting_page_id, TranscriptionJob.chunk_plan)
                .where(TranscriptionJob.chunk_plan.is_not(None))
                .order_by(TranscriptionJob.created_at.desc())
            )
        ).all()
        parts_by_page = newest_parts_by_page(
            (page_id, plan) for page_id, plan in job_rows if plan
        )
        page_rows = (
            await session.execute(
                select(
                    MeetingPage.id,
                    MeetingPage.slug,
                    MeetingPage.video_parts,
                    MeetingPage.video_warnings,
                ).order_by(MeetingPage.id.asc())
            )
        ).all()

    already_set = 0
    to_fill = []
    warned_without_plan = []
    for page_id, slug, video_parts, video_warnings in page_rows:
        if video_parts:
            if page_id in parts_by_page or has_split_warning(video_warnings):
                already_set += 1
            continue
        if page_id in parts_by_page:
            to_fill.append((page_id, slug, parts_by_page[page_id]))
        elif has_split_warning(video_warnings):
            warned_without_plan.append(slug)

    if args.limit:
        to_fill = to_fill[: args.limit]

    written = 0
    for page_id, slug, parts in to_fill:
        total = parts[-1]["start"] + parts[-1]["duration"]
        print(f"  {slug}: {len(parts)} parts, {total / 60:.0f} min")
        if not args.apply:
            continue
        # Commit per row: a kill mid-run leaves a consistent partial
        # state, and a re-run skips every page this already filled.
        async with async_session() as write_session:
            page = await write_session.get(MeetingPage, page_id)
            if page is None or page.video_parts:
                continue
            page.video_parts = parts
            await write_session.commit()
            written += 1

    print("")
    print(f"  Pages with a multi-file chunk plan        : {len(parts_by_page)}")
    print(f"  Already have parts                         : {already_set}")
    label = "Filled" if args.apply else "Would fill"
    print(f"  {label:<43}: {written if args.apply else len(to_fill)}")
    print(f"  Split warning but no chunk plan (not filled): {len(warned_without_plan)}")
    for slug in warned_without_plan[:20]:
        print(f"    {slug}")
    if len(warned_without_plan) > 20:
        print(f"    ... and {len(warned_without_plan) - 20} more")

    if not args.apply:
        print("")
        print("  DRY RUN -- nothing written. Re-run with --apply to commit.")


if __name__ == "__main__":
    asyncio.run(main())

"""Delete near-copy Whisper transcript versions on named Archive pages
(WO-1996, Ryan's yes 2026-12-13: "Delete, keep default + newest 5").

Why. Page 4787 (Portage MI council 8-11-2026) had 1,569 transcript
versions and page 4790 (Hamilton OH council 8-12-26) 1,197, nearly all our
own Whisper runs of the same meeting from the WO-1981 re-queue loop. No
other page had more than 20. Reading them all ran both 2 GB transcription
workers out of memory (BACKLOG_DONE.md WO-1996).

What it keeps on each page:
  * the default version;
  * the `--keep-newest` newest of our own versions (default 5);
  * every version not made by our own transcription (`source` other than
    "transcribed"), so a government's captions are never touched.
Everything else is deleted. A TranscriptionJob that points at a deleted
version gets `transcript_version_id = NULL` first (the only foreign key to
`transcript_versions`). Then the page's search corpus and highlight are
rebuilt from what is left.

**Dry run by default.** A bare run only prints what it would delete.
`--apply` writes. One transaction per page, so stopping mid-run leaves each
page either untouched or done.

Run it from the Archive service's Render Shell (rtr-deeplink-archive),
never from a laptop against the production database, and only after the
WO-1996 code is deployed there:

    python scripts/prune_transcript_versions.py --page-id 4787 --page-id 4790
    python scripts/prune_transcript_versions.py --page-id 4787 --page-id 4790 --apply
"""

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_KEEP_NEWEST = 5
# Rows per DELETE / UPDATE statement.
_BATCH = 200


def versions_to_delete(rows: list, keep_newest: int) -> list:
    """Ids to delete from one page's `rows` of
    (id, is_default, source, created_at). Pure, so it is tested without a
    database."""
    ours = [r for r in rows if r[2] == "transcribed"]
    newest = sorted(ours, key=lambda r: (r[3], r[0]), reverse=True)[:keep_newest]
    keep = {r[0] for r in newest}
    keep |= {r[0] for r in rows if r[1]}
    keep |= {r[0] for r in rows if r[2] != "transcribed"}
    return sorted(r[0] for r in rows if r[0] not in keep)


async def prune_page(page_id: int, *, keep_newest: int, apply: bool) -> dict:
    from sqlalchemy import delete, select, update

    from archive.db import crud
    from archive.db.engine import async_session
    from archive.db.models import MeetingPage, TranscriptionJob, TranscriptVersion

    async with async_session() as session:
        page = await session.get(MeetingPage, page_id)
        if page is None:
            return {"page_id": page_id, "error": "no such page"}
        rows = (
            await session.execute(
                select(
                    TranscriptVersion.id,
                    TranscriptVersion.is_default,
                    TranscriptVersion.source,
                    TranscriptVersion.created_at,
                ).where(TranscriptVersion.meeting_page_id == page_id)
            )
        ).all()
        doomed = versions_to_delete([tuple(r) for r in rows], keep_newest)
        result = {
            "page_id": page_id,
            "slug": page.slug,
            "versions": len(rows),
            "delete": len(doomed),
            "keep": len(rows) - len(doomed),
        }
        if not apply or not doomed:
            return result
        for i in range(0, len(doomed), _BATCH):
            batch = doomed[i : i + _BATCH]
            await session.execute(
                update(TranscriptionJob)
                .where(TranscriptionJob.transcript_version_id.in_(batch))
                .values(transcript_version_id=None)
                .execution_options(synchronize_session=False)
            )
            await session.execute(
                delete(TranscriptVersion)
                .where(TranscriptVersion.id.in_(batch))
                .execution_options(synchronize_session=False)
            )
        await crud._refresh_search_corpus(session, page)
        await session.commit()
        result["applied"] = True
        return result


async def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--page-id", type=int, action="append", required=True)
    parser.add_argument("--keep-newest", type=int, default=DEFAULT_KEEP_NEWEST)
    parser.add_argument(
        "--apply", action="store_true", help="Write. Default: report only."
    )
    args = parser.parse_args(argv)
    if args.keep_newest < 1:
        parser.error("--keep-newest must be at least 1")

    load_dotenv()
    for page_id in args.page_id:
        result = await prune_page(
            page_id, keep_newest=args.keep_newest, apply=args.apply
        )
        print(result)
    if not args.apply:
        print("Dry run: nothing deleted. Re-run with --apply to delete.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

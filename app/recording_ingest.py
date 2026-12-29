"""Add one found recording to the Archive, for rtr-upcoming (WO-2081).

rtr-upcoming's nightly search finds that a government now offers the video of a
past meeting. It sends the meeting's page here with the government's id, and
this module does what rtr-discovery's `upcoming-walk` does on a Mac today:

  * a YouTube or Vimeo video gets no Archive page. The answer is a link to the
    video (Ryan, 2026-12-26, WO-2054), and neither site is asked anything;
  * any other video is resolved and added to the Archive, with captions
    (tier 1) or without (tier 3, the worker transcribes it);
  * nothing playable is an ordinary answer, "no_video". The search tries again
    the next night.

One request in, one meeting page opened. It never lists or searches a site.
"""

import asyncio
from typing import Optional

from . import archive_client
from .platforms.base import (
    CalendarPageError,
    UnsupportedPlatformError,
    detect_platform,
    get_finder,
)
from .platforms.external_video import no_external_video_requests
from .platforms.vimeo import canonical_video_url, parse_vimeo_video
from .platforms.youtube_ids import extract_video_id
from .utils.url_normalize import normalize_url

RESOLVE_TIMEOUT_SECONDS = 120


def external_link(*urls: Optional[str]) -> Optional[str]:
    """The public YouTube or Vimeo address named by one of `urls`, or None."""
    for url in filter(None, urls):
        video_id = extract_video_id(url)
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
        parsed = parse_vimeo_video(url)
        if parsed:
            return canonical_video_url(*parsed)
    return None


def _link(url: str) -> dict:
    return {"status": "link", "tier": 2, "url": url, "slug": None}


def _no_video(detail: str) -> dict:
    return {"status": "no_video", "detail": detail[:300]}


async def archive_recording(
    url: str, gov_id: str, *, title: Optional[str] = None, date: Optional[str] = None
) -> dict:
    """`{"status": ...}`:

    link      tier 2, `url` is the YouTube or Vimeo video
    archived  tier 1 or 3, `url` is the path of the Archive page
    no_video  the page has no playable video yet, or could not be read
    refused   the Archive would not file it under this government
    failed    the Archive did not answer
    """
    link = external_link(url)
    if link:
        return _link(link)

    try:
        finder = get_finder(detect_platform(url))
        with no_external_video_requests():
            result = await asyncio.wait_for(
                finder.resolve(url), timeout=RESOLVE_TIMEOUT_SECONDS
            )
    except (UnsupportedPlatformError, CalendarPageError) as e:
        return _no_video(f"{type(e).__name__}: {e}")
    except asyncio.TimeoutError:
        return _no_video("timeout")
    except Exception as e:
        return _no_video(f"{type(e).__name__}: {e}")

    if not result.video_url:
        return _no_video("; ".join(result.video_warnings) or "no video on the page")
    link = external_link(result.video_url)
    if link:
        return _link(link)
    if result.video_format in ("youtube", "vimeo"):
        return _no_video("a YouTube or Vimeo player that names no single video")

    # rtr-upcoming matched this page to one meeting by its date, so its date
    # beats one the page may have taken from the upload.
    result.date = date or result.date
    result.title = result.title or title
    status, answer = await archive_client.ingest(
        {**result.model_dump(), "gov_id": gov_id}, normalize_url(url)
    )
    if status in (400, 409):
        return {"status": "refused", "detail": str(answer.get("detail", ""))[:300]}
    if status != 200 or not answer.get("slug"):
        return {"status": "failed", "detail": f"Archive answered {status}"}
    return {
        "status": "archived",
        "tier": 1 if result.segments else 3,
        "url": answer["url"],
        "slug": answer["slug"],
        "created": bool(answer.get("created")),
    }

"""Fetch missing Vimeo transcripts from a residential/office IP and push
them into the Archive.

Why this exists (WO-1147, 2026-09-27; see BACKLOG.md's "Vimeo blocks
Render" entry): as of 2026-09-26, Render's own cloud IP gets a challenge
page (HTTP 401) on every Vimeo caption fetch, the same structural problem
YouTube has always had for this service. `app/platforms/vimeo.py`'s
`VimeoAssetFinder.resolve_video_id()` still works fine from an ordinary
residential/office IP (confirmed live 2026-09-27), so this module gives
Vimeo the same "local machine reads it, pushes to the Archive" treatment
scripts/fetch_youtube_transcripts.py already gives YouTube -- consuming
GET /internal/transcript-wanted?platform=vimeo and pushing results back
through the normal POST /internal/ingest every other transcript already
goes through.

Why this is a SEPARATE, SIMPLER module rather than a Vimeo branch inside
fetch_youtube_transcripts.py, and why it has no CLI `main()`/argparse the
way that file does: fetch_youtube_transcripts.py is also run daily,
standalone, via launchd (see docs/YOUTUBE_DRIP_RUNBOOK.md and that
script's own module docstring) specifically to work around
youtube-transcript-api's own IP-block history, independent of whether
scripts/youtube_drip.py's tick loop is even running. Vimeo has no such
standalone need -- there is no separate library here with its own
block-history to chase, no permanent-failure taxonomy to classify beyond
"has captions" / "doesn't" / "the request itself was challenged", and no
reason to run this off the drip's own schedule. This module exists purely
to be imported by scripts/youtube_drip.py's `lane_vimeo` (see that file),
the same way fetch_youtube_transcripts.py's own functions are already
reused by its `lane_captions`. A minimal `if __name__ == "__main__":`
block is deliberately not included.

Vimeo's own resolve is a single local async call
(`VimeoAssetFinder.resolve_video_id()`) rather than a separate library with
its own request budget, so there is no per-request rate-limit backoff
ladder here the way fetch_youtube_transcripts.py's
RATE_LIMIT_BACKOFF_SECONDS has -- a real Vimeo challenge is detected via
`classify_vimeo_block()` below (by watching this module's own logger for
the exact log line `app/platforms/vimeo.py` already emits on a real
challenge).

WO-1997 (Ryan, 2026-12-14): a human check on ONE video no longer pauses
the whole lane. It follows the video's owner, not this Mac's address
(Salisbury NC and Covington were gated while San Diego County opened
normally), so it is handled per item -- see `process_one()`:

1. robots.txt first. The player URL (and, failing that, the plain
   vimeo.com URL of the same video) is checked against its host's
   robots.txt, read with the repo's own user agent and cached a day. If
   every path is disallowed the page comes back `robots_disallowed` and
   the lane files it in its own queue.
2. Captions the resolve did read are kept, gate or no gate. Before this
   change a 401 on the plain fetch threw away captions the headless
   browser had just read.
3. A gated video with no captions comes back `needs_audio`; the lane
   hands it to its own Vimeo Whisper budget. Since WO-2021 that holds
   when the headless browser got the check too (`gated_routes: "both"`).
4. Only HTTP 429 (Vimeo rate-limiting this address) is still `blocked`,
   which pauses the lane.

Never: solving, clicking or waiting out a challenge, stealth plugins,
rotating addresses or faking identity. An ordinary headless browser that
the host chooses to serve is fine.
"""

import logging
import re
from typing import List, Optional, Tuple

import aiohttp

from app.platforms.vimeo import (
    _NO_CAPTIONS_WARNING,
    VIMEO_NO_CAPTIONS_CONFIRMED_MARKER,
    VimeoAssetFinder,
    canonical_video_url,
    embed_url,
    parse_vimeo_video,
)
from app.utils import robots_check
from scripts.fetch_youtube_transcripts import (
    _base_url,
    _headers,
    _ingest,
    _promote,
    _record_video_status,
)

# The exact substring app/platforms/vimeo.py's own
# `_fetch_captions_via_player_page_directly()` logs when the plain-fetch
# route's player-page GET is met with a real challenge (401/403/429) --
# see that method's `_log_caption_fallback(video_id, f"plain-fetch route:
# player page returned a challenge (HTTP {status})")` call. Matched
# case-insensitively, as a substring, not the whole message -- the message
# also names the HTTP status, which this doesn't need to know.
_CHALLENGE_LOG_SUBSTRING = "challenge"

INGEST_TIMEOUT = aiohttp.ClientTimeout(total=65)


async def _get_wanted(session: aiohttp.ClientSession) -> List[dict]:
    """GET /internal/transcript-wanted?platform=vimeo -- the Vimeo sibling
    of fetch_youtube_transcripts._get_wanted(), same response shape (a
    list of dicts with slug/title/platform/external_id/
    source_url_normalized/video_url -- see
    crud.list_youtube_pages_missing_transcripts()'s own docstring for why
    Vimeo pages return this identically)."""
    async with session.get(
        f"{_base_url()}/internal/transcript-wanted",
        headers=_headers(),
        params={"platform": "vimeo"},
        timeout=INGEST_TIMEOUT,
    ) as response:
        if response.status != 200:
            text = await response.text()
            raise RuntimeError(
                f"transcript-wanted?platform=vimeo failed ({response.status}): {text[:300]}"
            )
        data = await response.json()
        return data.get("pages", [])


def classify_vimeo_block(log_messages: List[str]) -> bool:
    """True if any of `log_messages` (text captured off the
    "rtr_deeplink.vimeo" logger during a `resolve_video_id()` call, see
    `process_one()` below) carries a real Vimeo challenge signal --
    app/platforms/vimeo.py's own `_log_caption_fallback()` line for the
    plain-fetch route hitting a 401/403/429 challenge,
    "player page returned a challenge (HTTP {status})". Case-insensitive
    substring match, since the exact status code varies.

    WO-1997 closed the old gap here: a headless render that gets a
    challenge page now logs "headless route: player page returned a
    challenge" instead of "no <track> element found", so it is caught too.
    `process_one()` itself uses `challenge_kinds()`, which also tells a
    lane-wide 429 apart from the per-video human check."""
    return any(_CHALLENGE_LOG_SUBSTRING in (msg or "").lower() for msg in log_messages)


# WO-1997: which challenge it was. The plain route's message names the HTTP
# status ("... returned a challenge (HTTP 401)"); a 429 is Vimeo
# rate-limiting this address (every video, so the lane pauses), anything
# else is the per-video human check. The headless route's own message
# ("headless route: player page returned a challenge") names no status.
_CHALLENGE_STATUS_RE = re.compile(r"challenge \(http (\d+)\)")
_RATE_LIMIT_STATUS = "429"
_HEADLESS_CHALLENGE = "headless route: player page returned a challenge"
ROBOTS_MAX_AGE_SECONDS = 24 * 3600


def challenge_kinds(log_messages: List[str]) -> Tuple[bool, bool, bool]:
    """(rate_limited, gated, headless_gated) from the captured log lines.
    `rate_limited`: a 429 on the plain route -- lane-wide. `gated`: any other
    challenge (the per-video human check). `headless_gated`: the headless
    render got the check too, so no polite route is left today."""
    rate_limited = gated = headless_gated = False
    for msg in log_messages:
        low = (msg or "").lower()
        if _CHALLENGE_LOG_SUBSTRING not in low:
            continue
        if _HEADLESS_CHALLENGE in low:
            headless_gated = gated = True
            continue
        m = _CHALLENGE_STATUS_RE.search(low)
        if m and m.group(1) == _RATE_LIMIT_STATUS:
            rate_limited = True
        else:
            gated = True
    return rate_limited, gated, headless_gated


async def _robots_allowed(url: str) -> bool:
    """robots.txt for `url`'s host, read with the repo's own user agent
    (app/utils/robots_check.py) and re-read once a day. Unreadable counts as
    allowed, the repo-wide rule (RFC 9309)."""
    allowed, _rule = await robots_check.check_url(
        url, max_age_seconds=ROBOTS_MAX_AGE_SECONDS
    )
    return allowed


async def polite_paths(
    video_id: str, privacy_hash: Optional[str]
) -> Tuple[Optional[str], List[str]]:
    """(the first allowed URL, the ones robots.txt disallows before it), in
    the order the adapter would use them: the player page it actually
    fetches, then the plain vimeo.com page of the same video."""
    disallowed: List[str] = []
    for url in (
        embed_url(video_id, privacy_hash),
        canonical_video_url(video_id, privacy_hash),
    ):
        if await _robots_allowed(url):
            return url, disallowed
        disallowed.append(url)
    return None, disallowed


# Both routes must positively agree before a page is marked "no captions"
# for good (WO-1147 review, 2026-09-27): the plain fetch loaded the player
# page and found no text tracks, AND the headless browser loaded it and
# found no <track>. Anything else -- no browser, a timeout, an exception,
# a challenge on either route -- means we could not look, so the page is
# retried later instead of being settled wrongly. Strings are the real
# `_log_caption_fallback()` reasons in app/platforms/vimeo.py.
_PLAIN_ROUTE_NO_TRACKS = "plain-fetch route: no window.playerConfig text_tracks found"
_HEADLESS_ROUTE_NO_TRACK = "no <track> element found on player page"
_COULD_NOT_LOOK = (
    "challenge",
    "no headless browser available",
    "timed out",
    "raised",
    "returned http",
    "body was empty",
)


def confirmed_no_captions(log_messages: List[str]) -> bool:
    """True only when both caption routes looked and found nothing."""
    low = [(m or "").lower() for m in log_messages]
    if any(bad in m for m in low for bad in _COULD_NOT_LOOK):
        return False
    return any(_PLAIN_ROUTE_NO_TRACKS.lower() in m for m in low) and any(
        _HEADLESS_ROUTE_NO_TRACK.lower() in m for m in low
    )


class _CapturingHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def process_one(
    session: aiohttp.ClientSession, page: dict, *, dry_run: bool
) -> dict:
    """Returns {"slug", "status", "detail"}. `status` is one of
    "ingested" | "skipped" (no-captions marker recorded) | "failed" |
    "retry_later" (robots.txt allows only a page nothing reads yet; the
    lane defers it) | "blocked" (HTTP 429: pause the lane) |
    "robots_disallowed" (every path to the video is disallowed; nothing
    fetched) | "needs_audio" (the human check on this video and no
    captions read: hand it to the Vimeo Whisper path; with
    "gated_routes": "both" when the headless browser got it too). See the module
    docstring (WO-1997) for why a human check is per item, not lane-wide.
    Nothing is marked on the page itself for a challenge."""
    slug = page.get("slug", "?")
    parsed = parse_vimeo_video(page.get("video_url") or "")
    if parsed is None:
        return {
            "slug": slug,
            "status": "failed",
            "detail": f"no Vimeo video id in video_url={page.get('video_url')!r}",
        }
    video_id, privacy_hash = parsed

    # WO-1997: robots.txt first, before any request to the video itself.
    path, disallowed = await polite_paths(video_id, privacy_hash)
    if path is None:
        return {
            "slug": slug,
            "status": "robots_disallowed",
            "detail": "robots.txt disallows every path to this video: "
            + ", ".join(disallowed),
        }
    if disallowed:
        # The player page (the only page the adapter reads captions from) is
        # disallowed but the plain vimeo.com page is not. Nothing reads that
        # page yet, so try again later rather than fetch a disallowed URL.
        return {
            "slug": slug,
            "status": "retry_later",
            "detail": f"robots.txt disallows {disallowed[0]}; {path} is allowed "
            "but nothing reads that page yet (retried later)",
        }

    logger = logging.getLogger("rtr_deeplink.vimeo")
    handler = _CapturingHandler()
    logger.addHandler(handler)
    try:
        try:
            resolved = await VimeoAssetFinder.resolve_video_id(
                video_id,
                privacy_hash=privacy_hash,
                source_url=page.get("source_url_normalized"),
            )
        except Exception as e:
            # resolve_video_id() itself shouldn't normally raise (its own
            # docstring), but a network error at the oEmbed-fetch layer
            # (plain aiohttp) is still a real possibility worth not
            # trusting blindly.
            return {
                "slug": slug,
                "status": "failed",
                "detail": f"{type(e).__name__}: {str(e)[:200]}",
            }
    finally:
        logger.removeHandler(handler)

    rate_limited, gated, headless_gated = challenge_kinds(handler.messages)
    first_challenge = next(
        (m for m in handler.messages if _CHALLENGE_LOG_SUBSTRING in (m or "").lower()),
        "",
    )

    # WO-1997: captions the resolve DID read are kept, whatever the plain
    # route met. Before this, a 401 on the plain fetch threw away captions
    # the headless browser had just read.
    if resolved.segments:
        if dry_run:
            return {
                "slug": slug,
                "status": "skipped",
                "detail": f"[dry-run] would push {len(resolved.segments)} segments",
            }
        payload = {
            "platform": page["platform"],
            "source_url": page["source_url_normalized"],
            "external_id": page.get("external_id"),
            "video_url": page.get("video_url"),
            "video_format": "vimeo",
            "segments": [s.model_dump() for s in resolved.segments],
            "transcript_language": resolved.transcript_language,
        }
        response = await _ingest(session, payload, page["source_url_normalized"])
        page_url = response.get("url", "")
        version_id = response.get("version_id")
        promote_detail = ""
        if version_id is not None:
            # A fresh, genuinely-fetched real Vimeo caption track is
            # unconditionally more trustworthy than whatever's already
            # flagged bad on the page (the same reasoning
            # fetch_youtube_transcripts._promote()'s own docstring gives
            # for YouTube) -- always promote and clear stale warnings,
            # never gate this behind a flag.
            await _promote(session, response.get("slug", slug), version_id)
            promote_detail = " (promoted to default)"
        gate_note = (
            " (plain fetch got the human check; the headless browser read them)"
            if gated
            else ""
        )
        return {
            "slug": slug,
            "status": "ingested",
            "detail": (
                f"{len(resolved.segments)} segments "
                f"(language={resolved.transcript_language}) -> {page_url}"
                f"{promote_detail}{gate_note}"
            ),
        }

    if rate_limited:
        # Lane-wide: Vimeo is rate-limiting this address, not gating a video.
        return {"slug": slug, "status": "blocked", "detail": first_challenge}
    if headless_gated:
        # Both routes got the check and no captions were read. WO-2021
        # (Ryan's WO-1997 decision, step 4): hand it to the Vimeo Whisper
        # path once, like a plain-route check. Before WO-2021 this was
        # "retry_later", and the caption lane asked Vimeo for the same
        # video every 4-8 hours (2026-12-14/15: 59 FAILED turns on
        # 21 videos, every one challenged again). The Whisper path makes
        # one ordinary headless render; if Vimeo challenges that too, the
        # job fails and the drip does not try the video again.
        return {
            "slug": slug,
            "status": "needs_audio",
            "gated_routes": "both",
            "detail": "human check on both the plain fetch and the headless "
            f"browser, no captions read: {first_challenge}",
        }
    if gated:
        return {
            "slug": slug,
            "status": "needs_audio",
            "detail": "human check on the plain fetch, no captions read: "
            f"{first_challenge}",
        }

    # No segments, and not blocked -- a confirmed real "this video has no
    # captions" outcome (resolve_video_id() sets its own _NO_CAPTIONS_
    # WARNING onto transcript_warnings in exactly this case; checked via
    # membership rather than re-deriving the string).
    no_captions = _NO_CAPTIONS_WARNING in (
        resolved.transcript_warnings or []
    ) and confirmed_no_captions(handler.messages)
    if not no_captions:
        # Some other warning path (e.g. the domain-restricted-embed case)
        # -- not a confirmed no-captions outcome, so don't record a
        # permanent marker for it.
        return {
            "slug": slug,
            "status": "failed",
            "detail": f"no segments and not a confirmed no-captions outcome "
            f"(retried later): {resolved.transcript_warnings!r}; "
            f"routes: {handler.messages!r}",
        }

    if dry_run:
        return {
            "slug": slug,
            "status": "skipped",
            "detail": "[dry-run] would record permanent no-captions marker",
        }
    recorded = await _record_video_status(
        session, slug, transcript_marker=VIMEO_NO_CAPTIONS_CONFIRMED_MARKER
    )
    outcome = (
        "will never be re-queued"
        if recorded
        else "FAILED TO RECORD marker, will be retried tomorrow"
    )
    return {
        "slug": slug,
        "status": "skipped",
        "detail": f"recorded permanent no-captions marker -- {outcome}",
    }

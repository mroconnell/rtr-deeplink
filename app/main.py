import asyncio
import csv
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import quote, urlparse

import aiohttp
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Header, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from svix.webhooks import Webhook

load_dotenv()


def _init_sentry() -> None:
    """No-op when SENTRY_DSN unset, same degrade pattern as Clerk/
    ARCHIVE_INGEST_TOKEN elsewhere in this codebase -- Sentry is opt-in
    infra, not a hard dependency. Called before the FastAPI app is
    constructed so its ASGI auto-instrumentation (unhandled-exception
    capture on every route) attaches; the SDK's default logging
    integration also means every existing logger.exception()/
    logger.error() call in this codebase starts reporting to Sentry with
    no per-call-site changes needed. traces_sample_rate=0 -- performance
    tracing isn't what this is for, and it's a separate (metered) Sentry
    quota from error events."""
    dsn = os.environ.get("SENTRY_DSN", "")
    if not dsn:
        return
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        traces_sample_rate=0,
    )


_init_sentry()

from . import archive_client, recording_ingest, reporting
from .db import crud
from .db.engine import init_models
from .platforms import register_all_finders
from .platforms.base import (
    detect_platform,
    get_finder,
    CalendarPageError,
    UnsupportedPlatformError,
)
from .platforms.headless_browser import warm_up as warm_up_headless_browser
from .platforms.lanes import wrong_lane_reason
from .platforms.media_probe import (
    chunk_size_seconds_for_platform,
    is_plausible_meeting_duration,
    probe_duration_and_chunk_plan,
    transcription_media_url,
)
from .platforms.models import ResolvedMeeting
from .platforms.vimeo import parse_vimeo_video
from .platforms.youtube import YouTubeAssetFinder
from .platforms.youtube_ids import extract_video_id as extract_youtube_video_id
from .utils.cache_static import RevalidatingStaticFiles
from .utils.clerk_auth import clerk_frontend_api_url, get_clerk_user_id
from .utils.jurisdiction_enrich import finalize_jurisdiction
from .utils.meeting_dates import best_meeting_date
from .utils.url_guard import BlockedURLError, check_destination
from .utils.url_normalize import normalize_url

logger = logging.getLogger("rtr_deeplink.db")

APP_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await init_models()
    except Exception:
        # A down/misconfigured DB must never stop the app from serving --
        # it just means caching/reporting silently no-ops (see `safe()`).
        logger.exception(
            "Failed to initialize DB models at startup; continuing without persistence."
        )
    # ARCHIVE_BASE_URL is dashboard-managed (`sync: false` in render.yaml),
    # so a bad value can only ever be caught at runtime. Surfacing it here
    # puts it in the deploy log once, instead of leaving it to be inferred
    # from a pile of per-request proxy failures -- which is how the
    # 2026-08-22 window was actually found, days later, via Sentry.
    archive_misconfigured = archive_client.configuration_problem()
    if archive_misconfigured:
        logger.error(archive_misconfigured)
    try:
        # Launches (and, if needed, self-heals) the shared Chromium
        # instance Minneapolis LIMS/SLC's adapters use, once, at startup
        # -- so the real ~1-2s cold-launch cost (and a broken install)
        # land in deploy logs before any real visitor hits it, not on a
        # random future request. Same "log and keep serving" pattern as
        # init_models() above -- these two platforms failing to warm up
        # must never stop the other ~10 platforms from working.
        await warm_up_headless_browser()
    except Exception:
        logger.exception(
            "Failed to warm up the headless browser at startup; continuing without it."
        )
    yield


app = FastAPI(title="rtr-deeplink", lifespan=lifespan)


@app.middleware("http")
async def handle_head_requests(request: Request, call_next):
    """Every route here is declared with @app.get(...)/@app.post(...) etc,
    and FastAPI/Starlette does *not* automatically answer a bare HTTP HEAD
    for a GET route the way some frameworks do -- with no handling at all,
    a HEAD (used by uptime checks like UptimeRobot, some crawlers, `curl
    -I`) 405s on every one of this app's 27 routes. Rather than annotating
    each route individually, dispatch a HEAD request internally as a GET
    (rewriting `request.scope["method"]` before it reaches routing, so the
    real GET handler runs unmodified) and return the real response's
    status/headers with the body stripped -- per RFC 9110 4.2 HEAD's
    response must have the same headers a GET would have (including
    Content-Length), just no body. This also covers every route added
    later with no further changes needed.

    Note: `call_next`'s returned object is always Starlette's internal
    `_StreamingResponse` wrapper, whose own `.background` is hardcoded to
    `None` -- any real BackgroundTasks a route attaches (e.g. /api/resolve's
    Archive push) run as part of the real handler's own response inside
    `call_next`'s concurrent dispatch, independent of the empty response
    built here, so there's nothing to carry over.

    `request.scope["method"]` is restored to `HEAD` before returning
    because uvicorn's ASGI protocol layer reads that same scope dict at
    send time (after this middleware has already returned) to decide
    whether to enforce the outgoing Content-Length against actual body
    bytes sent -- it deliberately skips that check for `HEAD`
    (httptools_impl.py: `if self.scope["method"] == "HEAD":
    expected_content_length = 0`). Leaving it mutated to `GET` made
    uvicorn treat this as a real GET response and enforce Content-Length
    against a body we deliberately emptied, raising `RuntimeError:
    Response content shorter than Content-Length` for any route whose GET
    response carries a real (non-streaming) Content-Length -- e.g. `/`,
    `/api/health/resolve-check` -- confirmed in production 2026-09-05 and
    2026-09-09 (BACKLOG.md's prior `[NEEDS-AUDIT]` entry)."""
    if request.method != "HEAD":
        return await call_next(request)
    request.scope["method"] = "GET"
    try:
        response = await call_next(request)
    finally:
        request.scope["method"] = "HEAD"
    return Response(
        content=b"",
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=response.media_type,
    )


# Paths that keep answering on the Render address. Health checks
# (UptimeRobot watches rtr-deeplink.onrender.com/api/health/resolve-check,
# render.yaml's healthCheckPath is /api/health), webhooks, and the
# /admin/* calls GitHub Actions makes with RESOLVER_BASE_URL all use it.
_RENDER_HOST_EXEMPT_PREFIXES = ("/api/", "/admin/")


@app.middleware("http")
async def redirect_render_host_to_public(request: Request, call_next):
    """Send page visits on the *.onrender.com address to the public domain.

    Why (2026-11-15): redtaperecordings.com sits behind Cloudflare, but
    this service also answers on Render's own rtr-deeplink.onrender.com
    address, with the full site and the GA tag. Anything using that
    address skips Cloudflare entirely, so Cloudflare can neither see nor
    filter it. Cloudflare counted about 35K requests in a week while
    Render served about 70K a day.

    Only GET/HEAD page loads move, with a 301 that keeps path and query.
    /api/* and /admin/* stay put (see the prefixes above). Does nothing
    when PUBLIC_BASE_URL is unset (local runs, tests) or itself points at
    onrender.com, so it can never loop.
    """
    host = (request.url.hostname or "").lower()
    if host.endswith(".onrender.com") and request.method in ("GET", "HEAD"):
        public = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        path = request.url.path
        if (
            public
            and ".onrender.com" not in public
            and not path.startswith(_RENDER_HOST_EXEMPT_PREFIXES)
        ):
            target = public + path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(target, status_code=301)
    return await call_next(request)


# Header Cloudflare adds to every request it forwards (a Transform Rule on
# the redtaperecordings.com zone), carrying ORIGIN_SHARED_SECRET.
_ORIGIN_AUTH_HEADER = "x-origin-auth"


@app.middleware("http")
async def require_cloudflare_for_public_host(request: Request, call_next):
    """Turn away requests for the public domain that skipped Cloudflare.

    Why (2026-11-15): from Nov 11-14 a scraper loaded ~3,200 different
    /m/ meeting pages, one per visit (Chrome, 1280x1200, direct, mostly
    Singapore). GA recorded every view on redtaperecordings.com, yet
    Cloudflare saw almost none of them, so the scraper reached Render
    with Host: redtaperecordings.com without passing through Cloudflare.

    When ORIGIN_SHARED_SECRET is set, a request on any host other than
    *.onrender.com must carry the matching header, which only Cloudflare
    adds. *.onrender.com is handled by redirect_render_host_to_public
    above (its /api/* and /admin/* stay reachable for health checks and
    GitHub Actions). /api/health stays open on every host for Render's
    own health check. Unset secret means no check (local runs, tests).

    ORIGIN_LOCK_MODE: only the exact value "enforce" turns requests away.
    Anything else (the default) is check-only: every request is served
    and only counted, so the header can be proven on real traffic before
    blocking. The first try (2026-11-15) went straight to blocking and
    refused real visitors for a few minutes. Both values are stripped of
    surrounding whitespace, since a pasted secret can carry a stray line
    break in one dashboard and not the other.
    """
    secret = os.environ.get("ORIGIN_SHARED_SECRET", "").strip()
    host = (request.url.hostname or "").lower()
    if (
        not secret
        or host.endswith(".onrender.com")
        or request.url.path == "/api/health"
    ):
        return await call_next(request)
    sent = request.headers.get(_ORIGIN_AUTH_HEADER)
    if sent is None:
        outcome = "missing"
    elif hmac.compare_digest(sent.strip().encode(), secret.encode()):
        outcome = "match"
    else:
        outcome = "mismatch"
    _origin_lock_counts[outcome] += 1
    if outcome != "match":
        if outcome == "mismatch":
            _origin_lock_counts["last_mismatch_length"] = len(sent)
        if os.environ.get("ORIGIN_LOCK_MODE", "").strip().lower() == "enforce":
            return Response("Forbidden", status_code=403, media_type="text/plain")
    return await call_next(request)


# In-memory, per process, reset on deploy. Read via /admin/origin-lock-check.
_origin_lock_counts: dict[str, int] = {
    "match": 0,
    "missing": 0,
    "mismatch": 0,
    "last_mismatch_length": 0,
}


# /api/resolve is public and unauthenticated, and every call fans out to
# fetch a real government meeting site -- rate limiting protects both that
# site (being a good citizen about how hard we hit it) and this app's own
# Render bill from a scripted/abusive caller. Keyed by client IP via
# get_remote_address, which reads request.client.host -- only trustworthy
# in production because render.yaml's startCommand passes uvicorn
# --proxy-headers --forwarded-allow-ips='*' (Render's edge proxy is
# trusted infra, not an arbitrary client that could spoof the header
# itself). In-memory storage (slowapi's default) is fine for the current
# single-instance free-tier deploy; would need a shared backend (e.g.
# Redis) to stay correct across multiple instances.
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.mount(
    "/static", RevalidatingStaticFiles(directory=APP_DIR / "static"), name="static"
)
# Deep-link JS shared with the Archive service (archive/main.py mounts the
# same top-level directory identically) -- see shared_static/deep_link.js's
# own header comment for why this exists.
app.mount(
    "/shared-static",
    RevalidatingStaticFiles(directory=APP_DIR.parent / "shared_static"),
    name="shared_static",
)
# Two roots: this service's own templates, then the repo-root
# shared_templates/ holding the partials both services render
# (topic chips + featured meeting cards -- the Archive's /state/ and
# /j/ pages and the resolver's home page, WO-50). Same "one copy,
# mounted by both" shape as shared_static/. Own templates first, so a
# service can always shadow a shared partial by name if it ever needs
# to diverge.
templates = Jinja2Templates(
    directory=[APP_DIR / "templates", APP_DIR.parent / "shared_templates"]
)
# Same global the Archive exposes, for absolute canonical URLs. The
# home page needs one because ?topic= makes real crawlable variants
# of "/" that must all canonicalize back to it (WO-50).
templates.env.globals["public_base_url"] = os.environ.get("PUBLIC_BASE_URL", "").rstrip(
    "/"
)
# Same generic-card global archive/main.py exposes, same reasoning (WO-90)
# -- see that file's comment. Duplicated rather than imported across the
# app/archive service boundary, per this repo's existing convention (see
# archive/utils/clerk_auth.py's own header note).
_GENERIC_CARD_SLUG = (
    "city-of-indianapolis-in-2026-08-28-property-tax-assessment-board-of-appeals"
)
templates.env.globals["generic_card_image_url"] = (
    f"{templates.env.globals['public_base_url']}/m/{_GENERIC_CARD_SLUG}/card.jpg"
    if templates.env.globals["public_base_url"]
    else ""
)
# Same generic-card-alt global archive/main.py exposes, same reasoning.
templates.env.globals["generic_card_image_alt"] = (
    "A photo of local officials seated at a public government meeting"
)
templates.env.globals["GA_MEASUREMENT_ID"] = os.environ.get("GA_MEASUREMENT_ID", "")
templates.env.globals["CLERK_PUBLISHABLE_KEY"] = os.environ.get(
    "CLERK_PUBLISHABLE_KEY", ""
)
templates.env.globals["CLERK_FRONTEND_API_URL"] = clerk_frontend_api_url(
    os.environ.get("CLERK_PUBLISHABLE_KEY", "")
)


@app.exception_handler(StarletteHTTPException)
async def not_found_handler(request: Request, exc: StarletteHTTPException):
    # Only genuinely unmatched routes raise this -- every 404 this app
    # returns deliberately (API/internal endpoints) is a plain JSONResponse,
    # not a raised HTTPException, so this never intercepts those. A real
    # signal for broken inbound links (old bookmarks, stale references from
    # other sites) that was previously invisible.
    if exc.status_code == 404:
        logger.warning(
            "404: %s (referer=%s)", request.url.path, request.headers.get("referer", "")
        )
        return templates.TemplateResponse(
            request, "not_found.html", {}, status_code=404
        )
    return await http_exception_handler(request, exc)


register_all_finders()


class ResolveRequest(BaseModel):
    url: str
    # Set only by the calendar-page pick-list flow (renderCalendarPage() in
    # player.js) -- re-submitting the one candidate a human picked from a
    # multi-meeting listing page, carrying forward what that listing page
    # already knew rather than losing it once the request becomes a bare
    # single-video URL. jurisdiction_hint is preferred outright over
    # whatever the picked candidate's own platform resolves to (see
    # CalendarPageError's own docstring for why the listing page can be
    # the stronger signal); title_hint/date_hint only fill in when the
    # resolve itself came back empty -- unlike jurisdiction, there's no
    # confirmed case yet where the listing row's own title beats a real
    # video's own title, so this stays conservative until there is one.
    jurisdiction_hint: Optional[str] = None
    title_hint: Optional[str] = None
    date_hint: Optional[str] = None


async def safe(fn, *args, **kwargs):
    """Run a DB-layer call, but never let it take down /api/resolve --
    the app worked with zero persistence before this feature and adding
    a DB must never become a new way for it to fail."""
    try:
        return await fn(*args, **kwargs)
    except Exception:
        logger.exception(
            "DB call %s failed; continuing without it.", getattr(fn, "__name__", fn)
        )
        return None


# How long a permanent Archive page can go untouched before a hit on it
# opportunistically triggers a background re-resolve. Government caption
# pipelines can take weeks to catch up (a meeting first archived blank,
# garbled, or agenda-only may get real captions added to the source
# later), but re-scraping on every visit to a popular meeting would be
# wasteful and impolite to the government site being scraped -- 30 days
# is a middle ground between those, not derived from any measured data.
ARCHIVE_RECHECK_AFTER = timedelta(days=30)
# A page missing a good transcript has real upside in being rechecked much
# sooner than a page that already has one -- the source may add real
# captions at any time, and there's nothing to lose by looking again.
# Still has a floor (not "every hit") so a popular page whose source will
# just never add captions doesn't get scraped on every visit -- same
# politeness reasoning ARCHIVE_RECHECK_AFTER was built on, just a shorter
# window. `has_transcript` comes from archive_client.lookup() (backed by
# archive/db/crud.py's _has_good_transcript()) -- absent on a lookup
# response from an Archive too old to have started sending it, in which
# case this falls back to the same 30-day cadence as before.
ARCHIVE_RECHECK_AFTER_NO_TRANSCRIPT = timedelta(hours=1)


# Real bug found 2026-08-10: the BackgroundTasks push to the Archive can
# be silently lost if this process restarts (a deploy, a crash) between
# the response being sent and the task actually running -- zero log
# trace of the loss, since the process that would have logged it is the
# one that got killed. A push worth retrying gets a grace period first
# (ARCHIVE_PUSH_RETRY_AFTER_MINUTES) so the sweep doesn't race the normal
# fast path seconds after a response returns; the sweep itself only runs
# this often (ARCHIVE_PUSH_SWEEP_INTERVAL), a simple in-memory gate --
# fine for a single-instance free-tier deploy, same reasoning the rate
# limiter's own module comment already gives for in-memory state. See
# BACKLOG_DONE.md for the full incident this closes.
ARCHIVE_PUSH_RETRY_AFTER_MINUTES = 5
ARCHIVE_PUSH_SWEEP_INTERVAL = timedelta(minutes=5)
_last_push_sweep_at: Optional[datetime] = None


async def _push_and_track(resolution_id: int, payload: dict, normalized: str) -> None:
    """Wraps archive_client.push() with durable tracking
    (MeetingResolution.archive_pushed_at/archive_push_attempts in
    app/db) -- fired via BackgroundTasks so it never blocks a response,
    same as a bare archive_client.push() call did before this existed.
    On success, marks the row pushed so it's never treated as pending
    again; on failure, records the attempt so
    crud.get_pending_archive_pushes() can find and retry it later (via
    the sweep below or the admin endpoint)."""
    ok = await archive_client.push(payload, normalized)
    if ok:
        await safe(crud.mark_archive_pushed, resolution_id)
    else:
        await safe(crud.record_archive_push_failure, resolution_id)


async def _sweep_pending_archive_pushes() -> list[dict]:
    """Finds resolutions with real content that never got a confirmed
    Archive push and retries each one -- the actual fix for the silent-
    loss bug (the other half is _push_and_track() marking success/
    failure so this has something accurate to query). Returns what it
    found, for the admin endpoint below to report back synchronously;
    the passive opportunistic caller in /api/resolve ignores it."""
    pending = await safe(
        crud.get_pending_archive_pushes,
        min_age_minutes=ARCHIVE_PUSH_RETRY_AFTER_MINUTES,
    )
    if not pending:
        return []
    for item in pending:
        await _push_and_track(
            item["resolution_id"], item["payload"], item["input_url_normalized"]
        )
    return pending


def _maybe_schedule_push_sweep(background_tasks: BackgroundTasks) -> None:
    """Opportunistic, not a real scheduler -- this app deliberately has no
    background job queue (see CLAUDE.md), so the sweep only ever runs as
    a side effect of real traffic hitting /api/resolve, the same pattern
    ARCHIVE_RECHECK_AFTER's stale-page recheck already uses. The
    in-memory time gate (not persisted, resets on every restart) keeps a
    burst of concurrent requests from all triggering redundant sweeps at
    once -- good enough for a single-instance deploy, not a distributed-
    lock-grade guarantee."""
    global _last_push_sweep_at
    now = datetime.now(timezone.utc)
    if (
        _last_push_sweep_at is not None
        and (now - _last_push_sweep_at) < ARCHIVE_PUSH_SWEEP_INTERVAL
    ):
        return
    _last_push_sweep_at = now
    background_tasks.add_task(_sweep_pending_archive_pushes)


def _parse_updated_at(raw: str):
    """MeetingPage.updated_at.isoformat() is tz-aware on Postgres (prod)
    but SQLite (local dev) doesn't enforce tz-awareness, so a naive string
    can come back from either side depending on where the Archive is
    running -- treat a naive timestamp as UTC rather than letting the
    aware/naive subtraction below raise."""
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _recheck_archived_page(
    url: str, normalized: str, platform: str, *, dry_run: bool = False
) -> dict:
    """Re-resolve a permanent page and push if it finds real content. Used
    three ways: fired via BackgroundTasks on a lookup hit that's gone stale
    (ARCHIVE_RECHECK_AFTER, return value discarded -- a failure there just
    means the page stays as it was, so it's logged rather than raised),
    called directly + awaited by /admin/recheck-archive-page below, which
    does want the outcome to show the caller what happened, and by
    scripts/backfill_archived_pages.py's corpus-wide sweep (see that
    script for why re-resolving *every* archived page, not just stale
    ones, is worth doing -- an adapter/jurisdiction fix only ever reaches
    a page that gets re-resolved after it shipped, never retroactively).

    `dry_run=True` still does the real resolve (so a caller can see what
    *would* change) but skips the push -- used by the backfill script to
    preview a run against real data without touching the Archive.
    """
    from app.platforms.direct_file import is_granicus_feed_url

    if is_granicus_feed_url(url):
        # A stored Granicus feed address is a queue identity, not a page:
        # never fetched (Granicus pages are robots.txt-disallowed for bots).
        return {"error": "granicus_feed_not_rechecked", "platform": platform}
    try:
        finder = get_finder(platform)
    except UnsupportedPlatformError:
        return {"error": "unsupported_platform", "platform": platform}
    try:
        result = await finder.resolve(url)
    except Exception as e:
        logger.exception("Archive re-check resolve failed for %s", url)
        return {"error": "resolve_failed", "message": str(e)}

    pushed = bool(
        result.segments or result.agenda_items or result.agenda_link or result.video_url
    )
    if pushed and not dry_run:
        await archive_client.push(result.model_dump(), normalized)

    return {
        "pushed": pushed,
        "platform": result.platform,
        "title": result.title,
        "jurisdiction": result.jurisdiction,
        "segment_count": len(result.segments),
        "agenda_item_count": len(result.agenda_items),
        "transcript_warnings": result.transcript_warnings,
        "video_warnings": result.video_warnings,
    }


class RefreshRequest(BaseModel):
    url: str


# Real cooldown to keep a public "refresh this page" call polite to the
# real government source site being re-scraped -- shorter than
# ARCHIVE_RECHECK_AFTER's 30-day passive cadence (this is an explicit user
# ask, not an opportunistic background check), but still a real floor, not
# "every click." Matches ARCHIVE_RECHECK_AFTER_NO_TRANSCRIPT's own
# precedent that a shorter window is fine when there's real upside to
# checking again soon.
MANUAL_REFRESH_COOLDOWN = timedelta(hours=1)


@app.post("/api/refresh-archived-page")
@limiter.limit("25/hour")
async def refresh_archived_page(request: Request, req: RefreshRequest):
    """Public, rate-limited counterpart to /admin/recheck-archive-page --
    real gap fixed 2026-08-16 (WO-15, BACKLOG.md): re-submitting an
    already-archived URL through /api/resolve never triggered a refresh on
    its own -- it always short-circuits to the cached Archive lookup (see
    /api/resolve above), so only the token-gated admin endpoint or the
    passive ARCHIVE_RECHECK_AFTER cycle ever re-resolved a stale page.
    BACKLOG.md traces several separately-filed "why does this page look
    wrong" bugs to exactly this gap. Powers a "Refresh this page" link on
    the Archive's meeting_page.html -- same-origin via app/main.py's own
    /m/{slug} proxy to the Archive service, so no CORS setup is needed.

    Cooled down (MANUAL_REFRESH_COOLDOWN) rather than unconditional, same
    politeness reasoning as ARCHIVE_RECHECK_AFTER's own module comment --
    a real click deserves a shorter wait than the 30-day passive cadence,
    not an unlimited one.
    """
    try:
        await check_destination(req.url)
    except BlockedURLError as e:
        return {"error": "blocked_url", "message": str(e)}

    platform = detect_platform(req.url)
    normalized = normalize_url(req.url)

    archived = await safe(archive_client.lookup, normalized)
    if not archived:
        return JSONResponse(
            {
                "error": "not_archived",
                "message": "This URL has no permanent page yet -- submit it on the homepage first.",
            },
            status_code=404,
        )

    updated_at = _parse_updated_at(archived.get("updated_at"))
    if (
        updated_at
        and (datetime.now(timezone.utc) - updated_at) < MANUAL_REFRESH_COOLDOWN
    ):
        return JSONResponse(
            {
                "error": "cooldown",
                "message": "This page was already refreshed recently -- try again later.",
                "retry_after": (updated_at + MANUAL_REFRESH_COOLDOWN).isoformat(),
            },
            status_code=429,
        )

    return await _recheck_archived_page(req.url, normalized, platform)


@app.get("/api/health")
async def health():
    """Render gates deploys on this endpoint (render.yaml), so it has to be
    able to actually fail. During the 2026-08-09 incident the app was
    failing every query on a missing column and this would still have
    reported "ok" -- a health check that can't fail isn't one."""
    from sqlalchemy import text

    from .db.engine import engine

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Health check failed: database unreachable.")
        return JSONResponse(
            {"status": "error", "reason": "database unreachable"}, status_code=503
        )
    return {"status": "ok"}


@app.get("/api/health/resolve-check")
async def health_resolve_check():
    """For an external uptime monitor to poll (WO-7) -- unlike /api/health
    above, which only proves the DB is reachable, this proves the whole
    resolve pipeline (routing, adapter dispatch, DB read/write) actually
    completes a request. Deliberately checks one fixed, operator-chosen
    URL (UPTIME_CHECK_URL) rather than a caller-supplied one, so this can
    be a plain GET any free-tier uptime service can poll -- no request
    body needed. No-op ("not_configured", still 200 -- this must never be
    what breaks an uptime dashboard on its own) when the env var is unset,
    same degrade pattern as Clerk/Sentry elsewhere in this file.

    Reuses the real cache path (crud.get_cached_resolution) rather than
    forcing a live fetch on every poll -- most polls hit cache (cheap,
    polite to the government source site being checked); WO-13's adapter
    health canary is the mechanism that specifically re-verifies live
    per-platform adapter parsing, on its own slower cadence, not this
    endpoint.
    """
    check_url = os.environ.get("UPTIME_CHECK_URL", "")
    if not check_url:
        return {
            "status": "not_configured",
            "message": "Set UPTIME_CHECK_URL to a real, known-good meeting URL to enable this check.",
        }

    normalized = normalize_url(check_url)
    cached = await safe(crud.get_cached_resolution, normalized)
    if cached:
        payload = cached["payload"]
    else:
        try:
            platform = detect_platform(check_url)
            finder = get_finder(platform)
            result = await finder.resolve(check_url)
            payload = result.model_dump()
        except Exception as e:
            logger.exception("Uptime resolve-check failed for %s.", check_url)
            return JSONResponse(
                {"status": "error", "reason": str(e)[:200]}, status_code=503
            )

    has_content = bool(
        payload.get("segments")
        or payload.get("agenda_items")
        or payload.get("video_url")
        or payload.get("agenda_link")
    )
    if not has_content:
        return JSONResponse(
            {"status": "error", "reason": "resolve returned no content"},
            status_code=503,
        )
    return {"status": "ok"}


@app.post("/api/resolve")
@limiter.limit("20/minute")
async def resolve(
    request: Request, req: ResolveRequest, background_tasks: BackgroundTasks
):
    # SSRF guard, checked before any dispatch -- an unknown host falls
    # through to generic_fallback.py's own fetch, which (unguarded) would
    # follow this URL wherever it points, private/internal addresses
    # included. See app/utils/url_guard.py's module docstring and
    # AUDIT_2026-08-14.md finding #2. Rejects here with a clean message,
    # never the underlying resolve/fetch machinery's own exception text.
    try:
        await check_destination(req.url)
    except BlockedURLError as e:
        return {"error": "blocked_url", "message": str(e)}

    platform = detect_platform(req.url)
    normalized = normalize_url(req.url)

    # Opportunistic, cheap on every call (in-memory time gate) -- see
    # _maybe_schedule_push_sweep()'s own docstring for why this lives here
    # rather than a real scheduler.
    _maybe_schedule_push_sweep(background_tasks)

    # Check the Archive before anything else -- if this meeting already has
    # a permanent page, that's the canonical version (potentially a better
    # transcript than a fresh scrape) and the one we want traffic/sharing to
    # land on, so redirect there instead of re-resolving from scratch.
    archived = await safe(archive_client.lookup, normalized)
    if archived:
        await safe(
            crud.log_resolution,
            input_url=req.url,
            input_url_normalized=normalized,
            input_platform=platform,
            status="archive_redirect",
        )
        updated_at = _parse_updated_at(archived.get("updated_at"))
        recheck_after = (
            ARCHIVE_RECHECK_AFTER_NO_TRANSCRIPT
            if archived.get("has_transcript") is False
            else ARCHIVE_RECHECK_AFTER
        )
        if updated_at and (datetime.now(timezone.utc) - updated_at) > recheck_after:
            background_tasks.add_task(
                _recheck_archived_page, req.url, normalized, platform
            )
        return {"redirect_url": archived["url"]}

    cached = await safe(crud.get_cached_resolution, normalized)
    if cached:
        # The Archive lookup above already came back empty for this URL, so
        # a locally-cached resolve with real content is a page that's never
        # been pushed -- opportunistically push it now instead of only ever
        # pushing on a fresh live resolve (a real gap: any URL cached before
        # the Archive integration existed, or while it was down/misconfigured,
        # would otherwise never become a permanent page on its own).
        # _push_and_track (not a bare archive_client.push) so this path gets
        # the same durable tracking/retry the fresh-resolve path below does
        # -- get_cached_resolution() returns resolution_id alongside the
        # payload specifically for this.
        cached_payload = cached["payload"]
        if (
            cached_payload.get("segments")
            or cached_payload.get("agenda_items")
            or cached_payload.get("agenda_link")
        ):
            background_tasks.add_task(
                _push_and_track, cached["resolution_id"], cached_payload, normalized
            )
        return cached_payload

    try:
        finder = get_finder(platform)
    except UnsupportedPlatformError:
        await safe(
            crud.log_resolution,
            input_url=req.url,
            input_url_normalized=normalized,
            input_platform=platform,
            status="unsupported_platform",
        )
        return {
            "error": "unsupported_platform",
            "platform": platform,
            "message": f"We don't support '{platform}' meeting pages yet.",
        }

    start = time.monotonic()
    try:
        result = await finder.resolve(req.url)
    except CalendarPageError as e:
        await safe(
            crud.log_resolution,
            input_url=req.url,
            input_url_normalized=normalized,
            input_platform=platform,
            status="calendar_page",
            error_message=str(e),
        )
        return {
            "error": "calendar_page",
            "platform": platform,
            "message": str(e),
            "candidates": e.candidates,
            "jurisdiction_hint": e.jurisdiction_hint,
        }
    except Exception as e:
        await safe(
            crud.log_resolution,
            input_url=req.url,
            input_url_normalized=normalized,
            input_platform=platform,
            status="resolve_failed",
            error_message=str(e),
        )
        return {
            "error": "resolve_failed",
            "platform": platform,
            "message": str(e),
        }

    # Carries a calendar-page pick-list resolve's hints (see
    # ResolveRequest's own comment) onto the result of resolving the
    # single candidate a human actually picked -- applied here, before
    # anything downstream (logging, payload, ingest) reads these fields,
    # so a hint takes effect everywhere a fresh resolve normally would.
    if req.jurisdiction_hint:
        result.jurisdiction = req.jurisdiction_hint
    if req.title_hint and not result.title:
        result.title = req.title_hint
    if req.date_hint and not result.date:
        result.date = req.date_hint
    # WO-2068: the same rule the Archive's ingest uses, so this page and the
    # Archive page never show two dates for one meeting.
    result.date = best_meeting_date(
        platform=result.platform,
        found=result.date,
        title=result.title,
        source_url=result.source_url,
        video_url=result.video_url,
        segments=result.segments,
    )

    payload = result.model_dump()
    # Diagnostic only -- computed here for /admin/stats visibility into
    # extraction quality at resolve time, but result.jurisdiction (both in
    # `payload` and the `jurisdiction=` param below) is deliberately left
    # untouched: this table logs the raw adapter output, never a repaired
    # value (see MeetingResolution.jurisdiction_confidence's own comment,
    # app/db/models.py). The Archive is the only place a repaired/split
    # jurisdiction actually gets written -- see
    # archive/db/crud.py's _find_or_create_page().
    jurisdiction_confidence = finalize_jurisdiction(
        result.jurisdiction, netloc=urlparse(result.source_url).netloc
    ).confidence
    resolution_id = await safe(
        crud.log_resolution,
        input_url=req.url,
        input_url_normalized=normalized,
        input_platform=platform,
        resolved_platform=result.platform,
        external_id=result.external_id,
        status="success",
        video_found=bool(result.video_url),
        video_format=result.video_format,
        transcript_found=bool(result.segments),
        transcript_language=result.transcript_language,
        segment_count=len(result.segments),
        video_warnings=result.video_warnings,
        transcript_warnings=result.transcript_warnings,
        title=result.title,
        date=result.date,
        jurisdiction=result.jurisdiction,
        jurisdiction_confidence=jurisdiction_confidence,
        resolved_payload=payload,
        resolve_duration_ms=int((time.monotonic() - start) * 1000),
    )

    # Only push resolves with real content -- a transcript, agenda data, or a
    # video -- so test pastes and broken URLs don't create junk permanent
    # pages. video_url is included alongside segments/agenda_items/
    # agenda_link: several adapters (Cablecast, ChampDS, PrimeGov's
    # YouTube-delegated path) can resolve a real video with all three of
    # those still empty, and omitting video_url here silently dropped real,
    # ingestable meetings in production (see BACKLOG_DONE.md).
    # Fired via BackgroundTasks (not a bare asyncio.create_task) so it can't
    # be garbage-collected mid-flight and ties into the response lifecycle
    # properly; never blocks the response the user is waiting on.
    #
    # _push_and_track, not a bare archive_client.push -- real bug found
    # 2026-08-10: that fire-and-forget call could be silently lost if this
    # process restarted between the response returning and the task
    # actually running, with zero trace of the loss (see
    # BACKLOG_DONE.md). resolution_id can be None if the DB call above
    # itself failed (safe() swallows it) -- nothing to track against in
    # that case, so this falls back to the old best-effort behavior
    # rather than crashing on a None id.
    if result.segments or result.agenda_items or result.agenda_link or result.video_url:
        if resolution_id is not None:
            background_tasks.add_task(
                _push_and_track, resolution_id, payload, normalized
            )
        else:
            background_tasks.add_task(archive_client.push, payload, normalized)

    return payload


class InvalidQueryRequest(BaseModel):
    query: str


@app.post("/api/log-invalid-query")
@limiter.limit("20/minute")
async def log_invalid_query(request: Request, req: InvalidQueryRequest):
    """Homepage lookup box, non-URL branch: the input isn't URL-shaped, so
    the frontend never calls /api/resolve at all -- it shows the "paste a
    URL" gate instead and fires this in the background so exploratory
    free-text searches (a city name, a topic) still land in the same
    meeting_resolutions reporting log as real resolve attempts, rather
    than vanishing client-side the way they did before. status is its own
    outcome bucket ("invalid_query") -- classify_outcome() (app/db/
    outcomes.py) just returns row.status unchanged for any non-"success"
    value, so no changes needed there or in get_stats()/  /admin/log.
    """
    query = req.query.strip()[:500]
    if not query:
        return {"status": "ok"}
    await safe(
        crud.log_resolution,
        input_url=query,
        input_url_normalized=query,
        input_platform="invalid_query",
        status="invalid_query",
    )
    return {"status": "ok"}


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class NewsletterSignupRequest(BaseModel):
    email: str


async def _resend_audience_upsert(email: str, *, unsubscribed: bool) -> Optional[bool]:
    """Shared POST to Resend's audience-contacts endpoint (upserts by
    email) -- used for both newsletter signup (unsubscribed=False) and
    the /unsubscribe route below (unsubscribed=True), which is where the
    footer link every archive/utils/email.py send now includes actually
    lands (that module builds the link but has no Resend-write call of
    its own for it -- this is the only place the actual unsubscribe
    write happens). Returns True/False on a real response, None if
    Resend isn't configured at all (caller decides how to surface that).
    """
    api_key = os.environ.get("RESEND_API_KEY", "")
    audience_id = os.environ.get("RESEND_AUDIENCE_ID", "")
    if not api_key or not audience_id:
        return None

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"https://api.resend.com/audiences/{audience_id}/contacts",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={"email": email, "unsubscribed": unsubscribed},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status < 300:
                    return True
                logger.error(
                    "Resend audience upsert failed (%s): %s",
                    response.status,
                    await response.text(),
                )
                return False
    except Exception:
        logger.exception("Resend audience upsert request failed.")
        return False


# --- Lifecycle-triggered transactional sends (rtr-business's
# marketing/LIFECYCLE_EMAILS.md, approved copy/voice) -----------------
#
# A resolver-side counterpart to archive/utils/email.py's _send() --
# duplicated rather than called cross-service, same reasoning as
# get_clerk_user_id()/_resend_audience_upsert() already being duplicated
# here: these three emails (Thanks/Welcome/Goodbye) are triggered by
# routes that already live in this file (the Clerk webhook, newsletter
# signup, /unsubscribe), and a plain HTTPS call to Resend's own API needs
# no round trip through Archive. RESEND_FROM_ADDRESS/RESEND_REPLY_TO_ADDRESS
# are new env vars on this service specifically for this (previously only
# RESEND_API_KEY/RESEND_AUDIENCE_ID were needed here, for audience-upsert
# only) -- see render.yaml.


def _unsubscribe_footer_html(to: str) -> str:
    """Mirrors archive/utils/email.py's helper of the same name exactly --
    see that module's docstring for the deliverability reasoning. Returns
    "" (no footer) when PUBLIC_BASE_URL isn't set."""
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if not base:
        return ""
    unsubscribe_url = f"{base}/unsubscribe?email={quote(to)}"
    return (
        f'<p style="margin-top:24px;font-size:12px;color:#999;">'
        f'<a href="{unsubscribe_url}" style="color:#999;">Unsubscribe</a> from future emails.</p>'
    )


def _branded_email_html(body_html: str) -> str:
    """Mirrors archive/utils/email.py's _branded_wrapper() exactly, same
    hand-inlined colors/font, so an email sent from this service looks
    identical to one sent from Archive/worker -- see that function's
    docstring for the full reasoning."""
    return f"""\
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f8f9fa;padding:24px 0;">
<tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;background:#ffffff;border:1px solid #ddd;">
<tr><td style="background:#b71c1c;padding:14px 24px;">
<span style="font-family:'Courier New',monospace;font-weight:bold;letter-spacing:0.11em;font-size:15px;color:#ffffff;border:2px solid #a84b00;padding:4px 14px;display:inline-block;">RED TAPE RECORDINGS</span>
</td></tr>
<tr><td style="padding:28px 24px 8px;">
{body_html}
</td></tr>
</table>
</td></tr>
</table>
"""


def _email_signoff_html() -> str:
    return (
        "<p style=\"margin:24px 0 0;font-family:Georgia,'Times New Roman',serif;"
        'font-size:14px;color:#2c3e50;">Signing out,<br>Ryan<br>Red Tape Recordings</p>'
    )


async def _resend_send(
    to: str,
    subject: str,
    body_html: str,
    *,
    cc: str = "",
    skip_unsubscribe_footer: bool = False,
) -> bool:
    api_key = os.environ.get("RESEND_API_KEY", "")
    from_address = os.environ.get("RESEND_FROM_ADDRESS", "")
    if not api_key or not from_address:
        logger.error(
            "Transactional email send attempted but RESEND_API_KEY/RESEND_FROM_ADDRESS isn't configured."
        )
        return False

    if not skip_unsubscribe_footer:
        body_html = body_html + _unsubscribe_footer_html(to)

    payload = {"from": from_address, "to": [to], "subject": subject, "html": body_html}
    if cc:
        payload["cc"] = [cc]
    reply_to = os.environ.get("RESEND_REPLY_TO_ADDRESS", "")
    if reply_to:
        payload["reply_to"] = reply_to

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status < 300:
                    return True
                logger.error(
                    "Resend transactional send failed (%s): %s",
                    response.status,
                    await response.text(),
                )
                return False
    except Exception:
        logger.exception("Resend transactional send request failed.")
        return False


async def _send_account_created_email(to: str, *, first_name: Optional[str]) -> bool:
    """ "Thanks" -- LIFECYCLE_EMAILS.md #1. Fires once, from the Clerk
    user.created webhook, instead of also sending "Welcome" -- account
    creation already auto-subscribes the address to the newsletter (see
    that webhook handler below), so sending both back to back would be
    two emails for one action. first_name comes straight from Clerk's
    webhook payload (data.get("first_name")) -- not yet live-verified
    that Clerk always populates it (e.g. an email-code signup with no
    OAuth profile might not); "Hi there," is the documented fallback.
    """
    greeting_name = html.escape(first_name) if first_name else "there"
    base = (
        os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        or "https://redtaperecordings.com"
    )
    body_html = f"""\
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:17px;color:#2c3e50;">Hi {greeting_name},</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">You're in.</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">Red Tape Recordings creates power tools for the most effective grassroots advocates &mdash; so important government decisions don't stay locked inside a five-hour video nobody has time to watch.</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">With your new account you can drop in the URL of a public meeting recording and get the video and a full transcript, side by side.</p>
<p style="margin:0 0 20px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">Click any line to jump to that moment. Grab a "deep link" that you can share with colleagues so they land at that exact second in the video.</p>
<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 20px;">
<tr><td style="background:#ffffff;border:2px solid #222;">
<a href="{base}/" style="display:inline-block;padding:10px 22px;font-family:'Courier New',monospace;font-weight:bold;font-size:15px;letter-spacing:0.5px;color:#222426;text-decoration:none;">Paste your first URL &rarr;</a>
</td></tr>
</table>
"""
    body_html += _email_signoff_html()
    return await _resend_send(
        to, "Congrats on the new library card :)", _branded_email_html(body_html)
    )


async def _send_newsletter_welcome_email(to: str) -> bool:
    """ "Welcome" -- LIFECYCLE_EMAILS.md #2, joining the free list via the
    standalone /subscribe form (never a name field, so always "Hi
    there,"). Includes an inline unsubscribe mention as part of the
    approved copy itself, on top of the standard footer link every send
    here gets -- deliberate per the doc's own voice, not an oversight.
    """
    base = (
        os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        or "https://redtaperecordings.com"
    )
    unsubscribe_url = f"{base}/unsubscribe?email={quote(to)}"
    body_html = f"""\
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:17px;color:#2c3e50;">Hi there,</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">Thank you so much for using Red Tape Recordings.</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">We really appreciate early adopters like you. Please let us know what should be improved.</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">We'll send you an email here and there when there are important updates or things we think are genuinely useful to the majority of the advocates, journalists, and other grassroots action-takers who use the tools.</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">Honestly, I used to write sales emails for a living and I sort of hate them. So I promise I will only write to you when I think it's really worth getting out of bed. And naturally, one click and you're out, anytime: <a href="{unsubscribe_url}" style="color:#3498db;">unsubscribe</a>.</p>
<p style="margin:0 0 20px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">But hopefully, you think the tools are cool and they save you a lot of time.</p>
"""
    body_html += _email_signoff_html()
    return await _resend_send(to, "You're on the list", _branded_email_html(body_html))


async def _send_unsubscribed_email(to: str) -> bool:
    """ "Goodbye for now" -- LIFECYCLE_EMAILS.md #3. Deliberately skips the
    standard unsubscribe-footer link (skip_unsubscribe_footer=True): this
    email IS the unsubscribe confirmation, so a second "click here to
    unsubscribe" link right under it would read as a bug, not a courtesy.
    """
    base = (
        os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        or "https://redtaperecordings.com"
    )
    body_html = f"""\
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:17px;color:#2c3e50;">Hi there,</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">Done. You're off the email list, and we won't send any more. A quiet inbox is a fair thing to want, and we're grateful for the time you gave us.</p>
<p style="margin:0 0 16px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">The tool is still yours whenever you need it. The record isn't going anywhere, and neither are we: <a href="{base}/" style="color:#3498db;">redtaperecordings.com</a></p>
<p style="margin:0 0 20px;font-family:Georgia,'Times New Roman',serif;font-size:15px;color:#2c3e50;">If you ever want back in, you're welcome anytime.</p>
"""
    body_html += _email_signoff_html()
    return await _resend_send(
        to,
        "Goodbye for now",
        _branded_email_html(body_html),
        skip_unsubscribe_footer=True,
    )


@app.post("/api/newsletter/signup")
async def newsletter_signup(req: NewsletterSignupRequest):
    email = req.email.strip()
    if not _EMAIL_RE.match(email):
        return JSONResponse(
            {
                "error": "invalid_email",
                "message": "That doesn't look like a valid email address.",
            },
            status_code=400,
        )

    ok = await _resend_audience_upsert(email, unsubscribed=False)
    if ok is None:
        logger.error(
            "Newsletter signup attempted but RESEND_API_KEY/RESEND_AUDIENCE_ID isn't configured."
        )
        return JSONResponse(
            {
                "error": "signup_unavailable",
                "message": "Signups aren't available right now — please try again later.",
            },
            status_code=503,
        )
    if ok:
        await _send_newsletter_welcome_email(email)
        return {"status": "subscribed"}

    return JSONResponse(
        {
            "error": "signup_failed",
            "message": "Something went wrong — please try again.",
        },
        status_code=502,
    )


@app.get("/unsubscribe")
async def unsubscribe(request: Request, email: str = ""):
    """One-click unsubscribe link, no login/confirmation step (CAN-SPAM's
    requirement) -- appended to every email archive/utils/email.py sends
    as of 2026-08-10, per Resend's own deliverability guidance flagging a
    missing opt-out path as a real sender-reputation risk. GET, not POST,
    since this is meant to work from a plain email link click.
    """
    ok = False
    if email and _EMAIL_RE.match(email):
        result = await _resend_audience_upsert(email, unsubscribed=True)
        ok = bool(result)
        if ok:
            await _send_unsubscribed_email(email)
    return templates.TemplateResponse(
        request, "unsubscribed.html", {"unsubscribed": ok, "email": email}
    )


def _signup_site(data: dict) -> str:
    """Which site an account was made on, from the marker a sign-up form
    leaves in Clerk's `unsafe_metadata`. Empty for the archive's own
    sign-up, which sets none. Lower-cased and stripped, and never raises on
    an odd payload: `unsafe_metadata` is writable by the browser, so it is
    only ever used to SKIP an email, never to grant anything."""
    meta = data.get("unsafe_metadata")
    if not isinstance(meta, dict):
        return ""
    site = meta.get("signup_site")
    return site.strip().lower() if isinstance(site, str) else ""


@app.post("/api/clerk/webhook")
async def clerk_webhook(request: Request):
    """Clerk notifies us of account lifecycle events here -- the glue for
    three product decisions: account creation auto-subscribes to the
    newsletter and sends the "Thanks" welcome email (user.created,
    LIFECYCLE_EMAILS.md #1), and deleting a Clerk account purges the
    account's saved_items on our side (user.deleted, the right-to-deletion
    cascade -- see archive/db/crud.py's delete_account_data()).

    Verified via svix before trusting anything in the body -- an
    unverifiable payload gets a 400 and no side effects at all. Handlers
    are naturally idempotent (Resend upsert, a DELETE that's a no-op if
    already gone, an email send with no dedup but harmless to repeat), so
    a Svix retry on a non-2xx response is harmless to replay, no separate
    dedup needed.
    """
    signing_secret = os.environ.get("CLERK_WEBHOOK_SIGNING_SECRET", "")
    if not signing_secret:
        logger.error(
            "Clerk webhook received but CLERK_WEBHOOK_SIGNING_SECRET isn't configured."
        )
        return JSONResponse({"error": "not_configured"}, status_code=503)

    body = await request.body()
    try:
        # Deliberately ignore verify()'s return value rather than treat it
        # as the parsed event -- svix 2.0.0's Webhook.verify() calls its
        # own inner verifier with json_parse=False and returns None on
        # success (the pre-2.0 version returned the parsed body). Parsing
        # `body` ourselves right after works identically on both, so this
        # doesn't need to track which svix version is installed.
        Webhook(signing_secret).verify(body, dict(request.headers))
    except Exception:
        logger.warning("Clerk webhook signature verification failed.")
        return JSONResponse({"error": "invalid_signature"}, status_code=400)

    event = json.loads(body)
    event_type = event.get("type", "")
    data = event.get("data", {})

    if event_type == "user.created" and _signup_site(data) == "upcoming":
        # Made on upcoming.redtaperecordings.com (its /signup page sets this
        # marker; see rtr-upcoming's app/templates/signup.html). The
        # archive's welcome email is about pasting a meeting URL and the
        # newsletter is the archive's, so neither fits someone who came for
        # upcoming agendas. rtr-upcoming sends its own emails: an access
        # request notice, then "you're in" when access is granted.
        logger.info(
            "Clerk user.created for %s came from upcoming; "
            "skipping archive welcome and newsletter.",
            data.get("id"),
        )
    elif event_type == "user.created":
        primary_id = data.get("primary_email_address_id")
        email = next(
            (
                e.get("email_address")
                for e in data.get("email_addresses", [])
                if e.get("id") == primary_id
            ),
            None,
        )
        if email:
            await _resend_audience_upsert(email, unsubscribed=False)
            await _send_account_created_email(email, first_name=data.get("first_name"))
        else:
            logger.warning(
                "Clerk user.created webhook had no resolvable primary email for user %s.",
                data.get("id"),
            )
    elif event_type == "user.deleted":
        clerk_user_id = data.get("id")
        if clerk_user_id:
            await archive_client.delete_account_data(clerk_user_id)

    return {"status": "ok"}


class ReportProblemRequest(BaseModel):
    url: str
    issue_type: str
    details: str = ""


@app.post("/api/report-problem")
@limiter.limit("10/minute")
async def report_problem(request: Request, req: ReportProblemRequest):
    if req.issue_type not in crud.VALID_ISSUE_TYPES:
        return JSONResponse(
            {"error": "invalid_issue_type", "message": "Unrecognized issue type."},
            status_code=400,
        )
    if not req.url.strip():
        return JSONResponse(
            {"error": "missing_url", "message": "No meeting URL was given."},
            status_code=400,
        )

    # Unlike caching/reporting (which degrade silently -- see `safe()`),
    # this is a direct response to a user action, so a storage failure
    # must say so rather than falsely claiming the report was received.
    # There's no "unconfigured" state to distinguish here, unlike Resend/GA
    # -- this app always has some database (SQLite fallback or Postgres,
    # see engine.py) -- so safe() returning None here always means a real
    # write failure.
    result = await safe(
        crud.log_problem_report,
        url=req.url.strip(),
        issue_type=req.issue_type,
        details=req.details.strip()[:2000] or None,
    )
    if result is None:
        return JSONResponse(
            {
                "error": "report_failed",
                "message": "Something went wrong — please try again.",
            },
            status_code=502,
        )
    return {"status": "received"}


# Saved meetings/searches (accounts phase 1, Clerk-backed) ----------------
#
# A real 401, not the /internal/* 404-disguise convention -- these are
# genuinely public routes, so "you're not logged in" is honest information
# to return, not something worth hiding the route's existence over.
_NOT_LOGGED_IN = JSONResponse(
    {"error": "not_logged_in", "message": "Sign in to save meetings and searches."},
    status_code=401,
)


class SaveMeetingApiRequest(BaseModel):
    slug: str


@app.post("/api/account/save-meeting")
async def api_save_meeting(request: Request, req: SaveMeetingApiRequest):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        return _NOT_LOGGED_IN
    result = await archive_client.save_meeting(clerk_user_id, req.slug)
    if result is None:
        return JSONResponse(
            {"error": "not_found", "message": "No meeting with that slug."},
            status_code=404,
        )
    return result


@app.post("/api/account/unsave-meeting")
async def api_unsave_meeting(request: Request, req: SaveMeetingApiRequest):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        return _NOT_LOGGED_IN
    result = await archive_client.unsave_meeting(clerk_user_id, req.slug)
    return result if result is not None else {"removed": False}


class SaveSearchApiRequest(BaseModel):
    search_params: dict


@app.post("/api/account/save-search")
async def api_save_search(request: Request, req: SaveSearchApiRequest):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        return _NOT_LOGGED_IN
    result = await archive_client.save_search(clerk_user_id, req.search_params)
    if result is None:
        return JSONResponse(
            {
                "error": "save_failed",
                "message": "Something went wrong — please try again.",
            },
            status_code=502,
        )
    return result


class UnsaveSearchApiRequest(BaseModel):
    saved_item_id: int


@app.post("/api/account/unsave-search")
async def api_unsave_search(request: Request, req: UnsaveSearchApiRequest):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        return _NOT_LOGGED_IN
    result = await archive_client.unsave_search(clerk_user_id, req.saved_item_id)
    return result if result is not None else {"removed": False}


# Full Context feed (WO-943) ----------------------------------------------
#
# A separate 401 constant from _NOT_LOGGED_IN above -- same shape and
# status, different sentence, since "sign in to save meetings and
# searches" would be a wrong (if harmless) thing to tell someone trying
# to post to the Full Context feed.
_CONTEXT_NOT_LOGGED_IN = JSONResponse(
    {"error": "not_logged_in", "message": "Sign in to post to Full Context."},
    status_code=401,
)


def _context_api_response(result: Optional[tuple]):
    """Maps an archive_client.context_save()/context_set_status() result
    onto this route's own HTTP response. See those functions' own
    docstrings for why they hand back the raw (status, body) instead of
    collapsing to a plain None the way save_meeting() etc. do.

    A 403 from Archive (signed in, but not on CONTEXT_EDITOR_CLERK_IDS)
    becomes a 404 here -- a signed-in non-editor must not learn this
    endpoint exists at all, the same disguise posture every /internal/*
    route already uses for a bad bearer token. Archive's OWN token-
    disguise 404 (`{"detail": "Not Found"}`, no "error" key -- see
    archive/main.py's _token_ok() gate) is distinguished from a real
    "that entry doesn't exist" 404 (`{"error": "not_found", ...}`, from
    the crud layer) by that shape, and reported as a 502 -- it means the
    two services' ARCHIVE_INGEST_TOKEN values have drifted apart, not
    that anything the visitor did was wrong.
    """
    if result is None:
        return JSONResponse(
            {
                "error": "archive_unreachable",
                "message": "The archive is unreachable right now. Try again in a moment.",
            },
            status_code=502,
        )
    status, body = result
    if status == 403:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if status == 404 and "error" not in body:
        return JSONResponse(
            {
                "error": "archive_unreachable",
                "message": "The archive is unreachable right now. Try again in a moment.",
            },
            status_code=502,
        )
    return JSONResponse(body, status_code=status)


class ContextSaveApiRequest(BaseModel):
    id: Optional[int] = None
    social_url: str = Field(max_length=2048)
    summary: str = Field(max_length=2000)
    # Same generous-vs.-the-real-cap reasoning as summary above (WO-945) --
    # forwarded to Archive via model_dump() below, which is what carries
    # this straight through with no other change needed on this side.
    title: Optional[str] = Field(default=None, max_length=300)
    source_label: Optional[str] = Field(default=None, max_length=300)
    rtr_link: Optional[str] = Field(default=None, max_length=2048)
    match_kind: Optional[str] = None
    status: str = "draft"


@app.post("/api/context/save")
@limiter.limit("60/minute")
async def api_context_save(request: Request, req: ContextSaveApiRequest):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        return _CONTEXT_NOT_LOGGED_IN
    # clerk_user_id is never taken from req -- ContextSaveApiRequest has
    # no such field, so a caller-supplied one in the JSON body is silently
    # dropped by Pydantic rather than ever reaching archive_client.
    result = await archive_client.context_save(clerk_user_id, req.model_dump())
    return _context_api_response(result)


class ContextSetStatusApiRequest(BaseModel):
    id: int
    status: str


@app.post("/api/context/set-status")
@limiter.limit("60/minute")
async def api_context_set_status(request: Request, req: ContextSetStatusApiRequest):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        return _CONTEXT_NOT_LOGGED_IN
    result = await archive_client.context_set_status(clerk_user_id, req.id, req.status)
    return _context_api_response(result)


class ContextCandidatesRecheckApiRequest(BaseModel):
    # Keep this transport schema local to the resolver service.
    ids: list[Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]] = Field(
        min_length=1, max_length=25
    )


class ContextCandidateSaveApiRequest(BaseModel):
    id: Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
    expected_version: Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
    fields: dict
    clear_conflicts: list[str] = Field(default_factory=list, max_length=13)


@app.post("/api/context/candidates/save")
@limiter.limit("20/minute")
async def api_context_candidate_save(
    request: Request, req: ContextCandidateSaveApiRequest
):
    editor_id = get_clerk_user_id(request)
    if editor_id is None:
        response = JSONResponse(
            {"error": "not_logged_in", "message": "Sign in to save candidate changes."},
            status_code=401,
        )
    else:
        result = await archive_client.context_candidate_save(
            editor_id, req.model_dump()
        )
        if (
            result is not None
            and result[0] == 404
            and result[1].get("error") == "not_editor"
        ):
            response = JSONResponse({"detail": "Not Found"}, status_code=404)
        elif (
            result is not None
            and result[0] == 404
            and result[1].get("outcome") == "not_found"
        ):
            response = JSONResponse(result[1], status_code=404)
        else:
            response = _context_api_response(result)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.post("/api/context/candidates/recheck")
@limiter.limit("20/minute")
async def api_context_candidates_recheck(
    request: Request, req: ContextCandidatesRecheckApiRequest
):
    clerk_user_id = get_clerk_user_id(request)
    if clerk_user_id is None:
        response = JSONResponse(
            {"error": "not_logged_in", "message": "Sign in to recheck candidates."},
            status_code=401,
        )
    else:
        result = await archive_client.context_candidates_recheck(
            clerk_user_id, list(dict.fromkeys(req.ids))
        )
        if result is not None and result[1].get("error") == "not_editor":
            response = JSONResponse({"detail": "Not Found"}, status_code=404)
        else:
            response = _context_api_response(result)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


# On-demand transcription -------------------------------------------------
#
# Checkpoint granularity for the worker service, not an external API's
# file-size ceiling (self-hosted faster-whisper has none) -- see the plan
# this was built from for why. Frozen onto the TranscriptionJob row at
# creation, so changing the value chunk_size_seconds_for_platform() returns
# later never affects an in-flight job. Per-platform since 2026-08-29 --
# see that function's own docstring.


class TranscriptionFeasibilityRequest(BaseModel):
    url: str


def _media_kind(video_format: Optional[str]) -> str:
    return "audio" if (video_format or "") in ("mp3", "wav") else "video"


_YOUTUBE_UNREADABLE_MEDIA_MESSAGE = (
    "This meeting is hosted on YouTube, which doesn't make it easy for us to pull audio to "
    "transcribe here — but you can turn on captions and jump to specific timestamps directly in "
    "the YouTube player above."
)

# For a platform that delegates to YouTube behind its own branded page (LIMS,
# PrimeGov) -- same structural "can't read an iframe-embed page" cause as
# above, but deliberately doesn't name YouTube as the visited site (see the
# docstring below). Still tells the visitor exactly where the real video
# lives, real clickable link included -- confirmed with the user this reads
# as empowering rather than confusing, since the video player they're
# already looking at genuinely is that same YouTube embed.
_YOUTUBE_DELEGATED_UNREADABLE_MEDIA_MESSAGE_TEMPLATE = (
    "This meeting's video is hosted through a service we can't pull audio from to transcribe "
    "here — but you may still be able to turn on captions and jump to specific timestamps "
    "directly in the video player above. You can open it directly on YouTube for more options "
    "as well: {youtube_watch_url}"
)


# Vimeo is the same structural shape as the two above -- video_url is a
# player.vimeo.com iframe page, never a media file -- but for a
# different, worth-stating reason: the real progressive media URL exists,
# it just lives behind the same signed `player.vimeo.com/video/{id}/config`
# response that 403s every non-browser client, which is also why captions
# can't be fetched (see vimeo.py's module docstring -- one wall, not two
# separate problems). No "open it directly on Vimeo" link: unlike the
# YouTube case, nothing extra is available there that the embedded player
# above doesn't already offer.
_VIMEO_UNREADABLE_MEDIA_MESSAGE = (
    "This meeting's video is hosted on Vimeo, which doesn't hand out audio to anything but its "
    "own player — so we can't transcribe it here. You can still jump to specific timestamps "
    "with the player above, and turn on captions with its CC button if this meeting has them."
)


# Viebit is the same structural shape as Vimeo above -- video_url is an
# iframe-embed page (viebit.py's /embed/vod?v={id}), and the real media
# behind it (an HLS master.m3u8) 403s every non-browser fetch even with
# realistic headers (confirmed live, see viebit.py's module docstring) --
# so ffprobe can never read it either. No "turn on captions" pointer like
# Vimeo's: Viebit's own player bundle has no confirmed CC toggle, and this
# app already scrapes Viebit's captions server-side into its own
# transcript when they exist, so there's nothing extra to point at inside
# the embedded player.
_VIEBIT_UNREADABLE_MEDIA_MESSAGE = (
    "This meeting's video is hosted on Viebit, which doesn't expose a readable video file for us "
    "to transcribe here — but you can still jump to specific timestamps with the player above."
)


def _unreadable_media_message(result: ResolvedMeeting, requested_platform: str) -> str:
    # video_url for a YouTube result is an iframe-embed page
    # (youtube.com/embed/{id}), never a real media file -- ffprobe can
    # never read it, a structural mismatch rather than "unavailable"
    # (see BACKLOG.md for the full trace, including why the real fix is
    # coupled to the separate, already-known YouTube IP-block issue).
    #
    # Deliberately NOT just `result.video_format == "youtube"` -- that's
    # also true for LIMS/PrimeGov, which delegate to YouTube behind a
    # *different* jurisdiction's own branded page (source_url stays
    # lims.minneapolismn.gov, never youtube.com). Telling that visitor
    # "hosted on YouTube" would be a confusing claim about a URL they
    # never saw. Only say it when the video is YouTube *and* either the
    # visitor's own URL was directly youtube.com/youtu.be, or this is a
    # generic_fallback result (best_effort) where the page itself has no
    # other branded identity and the video genuinely is youtube.com.
    if result.video_format == "vimeo":
        return _VIMEO_UNREADABLE_MEDIA_MESSAGE
    if result.video_format == "viebit":
        return _VIEBIT_UNREADABLE_MEDIA_MESSAGE
    if result.video_format == "youtube" and (
        requested_platform == "youtube" or result.best_effort
    ):
        return _YOUTUBE_UNREADABLE_MEDIA_MESSAGE
    # The delegated case (LIMS/PrimeGov) previously fell all the way
    # through to the generic message below, which reads as "maybe
    # transient, try again" -- wrong for a permanent, structural
    # limitation. Real bug reported live 2026-08-10. video_id is always
    # extractable here since video_url is always the youtube.com/embed/{id}
    # shape this app itself builds (see youtube.py) whenever
    # video_format == "youtube".
    if result.video_format == "youtube":
        video_id = YouTubeAssetFinder.extract_video_id(result.video_url or "")
        if video_id:
            return _YOUTUBE_DELEGATED_UNREADABLE_MEDIA_MESSAGE_TEMPLATE.format(
                youtube_watch_url=f"https://www.youtube.com/watch?v={video_id}"
            )
    return "We found a media source but couldn't read it -- it may be unavailable."


async def _probe_meeting_duration(
    result: ResolvedMeeting, *, source_page_url: str
) -> tuple[Optional[float], Optional[list]]:
    """(duration_seconds, chunk_plan) for a freshly-resolved meeting --
    shared by check-feasibility and submit below so a multi-clip Swagit
    meeting (WO-79; `result.video_segments`, see swagit.py) reports its
    real WHOLE-meeting duration and gets a real per-clip chunk plan in
    both places, not just at actual submit time.

    The common case (0 or 1 video_segments -- every other platform, and
    an ordinary single-video Swagit meeting) returns
    (probe_duration(result.video_url), None) exactly as both callers did
    before this existed.

    Falls back to that same single-clip probe if the multi-clip plan
    can't be built (see probe_multi_clip_chunk_plan()'s own
    "all-or-nothing" docstring) -- a probe failure on one clip must not
    turn an otherwise-transcribable meeting into a hard error.
    """
    # WO-98: the body of this moved to media_probe.probe_duration_and_chunk_
    # plan() so every job-creation path shares one definition -- see that
    # function's docstring for which path was missing it and what that cost.
    return await probe_duration_and_chunk_plan(
        result,
        source_page_url=source_page_url,
        # WO-95: same cap the fixed-window path gets, so one very long clip
        # can't become one very long chunk.
        max_chunk_seconds=chunk_size_seconds_for_platform(result.platform),
    )


# WO-1969 (Ryan approved 2026-10-16): a YouTube meeting's request is
# recorded for the drip Mac, which takes reader requests before its own
# backlog (WO-2091). No date is promised on purpose.
# WO-2093: the page asks for an email, then shows this as a separate note.
_YOUTUBE_REQUEST_NOTE = (
    "Transcripts for YouTube videos like this one take extra time. Until then, "
    "you can turn on captions in the video player above."
)
# WO-2091: Vimeo refuses this server too, so its requests go the same way.
_VIMEO_REQUEST_NOTE = "Transcripts for Vimeo videos like this one take extra time."
_VIMEO_ALREADY_TRANSCRIBED_MESSAGE = (
    "This meeting already has a transcript. Reload the page to see it."
)
_YOUTUBE_ALREADY_TRANSCRIBED_MESSAGE = (
    "This meeting already has a transcript from its audio. Reload the page to see it."
)
_YOUTUBE_AUDIO_REQUEST_FAILED_MESSAGE = (
    "We couldn't record your request just now. Please try again later."
)


def _vimeo_request_id(url: str) -> Optional[str]:
    """The key the Archive stores a Vimeo request under: "vimeo:<id>"."""
    parsed = parse_vimeo_video(url)
    return f"vimeo:{parsed[0]}" if parsed else None


def _youtube_audio_request_response(recorded: Optional[dict]) -> Optional[dict]:
    """The check-feasibility answer for an Archive reply to
    record_youtube_audio_request(), or None when the meeting is on neither
    YouTube nor Vimeo (or the Archive could not say)."""
    is_vimeo = bool(recorded and recorded.get("vimeo"))
    if not recorded or not (recorded.get("youtube") or is_vimeo):
        return None
    if recorded.get("reason") == "already_transcribed":
        return {
            "ok": False,
            "message": _VIMEO_ALREADY_TRANSCRIBED_MESSAGE
            if is_vimeo
            else _YOUTUBE_ALREADY_TRANSCRIBED_MESSAGE,
        }
    if not recorded.get("recorded"):
        return {"ok": False, "message": _YOUTUBE_AUDIO_REQUEST_FAILED_MESSAGE}
    note = _VIMEO_REQUEST_NOTE if is_vimeo else _YOUTUBE_REQUEST_NOTE
    return {
        "ok": False,
        "queued": True,
        "note": note,
        # For a browser still running the page script from before WO-2093,
        # which shows only `message` and has no email step here.
        "message": f"Your request is noted. {note}",
    }


async def _transcript_notice_response(
    request: Request, url_normalized: str, email: str, video_id: Optional[str]
):
    """WO-2093: the submit answer for a YouTube or Vimeo meeting, or None
    when the Archive says it is neither (or could not be reached). Resolves
    and probes nothing."""
    answer = await archive_client.add_transcript_notice(
        url_normalized,
        email,
        video_id=video_id,
        clerk_verified=bool(get_clerk_user_id(request)),
    )
    if not answer or not (answer.get("youtube") or answer.get("vimeo")):
        return None
    status = answer.get("status")
    if status in ("queued", "pending_confirmation"):
        return {"status": status}
    if status == "already_transcribed":
        return JSONResponse(
            {
                "error": "already_transcribed",
                "message": _VIMEO_ALREADY_TRANSCRIBED_MESSAGE
                if answer.get("vimeo")
                else _YOUTUBE_ALREADY_TRANSCRIBED_MESSAGE,
            },
            status_code=409,
        )
    return JSONResponse(
        {
            "error": "archive_unavailable",
            "message": _YOUTUBE_AUDIO_REQUEST_FAILED_MESSAGE,
        },
        status_code=503,
    )


@app.post("/api/transcription/check-feasibility")
@limiter.limit("5/hour", exempt_when=lambda request: bool(get_clerk_user_id(request)))
async def transcription_check_feasibility(
    request: Request, req: TranscriptionFeasibilityRequest
):
    """Live-resolves the meeting fresh (never the cache -- a stale/expired
    media URL would fail every chunk hours into a real job) and probes its
    real duration. Never spends a transcription request -- this is the
    client-side toggle-reveal step (see app/static/player.js), safe to run
    on every "Transcribe this meeting" click.

    WO-1969: a YouTube-hosted meeting is the one exception to "read-only".
    This server cannot download YouTube audio, and must make no YouTube
    request at all (CLAUDE.md). So for one, the press is recorded in the
    Archive for the drip Mac (scripts/youtube_drip.py's audio lane) and
    the reader is told it is noted, with no date. That check runs first,
    against the Archive's own page, so a meeting the Archive already knows
    is on YouTube is never resolved or probed here. A direct YouTube URL is
    never resolved here even if the Archive is down.

    WO-2091: a Vimeo meeting is recorded the same way, for the drip Mac's
    Vimeo lanes. After a resolve, app/platforms/lanes.py decides whether
    this server may read the video at all, before anything probes it.
    """
    platform = detect_platform(req.url)
    normalized = normalize_url(req.url)
    direct_video_id = None
    if platform == "youtube":
        direct_video_id = extract_youtube_video_id(req.url)
    elif platform == "vimeo":
        direct_video_id = _vimeo_request_id(req.url)
    answer = _youtube_audio_request_response(
        await archive_client.record_youtube_audio_request(
            normalized, video_id=direct_video_id
        )
    )
    if answer is not None:
        return answer
    if platform == "youtube" or (platform == "vimeo" and direct_video_id):
        # The Archive is down, or the URL has no video id. Either way,
        # resolving would mean a YouTube (or Vimeo) request from this server.
        return {"ok": False, "message": _YOUTUBE_AUDIO_REQUEST_FAILED_MESSAGE}

    try:
        finder = get_finder(platform)
    except UnsupportedPlatformError:
        return {
            "ok": False,
            "message": f"We don't support '{platform}' meeting pages yet.",
        }

    try:
        result = await finder.resolve(req.url)
    except Exception as e:
        return {"ok": False, "message": f"Couldn't resolve this meeting: {e}"}

    if wrong_lane_reason(result):
        # A wrapper page (PrimeGov, LIMS) the Archive has no page for yet.
        # Its video_url is a youtube.com embed page: probing it would be a
        # YouTube request, and could never succeed anyway. Record the
        # request instead; the drip links it to the page once one exists.
        # WO-2091: the same for Vimeo. Viebit has no lane, so its reader
        # gets the plain "can't read it" message, without a probe.
        video_url = result.video_url or ""
        answer = _youtube_audio_request_response(
            await archive_client.record_youtube_audio_request(
                normalized,
                video_id=extract_youtube_video_id(video_url)
                or _vimeo_request_id(video_url),
            )
        )
        if answer is not None:
            return answer
        return {"ok": False, "message": _unreadable_media_message(result, platform)}

    if not transcription_media_url(result):
        return {
            "ok": False,
            "message": "No usable audio or video source was found for this meeting.",
        }

    duration, _chunk_plan = await _probe_meeting_duration(
        result, source_page_url=req.url
    )
    if duration is None:
        return {"ok": False, "message": _unreadable_media_message(result, platform)}
    if not is_plausible_meeting_duration(duration):
        return {
            "ok": False,
            "message": "The media we found doesn't look like a full meeting recording (unusual duration).",
        }

    return {
        "ok": True,
        "duration_seconds": duration,
        "media_kind": _media_kind(result.video_format),
        "message": None,
    }


class TranscriptionSubmitRequest(BaseModel):
    url: str
    email: str


@app.post("/api/transcription/submit")
@limiter.limit("5/hour", exempt_when=lambda request: bool(get_clerk_user_id(request)))
async def transcription_submit(request: Request, req: TranscriptionSubmitRequest):
    """Re-runs the entire feasibility check server-side rather than trusting
    a client-supplied "it passed" flag -- this is the step that actually
    creates a job (and, for a first-time email, sends a real message), so
    a bad/missing media URL must never get this far on a forged request.
    """
    email = req.email.strip()
    if not _EMAIL_RE.match(email):
        return JSONResponse(
            {
                "error": "invalid_email",
                "message": "That doesn't look like a valid email address.",
            },
            status_code=400,
        )

    platform = detect_platform(req.url)
    # WO-2093: a YouTube or Vimeo meeting has no job here. The Archive keeps
    # the address and emails the reader when the transcript is on the page.
    # Asked first, so such a meeting is never resolved or probed from this
    # server (WO-1969: that would be a YouTube request).
    direct_video_id = None
    if platform == "youtube":
        direct_video_id = extract_youtube_video_id(req.url)
    elif platform == "vimeo":
        direct_video_id = _vimeo_request_id(req.url)
    notice = await _transcript_notice_response(
        request, normalize_url(req.url), email, direct_video_id
    )
    if notice is not None:
        return notice
    if platform == "youtube" or (platform == "vimeo" and direct_video_id):
        return JSONResponse(
            {
                "error": "archive_unavailable",
                "message": _YOUTUBE_AUDIO_REQUEST_FAILED_MESSAGE,
            },
            status_code=503,
        )
    try:
        finder = get_finder(platform)
    except UnsupportedPlatformError:
        return JSONResponse(
            {
                "error": "unsupported_platform",
                "message": f"We don't support '{platform}' meeting pages yet.",
            },
            status_code=400,
        )

    try:
        result = await finder.resolve(req.url)
    except Exception as e:
        return JSONResponse(
            {"error": "resolve_failed", "message": str(e)}, status_code=400
        )

    if not transcription_media_url(result):
        return JSONResponse(
            {
                "error": "no_media",
                "message": "No usable audio or video source was found for this meeting.",
            },
            status_code=400,
        )

    if wrong_lane_reason(result):
        # WO-2091: never probe or queue these. WO-2093: a wrapper page the
        # Archive has no page for yet still gets its email.
        video_url = result.video_url or ""
        notice = await _transcript_notice_response(
            request,
            normalize_url(req.url),
            email,
            extract_youtube_video_id(video_url) or _vimeo_request_id(video_url),
        )
        if notice is not None:
            return notice
        return JSONResponse(
            {
                "error": "infeasible",
                "message": _unreadable_media_message(result, platform),
            },
            status_code=400,
        )

    duration, chunk_plan = await _probe_meeting_duration(
        result, source_page_url=req.url
    )
    if duration is None or not is_plausible_meeting_duration(duration):
        return JSONResponse(
            {
                "error": "infeasible",
                "message": "We couldn't verify a usable media source for this meeting.",
            },
            status_code=400,
        )

    normalized = normalize_url(req.url)
    job = await archive_client.request_transcription_job(
        payload=result.model_dump(),
        input_url_normalized=normalized,
        requester_email=email,
        media_url=transcription_media_url(result),
        media_kind=_media_kind(result.video_format),
        probed_duration_seconds=duration,
        chunk_size_seconds=chunk_size_seconds_for_platform(result.platform),
        clerk_verified=bool(get_clerk_user_id(request)),
        chunk_plan=chunk_plan,
    )
    if job is None:
        return JSONResponse(
            {
                "error": "archive_unavailable",
                "message": "Transcription requests aren't available right now — please try again later.",
            },
            status_code=503,
        )
    if job.get("error") == "too_many_active_jobs":
        return JSONResponse(
            {
                "error": "too_many_active_jobs",
                "message": "We're at capacity for transcription requests right now — please try again later.",
            },
            status_code=429,
        )

    job.pop(
        "requester_email", None
    )  # never echo a viewer's own email back into a public JSON response
    return job


@app.get("/api/transcription/status")
async def transcription_status(job_id: int):
    job = await archive_client.get_transcription_status(job_id)
    if job is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    job.pop("requester_email", None)
    return job


@app.get("/confirm-transcription")
async def confirm_transcription(request: Request, token: str = ""):
    job = await archive_client.confirm_transcription_job(token) if token else None
    return templates.TemplateResponse(
        request,
        "confirm_transcription.html",
        {
            "confirmed": job is not None,
            "meeting_page_slug": job.get("meeting_page_slug") if job else None,
        },
    )


# Home-page payload cache. The Archive caches this too; this second
# layer is what keeps a warm home page from making any network call at
# all, which matters because this is the busiest page on the site and the
# call sits in its critical path. Keyed by topic, tiny and bounded (one
# entry per curated topic plus the default).
_HOME_HIGHLIGHTS_CACHE: dict[str, tuple[float, Optional[dict]]] = {}
_HOME_HIGHLIGHTS_TTL_SECONDS = 300.0
# A failure is cached too, briefly. Without this a cold or down Archive
# means every single home-page request pays the full timeout before
# rendering the same page it would have rendered anyway.
_HOME_HIGHLIGHTS_FAILURE_TTL_SECONDS = 30.0


async def _home_highlights_cached(topic: str = "") -> Optional[dict]:
    key = topic or ""
    hit = _HOME_HIGHLIGHTS_CACHE.get(key)
    now = time.monotonic()
    if hit is not None:
        age = now - hit[0]
        ttl = (
            _HOME_HIGHLIGHTS_TTL_SECONDS
            if hit[1] is not None
            else _HOME_HIGHLIGHTS_FAILURE_TTL_SECONDS
        )
        if age < ttl:
            return hit[1]

    data = await archive_client.home_highlights(topic)
    _HOME_HIGHLIGHTS_CACHE[key] = (now, data)
    return data


@app.get("/")
async def index(request: Request, topic: str = ""):
    """The home page: the lookup box, and below it what the archive
    already holds -- topic chips, a national recent-moments feed, and a
    browse-by-state row (WO-50).

    Before this the page explained a *tool* and showed nothing of the
    archive behind it, so a visitor arriving without a meeting URL to
    paste had nothing to do and nothing to read. It is also the highest-
    value page on the domain for indexing, and it carried no unique text.

    `?topic=` filters the feed, same as on /state/ and /j/. Those
    variants are real crawlable links but canonicalize to bare `/` (see
    index.html), so they add text without competing for the same query.

    **Degrades to nothing.** `_home_highlights_cached()` returns None
    whenever the Archive is unset, down, cold or slow, and the template
    renders the lookup box alone in that case -- the resolver treats the
    Archive as optional everywhere else and this page must not be the
    exception.
    """
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "highlights": await _home_highlights_cached(topic),
            "active_topic": topic or None,
        },
    )


@app.get("/meeting")
async def meeting_redirect(
    request: Request,
    url: str = "",
    jurisdiction_hint: str = "",
    title_hint: str = "",
    date_hint: str = "",
):
    if not url:
        return RedirectResponse("/")
    return templates.TemplateResponse(
        request,
        "meeting.html",
        {
            "source_url": url,
            "jurisdiction_hint": jurisdiction_hint,
            "title_hint": title_hint,
            "date_hint": date_hint,
        },
    )


async def _proxy_to_archive(
    internal_path: str,
    query_string: str,
    cookie_header: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    allow_redirects: bool = True,
) -> Response:
    """Reverse-proxies a GET request to the Archive service so its permanent
    pages are reachable at redtaperecordings.com/m/{slug} instead of a
    separate subdomain -- keeps SEO authority on one domain. These are
    public, potentially-indexed pages, so a clean failure (503 + message)
    matters more here than for /api/resolve; never let a raw exception or a
    hang reach the browser.

    cookie_header is forwarded only by the few call sites that render
    auth-aware content (see archive_meeting_page/archive_meetings_index/
    account_saved below) -- passing it lets Archive verify the visitor's
    Clerk session itself with one local check, no separate internal HTTP
    round-trip needed (see app/utils/clerk_auth.py / archive/utils/clerk_auth.py).

    allow_redirects: see archive_client.proxy_get()'s docstring. Only
    archive_meeting_page's bare-slug case passes False.
    """
    try:
        session, response = await archive_client.proxy_get(
            internal_path,
            query_string,
            cookie_header,
            extra_headers,
            allow_redirects=allow_redirects,
        )
    except asyncio.CancelledError:
        # A cancellation (client/bot disconnects mid-fetch) must propagate,
        # never get swallowed into a 503 -- archive_client.proxy_get()
        # already closes its own session before re-raising this, so there's
        # nothing left to clean up here (Sentry PYTHON-FASTAPI-13,
        # 2026-08-28; see archive_client.proxy_get()'s matching except).
        raise
    except Exception:
        logger.exception("Archive proxy request failed for %s", internal_path)
        return Response(
            content="This page is temporarily unavailable — please try again shortly.",
            status_code=503,
            media_type="text/plain",
        )

    async def body_iterator():
        try:
            async for chunk in response.content.iter_chunked(65536):
                yield chunk
        except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError):
            # The upstream Archive->resolver stream got cut short mid-
            # response (e.g. aiohttp's own TransferEncodingError) -- this
            # happens *after* StreamingResponse has already committed to
            # sending a response, so raising here would propagate an
            # unhandled exception into StreamingResponse's machinery
            # instead of just ending the response body. Log and let the
            # generator end cleanly (Sentry PYTHON-FASTAPI-Q, one
            # occurrence 2026-08-18, transaction = /m/{path:path}).
            logger.warning(
                "Archive proxy stream for %s was cut short mid-response.",
                internal_path,
                exc_info=True,
            )
        finally:
            await session.close()

    return StreamingResponse(
        body_iterator(),
        status_code=response.status,
        media_type=response.headers.get("Content-Type"),
        headers=archive_client.filter_proxy_headers(response.headers),
    )


@app.get("/m/{path:path}")
async def archive_meeting_page(path: str, request: Request):
    # If-None-Match is forwarded because /m/{slug}/card.jpg (WO-28) serves
    # a real ETag -- without this, a conditional refetch (which Googlebot
    # and every social scraper make) could never be answered 304 through
    # the public domain, and the full image would re-stream through both
    # services every time. Harmless for the HTML pages this same route
    # serves: they emit no ETag, so the header simply never matches.
    conditional = request.headers.get("if-none-match")
    # This one route fans into three Archive routes: /m/{slug} (the page,
    # which may 301 via _SLUG_REDIRECTS), /m/{slug}/card.jpg (may 302 to
    # a YouTube thumbnail -- that one must stay auto-followed so an <img>/
    # og:image consumer gets real bytes, not a redirect), and
    # /m/{slug}/transcript.{ext}. Only the bare-slug case (no "/" left in
    # path) should forward Archive's redirect as a real redirect instead
    # of silently following it -- see archive_client.proxy_get()'s
    # docstring for why this matters (found 2026-08-31).
    return await _proxy_to_archive(
        f"m/{path}",
        str(request.query_params),
        request.headers.get("cookie"),
        {"If-None-Match": conditional} if conditional else None,
        allow_redirects="/" in path,
    )


@app.get("/archive-static/{path:path}")
async def archive_static_asset(path: str, request: Request):
    return await _proxy_to_archive(f"static/{path}", str(request.query_params))


@app.get("/meetings")
async def archive_meetings_index(request: Request):
    return await _proxy_to_archive(
        "meetings", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/account/saved")
async def account_saved(request: Request):
    return await _proxy_to_archive(
        "account/saved", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/coverage")
async def coverage(request: Request):
    return await _proxy_to_archive(
        "coverage", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/coverage/detail")
async def coverage_detail(request: Request):
    return await _proxy_to_archive(
        "coverage/detail", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/api/jurisdictions")
async def api_jurisdictions(request: Request):
    # Public data (the same lookup /coverage's search box hits) -- no
    # cookie forwarded, unlike the page proxies above.
    return await _proxy_to_archive("api/jurisdictions", str(request.query_params))


@app.get("/state/{path:path}")
async def archive_state_page(path: str, request: Request):
    return await _proxy_to_archive(
        f"state/{path}", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/j/{path:path}")
async def archive_jurisdiction_page(path: str, request: Request):
    # Per-government hub pages (archive/main.py's /j/{hub_slug}) -- same
    # proxy shape as /state/*. allow_redirects=False for the same reason
    # archive_meeting_page's bare-slug case passes it: Archive answers a
    # retired hub slug (archive/data/hub_slug_aliases.csv) with a real
    # 301, and following it here served the target hub as a 200 to the
    # public/Googlebot -- every alias row ever shipped was affected
    # (found 2026-09-11 checking the Kankakee/McLean county aliases; the
    # /m/ half of the same bug was found 2026-08-31). /j/ has no
    # sub-routes that need following.
    return await _proxy_to_archive(
        f"j/{path}",
        str(request.query_params),
        request.headers.get("cookie"),
        allow_redirects=False,
    )


@app.get("/context")
async def archive_context_feed(request: Request):
    return await _proxy_to_archive(
        "context", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/context/feed.xml")
async def archive_context_feed_xml(request: Request):
    # No cookie -- same reasoning as /feed.xml's own proxy below: a public
    # RSS reader carries no Clerk session to forward.
    return await _proxy_to_archive("context/feed.xml", str(request.query_params))


@app.get("/context/new")
async def archive_context_new(request: Request):
    return await _proxy_to_archive(
        "context/new", str(request.query_params), request.headers.get("cookie")
    )


@app.get("/context/candidates")
@app.get("/context/candidates/{candidate_id}")
async def archive_context_candidates(
    request: Request, candidate_id: Optional[str] = None
):
    path = "context/candidates"
    if candidate_id is not None:
        if (
            len(candidate_id) > 10
            or not candidate_id.isascii()
            or not candidate_id.isdecimal()
            or not 0 < int(candidate_id) <= 2_147_483_647
        ):
            return JSONResponse(
                {"detail": "Not Found"},
                status_code=404,
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Robots-Tag": "noindex",
                },
            )
        path += f"/{candidate_id}"
    response = await _proxy_to_archive(
        path,
        str(request.query_params),
        request.headers.get("cookie"),
        allow_redirects=False,
    )
    # Even an upstream outage must not cache a private research response.
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


# Same shape archive/main.py's own context_entry_page() route validates
# (WO-946) -- kept identical on purpose so a ref this resolver rejects is
# exactly a ref the Archive would also reject, never a mismatch where one
# service is stricter than the other.
_CONTEXT_ENTRY_REF_RE = re.compile(r"^(\d+)(?:-([a-z0-9-]*))?$")
_CONTEXT_ENTRY_REF_MAX_DIGITS = 12


# Registered AFTER /context/new and /context/feed.xml, same reasoning as
# archive/main.py's own context_entry_page() route -- the regex above
# already can't match either literal path, but the ordering makes that
# obvious to a reader without having to reason about it.
@app.get("/context/{entry_ref}")
async def archive_context_entry_page(request: Request, entry_ref: str):
    """Proxies /context/{id} and /context/{id}-{slug} alike -- the Archive
    route is the one that actually decides canonical-vs-redirect (WO-946),
    this just widens the resolver's own path matching to cover both
    shapes and refuses anything that can't possibly be a real ref before
    ever making a round trip to Archive.

    allow_redirects=False: the Archive route 301s a non-canonical ref (a
    bare id, a stale slug) to the entry's current canonical permalink,
    and that redirect has to reach the BROWSER as a real 301 -- not be
    silently followed here and served as a 200, which would defeat the
    whole point of a permanent redirect. Same real bug, same fix shape as
    archive_jurisdiction_page's own allow_redirects=False below (see that
    route's comment) and archive_meeting_page's bare-slug case above.
    """
    match = _CONTEXT_ENTRY_REF_RE.match(entry_ref)
    if not match or len(match.group(1)) > _CONTEXT_ENTRY_REF_MAX_DIGITS:
        # Same "deliberate 404 is a plain JSONResponse, never the
        # templated not_found.html" convention as every other in-route
        # 404 in this file (see not_found_handler()'s own comment) --
        # junk never even reaches Archive.
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return await _proxy_to_archive(
        f"context/{entry_ref}",
        str(request.query_params),
        request.headers.get("cookie"),
        allow_redirects=False,
    )


@app.get("/sitemap.xml")
async def archive_sitemap():
    return await _proxy_to_archive("sitemap.xml", "")


@app.get("/feed.xml")
async def archive_feed(request: Request):
    return await _proxy_to_archive("feed.xml", str(request.query_params))


@app.get("/robots.txt")
async def robots():
    # /meeting (singular) is the ephemeral resolver page -- once a URL is
    # archived, /m/{slug} is the canonical version, so keeping /meeting?url=
    # variants out of the index avoids thin/duplicate-content pages
    # competing with the permanent ones for the same query. robots.txt
    # Disallow matching is prefix-based, so a bare "Disallow: /meeting"
    # also blocks /meetings (the Archive's browse/search hub, which is
    # separately listed as indexable in the sitemap) -- anchor both forms
    # instead of relying on the prefix trap.
    lines = [
        "User-agent: *",
        "Disallow: /meeting$",
        "Disallow: /meeting?",
        "Sitemap: https://redtaperecordings.com/sitemap.xml",
    ]
    return Response(content="\n".join(lines) + "\n", media_type="text/plain")


@app.get("/about")
async def about(request: Request):
    return templates.TemplateResponse(request, "about.html", {})


@app.get("/subscribe")
async def subscribe(request: Request):
    return templates.TemplateResponse(request, "subscribe.html", {})


# Linked from the footer of both services (app/templates/base.html and
# archive/templates/base.html), so every page on the site reaches it.
# Lives on the resolver because that's the service holding the public
# origin -- the Archive is proxied through it (_proxy_to_archive), same
# reasoning as /sign-in and /sign-up above.
@app.get("/privacy")
async def privacy(request: Request):
    return templates.TemplateResponse(request, "privacy.html", {})


# Clerk renders its own "No account? Sign up" / "Have an account? Sign
# in" cross-links at signUpUrl/signInUrl, which default to /sign-up and
# /sign-in *on this origin*. Neither path existed until WO-65, so the
# inline sign-in form on /account/saved dead-ended in a 404 -- confirmed
# live 2026-08-28, the rendered link's href really was
# https://redtaperecordings.com/sign-up. At the time, the nav's modal
# (openSignIn) was left alone: it uses Clerk's virtual router, so its own
# link is the sentinel "CLERK-ROUTER/VIRTUAL/sign-up" and switches views
# inside the modal without navigating anywhere.
#
# That modal turned out to have its own real bug (found 2026-08-31, see
# shared_static/clerk_nav.js's click handler on #clerk-sign-in-link for
# the full writeup): a second-factor step (Clerk's default-on Client
# Trust check, or real per-user MFA) never renders inside it, so the nav
# link now navigates here instead of opening the modal at all -- these
# two mounted (non-modal) pages are the *only* sign-in/sign-up UI left in
# the app as of that fix, not just the fallback for Clerk's own
# cross-links anymore.
#
# Both routes live on the resolver even though the form that links to
# them is served by the Archive (/account/saved is proxied through
# _proxy_to_archive), because Clerk resolves these against the public
# origin, which is the resolver.
@app.get("/sign-up")
async def sign_up(request: Request):
    return templates.TemplateResponse(request, "sign_up.html", {})


@app.get("/sign-in")
async def sign_in(request: Request):
    return templates.TemplateResponse(request, "sign_in.html", {})


def _admin_token_ok(authorization: Optional[str] = None) -> bool:
    """`Authorization: Bearer`-only, matching archive/main.py's `_token_ok()`.
    The `?token=` query-param fallback (WO-8) was kept only until both
    admin cron workflows (daily-report.yml, send-search-alerts.yml) had
    run green on header auth for a while -- confirmed 2026-08-22 via
    `gh run list` (8/8 consecutive successes each, both header-only) and
    removed 2026-08-24. A token in the URL leaks into Render's request
    logs on every call, which the header form doesn't. Real cost of this:
    an `/admin/*` page can no longer be opened from a browser address bar
    (no way to set a header there) -- curl-only from here on, a
    deliberate tradeoff, not an oversight."""
    expected = os.environ.get("ADMIN_STATS_TOKEN", "")
    if not expected or not authorization or not authorization.startswith("Bearer "):
        return False
    return secrets.compare_digest(authorization[len("Bearer ") :], expected)


@app.get("/admin/stats")
async def admin_stats(authorization: Optional[str] = Header(None)):
    # 404, not 401/403 -- the route's existence shouldn't be distinguishable
    # from a typo'd URL to anyone without the token.
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    stats = await safe(crud.get_stats)
    if stats is None:
        return JSONResponse({"error": "stats_unavailable"}, status_code=503)
    return stats


@app.get("/admin/schema-info")
async def admin_schema_info(authorization: Optional[str] = Header(None)):
    """Read-only DB introspection, so confirming this service's real
    production schema state doesn't require someone with DATABASE_URL
    access to run psql/alembic commands on Render's shell and paste the
    output back by hand. Ported from the Archive's own
    `GET /internal/schema-info` (added 2026-08-10 after the incident
    where trusting a doc's stale account of "what production's state is"
    instead of checking it directly caused a real, contained mistake --
    see `archive/alembic/README.md`); mounted under `/admin/` because
    this service has no `/internal/*` namespace.

    Compares actual reflected columns (via SQLAlchemy's Inspector
    against a live connection -- the real, current truth) against what
    `app/db/models.py`'s `Base.metadata` currently expects. That
    comparison is the signal that actually matters here -- whether they
    match -- independent of whatever `alembic_version`'s own bookkeeping
    row claims, which is exactly the value that goes stale.
    `alembic_version` is still reported too (useful context), just not
    treated as ground truth on its own.

    Two specific questions this exists to answer before anyone runs the
    one-time `alembic stamp` described in `app/alembic/README.md`:
    (1) does `meeting_resolutions` really have `jurisdiction_confidence`
    (the column migration `a9207c0eb761` adds), and (2) does an
    `alembic_version` table exist here at all, and if so what row is in
    it. A 2026-08-11 `information_schema` query found an
    `alembic_version` table already present on this service's Postgres
    (BACKLOG_DONE.md) -- whether it holds a row was never established.
    Note the `actual_columns` map covers the whole database, which the
    Archive service shares: its tables show up here too and are
    deliberately not treated as a mismatch, since this service's models
    say nothing about them.
    """
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    from sqlalchemy import inspect as sa_inspect, text

    from .db.engine import engine
    from .db.models import Base

    async with engine.connect() as conn:
        actual_columns = await conn.run_sync(
            lambda sync_conn: {
                table_name: sorted(
                    col["name"] for col in sa_inspect(sync_conn).get_columns(table_name)
                )
                for table_name in sa_inspect(sync_conn).get_table_names()
            }
        )
        alembic_version = None
        if "alembic_version" in actual_columns:
            result = await conn.execute(text("SELECT version_num FROM alembic_version"))
            row = result.first()
            alembic_version = row[0] if row else None

    expected_columns = {
        table.name: sorted(col.name for col in table.columns)
        for table in Base.metadata.sorted_tables
    }
    mismatched_tables = [
        name
        for name, cols in expected_columns.items()
        if actual_columns.get(name) != cols
    ]

    return {
        "alembic_version": alembic_version,
        "expected_columns": expected_columns,
        "actual_columns": actual_columns,
        "mismatched_tables": mismatched_tables,
        "schema_matches_models": not mismatched_tables,
    }


@app.get("/admin/version")
async def admin_version(authorization: Optional[str] = Header(None)):
    """Reports which commit this running instance was actually built from,
    so confirming a merged fix has been deployed doesn't require a Render
    dashboard login -- same motivation as `/admin/schema-info` above, for
    deploy state instead of schema state. Built 2026-09-10 after a
    dashboard-checklist run needed a human to manually check Render's
    Events tab for two separate "has this already-merged fix shipped?"
    questions (WO-80/FK-cleanup on the Archive, WO-88 on the transcription
    workers) with no cheaper way to answer either one.

    `RENDER_GIT_COMMIT`/`RENDER_GIT_BRANCH`/`RENDER_SERVICE_NAME` are
    documented as automatically set by Render on every service -- this
    endpoint is what actually confirms that's true here rather than
    assuming it, in the spirit of the `/admin/schema-info` incident this
    docstring already points to (a doc's unverified claim about
    production caused a real mistake). If `commit` comes back `None`,
    that assumption was wrong and the vars are unset for this service.

    Deliberately covers `type: web` services only. `rtr-transcription-
    worker`/`-2` (`type: worker`, render.yaml) run no HTTP server at all,
    so this same trick doesn't reach them -- confirming their deploy
    state still needs a Render login or a different mechanism (e.g. a
    startup heartbeat row), not built here.
    """
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    return {
        "commit": os.environ.get("RENDER_GIT_COMMIT"),
        "branch": os.environ.get("RENDER_GIT_BRANCH"),
        "service_name": os.environ.get("RENDER_SERVICE_NAME"),
        "instance_id": os.environ.get("RENDER_INSTANCE_ID"),
    }


@app.get("/admin/origin-lock-check")
async def admin_origin_lock_check(authorization: Optional[str] = Header(None)):
    """How many public-domain requests carried the right Cloudflare header
    since this instance started (see require_cloudflare_for_public_host).
    Never returns the secret, only counts and the length of the last
    wrong value. Counts are per process and reset on every deploy."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return {
        "secret_set": bool(os.environ.get("ORIGIN_SHARED_SECRET", "").strip()),
        "mode": (
            "enforce"
            if os.environ.get("ORIGIN_LOCK_MODE", "").strip().lower() == "enforce"
            else "check-only"
        ),
        "counts": dict(_origin_lock_counts),
    }


# Headers whose values are safe and useful for telling a visit through
# our Cloudflare zone from one that went straight to Render. Every other
# header is reported by name only.
_HEADER_DIAG_VALUES = (
    "cdn-loop",
    "cf-ray",
    "cf-visitor",
    "cf-worker",
    "via",
    "x-forwarded-proto",
    "x-forwarded-host",
)


@app.get("/admin/request-headers")
async def admin_request_headers(
    request: Request, authorization: Optional[str] = Header(None)
):
    """What this very request looked like on arrival (2026-11-15).

    The origin lock's X-Origin-Auth header, added by a Cloudflare
    Transform Rule on the redtaperecordings.com zone, never reached the
    app (705 of 705 requests "missing"). Render serves custom domains
    behind its own Cloudflare, so a visit through our zone likely
    crosses two Cloudflare layers and a direct visit to Render one.
    Calling this once through redtaperecordings.com and once via
    `curl --resolve redtaperecordings.com:443:216.24.57.1` shows which
    headers differ. Values are shown only for _HEADER_DIAG_VALUES;
    everything else (Authorization, cookies, IP lists) is name-only, and
    X-Forwarded-For is reduced to its hop count."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    names = sorted({k.lower() for k in request.headers.keys()})
    values = {
        k: request.headers.getlist(k)
        for k in _HEADER_DIAG_VALUES
        if k in request.headers
    }
    xff = request.headers.get("x-forwarded-for", "")
    return {
        "host": request.url.hostname,
        "header_names": names,
        "values": values,
        "x_forwarded_for_hops": len([p for p in xff.split(",") if p.strip()]),
    }


@app.get("/admin/daily-report")
async def admin_daily_report(
    dry_run: bool = False, authorization: Optional[str] = Header(None)
):
    """Triggers the once-a-day operator digest (app/reporting.py) on
    demand -- called by the GitHub Actions cron workflow
    (.github/workflows/daily-report.yml) once a day, and usable manually
    for testing (?dry_run=true composes but doesn't send). Deliberately
    an HTTP endpoint on this already-running service rather than a
    separate Render Cron Job service: Render Cron Jobs have no free tier
    (confirmed, minimum $1/mo), while this reuses infrastructure that's
    already paid for and already has direct DATABASE_URL/CLERK_SECRET_KEY/
    RESEND_API_KEY access -- see app/reporting.py's own docstring for what
    the report actually contains.
    """
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    to = os.environ.get("DAILY_REPORT_EMAIL_TO", "ryan@how-to-adu.com")
    try:
        result = await reporting.run_daily_report(to=to, dry_run=dry_run)
    except Exception:
        logger.exception("Daily report run failed unexpectedly.")
        return JSONResponse({"error": "daily_report_failed"}, status_code=500)

    # A metric failing used to compose silently into the email as
    # "unavailable (...)" with no signal at the HTTP layer -- the cron's
    # `--fail-with-body` never tripped, so a degraded report looked
    # identical to a healthy one from the outside (WO-7, 2026-08-16).
    # Checked ahead of the send-failure check below so it's surfaced
    # either way, not masked by a coincident send failure.
    failed_metrics = reporting.failed_metric_names(result["metrics"])
    if failed_metrics:
        return JSONResponse(
            {
                "error": "metrics_unavailable",
                "failed_metrics": failed_metrics,
                "subject": result["subject"],
            },
            status_code=502,
        )

    if not dry_run and not result["sent"]:
        return JSONResponse(
            {"error": "send_failed", "subject": result["subject"]}, status_code=502
        )
    return result


@app.get("/admin/send-search-alerts")
async def admin_send_search_alerts(
    dry_run: bool = False, authorization: Optional[str] = Header(None)
):
    """Triggers the saved-search alert sweep (archive/search_alerts.py)
    on demand -- called by the GitHub Actions cron workflow
    (.github/workflows/send-search-alerts.yml) once a day, and usable
    manually for testing (?dry_run=true composes but doesn't send, and
    doesn't advance any saved search's cursor). Thin proxy, same
    /admin/* -> /internal/* split every other admin action already uses
    -- all the real work (DB access, Clerk/Resend calls) happens on the
    Archive service, which owns SavedItem/MeetingPage.
    """
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    result = await archive_client.send_search_alerts(dry_run=dry_run)
    if result is None:
        return JSONResponse({"error": "send_search_alerts_failed"}, status_code=502)
    return result


@app.get("/admin/log")
async def admin_log(
    limit: int = 200,
    format: str = "json",
    authorization: Optional[str] = Header(None),
):
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    rows = await safe(crud.list_resolutions, limit)
    if rows is None:
        return JSONResponse({"error": "log_unavailable"}, status_code=503)

    if format == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["url", "outcome", "platform", "transcript_language", "created_at"]
        )
        for row in rows:
            writer.writerow(
                [
                    row["url"],
                    row["outcome"],
                    row["platform"],
                    row["transcript_language"],
                    row["created_at"],
                ]
            )
        return Response(content=buf.getvalue(), media_type="text/csv")

    return rows


@app.get("/admin/problem-reports")
async def admin_problem_reports(
    limit: int = 200, authorization: Optional[str] = Header(None)
):
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    rows = await safe(crud.list_problem_reports, limit)
    if rows is None:
        return JSONResponse({"error": "reports_unavailable"}, status_code=503)
    return rows


@app.get("/admin/recheck-archive-page")
async def admin_recheck_archive_page(
    url: str = "", authorization: Optional[str] = Header(None)
):
    """On-demand version of the ARCHIVE_RECHECK_AFTER background recheck --
    for when a permanent page needs refreshing sooner than 30 days (e.g. an
    adapter bug fix that should reach an already-archived page now, not on
    its next stale-lookup hit). Synchronous, not a BackgroundTask -- the
    caller is explicitly waiting to see the outcome, unlike the passive
    recheck this reuses."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if not url:
        return JSONResponse(
            {
                "error": "missing_url",
                "message": "Pass ?url=<the meeting's source URL>.",
            },
            status_code=400,
        )

    platform = detect_platform(url)
    normalized = normalize_url(url)
    return await _recheck_archived_page(url, normalized, platform)


class ArchiveRecordingRequest(BaseModel):
    url: str
    gov_id: str = Field(min_length=1)
    title: Optional[str] = None
    date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


@app.post("/admin/archive-recording")
async def admin_archive_recording(
    req: ArchiveRecordingRequest, authorization: Optional[str] = Header(None)
):
    """Add the one meeting page rtr-upcoming's nightly search found to the
    Archive, or answer with a link when its video is on YouTube or Vimeo.
    Synchronous: the caller stores the answer. See app/recording_ingest.py
    (WO-2081)."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    try:
        await check_destination(req.url)
    except BlockedURLError as e:
        return JSONResponse({"error": "blocked_url", "message": str(e)}, 400)
    return await recording_ingest.archive_recording(
        req.url, req.gov_id, title=req.title, date=req.date
    )


@app.get("/admin/sweep-pending-pushes")
async def admin_sweep_pending_pushes(authorization: Optional[str] = Header(None)):
    """On-demand version of the opportunistic push-retry sweep
    (_maybe_schedule_push_sweep, fired passively from /api/resolve) --
    for checking on or forcing the durable-push retry mechanism directly
    rather than waiting for real traffic to trigger it. Synchronous, not
    a BackgroundTask, so the caller sees exactly what was found and
    retried. See BACKLOG_DONE.md's silent-push-loss entry for why this
    mechanism exists at all."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    retried = await _sweep_pending_archive_pushes()
    return {
        "retried_count": len(retried),
        "retried": [
            {
                "resolution_id": item["resolution_id"],
                "url": item["input_url_normalized"],
                "attempts": item["attempts"],
            }
            for item in retried
        ],
    }


@app.get("/admin/promote-transcript-version")
async def admin_promote_transcript_version(
    url: str = "",
    version_id: Optional[int] = None,
    authorization: Optional[str] = Header(None),
):
    """Manually makes a specific TranscriptVersion a page's default --
    for the real gap found 2026-08-12 fixing a stale ALL-CAPS transcript
    (Minneapolis City Council): a manually-pushed replacement transcript
    has no automatic path to become the default once the page already
    has a with-segments-and-language default (see crud.py's
    manually_promote_transcript_version() and
    BACKLOG_DONE.md). Same url-lookup shape as
    /admin/correct-transcript-language above."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if not url or version_id is None:
        return JSONResponse(
            {
                "error": "missing_params",
                "message": "Pass ?url=<the meeting's source URL>&version_id=<id>.",
            },
            status_code=400,
        )

    normalized = normalize_url(url)
    lookup_result = await archive_client.lookup(normalized)
    if lookup_result is None:
        return JSONResponse(
            {
                "error": "not_found",
                "message": "No archived permanent page matches that URL.",
            },
            status_code=404,
        )

    result = await archive_client.promote_transcript_version(
        lookup_result["slug"], version_id
    )
    if result is None:
        return JSONResponse(
            {"error": "promotion_failed", "message": "Could not promote that version."},
            status_code=502,
        )
    return result


@app.get("/admin/correct-transcript-language")
async def admin_correct_transcript_language(
    url: str = "",
    language: str = "",
    version_id: Optional[int] = None,
    authorization: Optional[str] = Header(None),
):
    """Applies a "wrong_language" problem report's correction -- the
    "public report, admin fixes" flow decided 2026-08-09 (see
    BACKLOG_DONE.md). Takes the reported meeting's raw source URL (same
    shape as /admin/recheck-archive-page above) rather than an Archive
    slug directly, since that's all a ProblemReport row actually has --
    looks up the matching permanent page the same way a repeat paste
    would. Targets the page's current default transcript version unless a
    specific version_id is given."""
    if not _admin_token_ok(authorization):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if not url or not language:
        return JSONResponse(
            {
                "error": "missing_params",
                "message": "Pass ?url=<the meeting's source URL>&language=<ISO 639-1 code>.",
            },
            status_code=400,
        )

    normalized = normalize_url(url)
    lookup_result = await archive_client.lookup(normalized)
    if lookup_result is None:
        return JSONResponse(
            {
                "error": "not_found",
                "message": "No archived permanent page matches that URL.",
            },
            status_code=404,
        )

    result = await archive_client.correct_transcript_language(
        lookup_result["slug"], language, version_id
    )
    if result is None:
        return JSONResponse(
            {
                "error": "correction_failed",
                "message": "Could not apply the correction.",
            },
            status_code=502,
        )
    return result

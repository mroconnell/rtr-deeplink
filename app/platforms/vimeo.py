"""Vimeo -- a real, general-purpose video host that a meaningful number of
small local governments use directly as their meeting-video platform,
rather than buying a civic-video vendor product.

Built 2026-08-21 (WO-29). Everything below was confirmed live against
real government meetings before any of it was written, per CLAUDE.md's
"never build a platform adapter from assumption" rule.

## Why this exists at all

Vimeo was already *recognized* here before this adapter -- but only as a
dead end: `generic_fallback.py`'s `_VIMEO_VIDEO_LINK_RE` pointer tier
would say "we think the video is here: <link>" and stop, because nothing
in this app could play a Vimeo video. `detect_platform()` had no Vimeo
case and `app/static/player.js`'s `initVideo()` had no Vimeo branch.
That gap blocked eight separately-confirmed real jurisdictions (see
BACKLOG_DONE.md's WO-29 entry for the full list and how each was found).

## The three real URL shapes, all confirmed live

1. **Channel** -- `vimeo.com/channels/{channel}` (Salisbury NC's
   `coscouncil`), and individual videos under it as either
   `vimeo.com/channels/{channel}/{id}` or a plain `vimeo.com/{id}`.
2. **Showcase** -- `vimeo.com/showcase/{slug-or-id}?video={id}` and
   `vimeo.com/showcase/{slug-or-id}/video/{id}`. Both confirmed real from
   Chicago's ELMS API (`videoLink`), which emits both styles across
   different meetings, and El Paso TX publishes 13 per-body showcases.
3. **Privacy-hashed** -- `vimeo.com/{id}/{hash}` (Sebastopol CA's
   `vimeo.com/1152708575/db9859a2aa`). The hash is required on the embed
   URL (`player.vimeo.com/video/{id}?h={hash}`) or the player refuses.

## What a plain HTTP client CAN get (confirmed live)

`https://vimeo.com/api/oembed.json?url=...` -- Vimeo's public,
unauthenticated oEmbed endpoint -- returns real `title`, `duration`,
`upload_date`, `video_id` and `author_name` for every shape above,
including the privacy-hashed one, from an ordinary `aiohttp` GET. This
is the whole metadata half of the adapter. (It does NOT accept a
showcase URL directly -- `vimeo.com/showcase/citycouncil?video=...`
404s -- so this module always normalizes to `vimeo.com/{id}` first.)

Listing pages (`/showcase/{id}`, `/channels/{name}`) are also plain-
fetchable 200s whose raw HTML embeds a real JSON-LD `ItemList` of
`VideoObject`s (name + url/embedUrl + uploadDate) -- enough for a real
`CalendarPageError` pick-list rather than a bare failure. A bare user
page (`vimeo.com/rocklandmaine`) is NOT: confirmed live to be fully
client-rendered with zero video ids in the raw HTML, so `resolve()`
deliberately leaves it to `generic_fallback.py`. The ACCOUNT behind a
video can still be listed, through Vimeo's public v2 API rather than the
user page -- see `list_owner_videos()` at the end of this module
(2026-10-02, used by Meeting Finder's List step).

## What a plain HTTP client CANNOT get -- captions and audio

Both live behind the same wall: `player.vimeo.com/video/{id}/config`
returns **403** to a non-browser client (confirmed live), and that
signed config is the only place the signed
`captions.vimeo.com/captions/{id}.vtt?expires=...&sig=...` URL and the
real progressive media file appear. `vimeo.com/{id}` itself sometimes
serves a real Cloudflare "Verify you are human" challenge (hit live on
Spokane) which this app must never attempt to auto-solve.

So: **this adapter is deliberately video-only.** It never claims a
caption path it can't demonstrate, per CLAUDE.md's "don't claim a
caption/data path works without a positive example" rule. Real captions
DO exist on some of these meetings -- confirmed by a real browser on
Salisbury NC (`vimeo.com/1212025580`, a real 7/21/2026 council meeting,
whose Vimeo `getTextTracks()` reports a populated "English
(auto-generated)" track) -- they're just not server-fetchable. Viewers
can still turn them on inside the embedded player itself. On-demand
Whisper transcription is blocked by the *same* wall, not a separate one
(`probe_duration()` needs a real media file); see BACKLOG.md.

## `domain_hint` -- recovering a domain-privacy-blocked video (WO-86, 2026-08-30)

The `domain_status_code`-blocked case above (a video whose owner
restricted embedding/metadata to specific domains) is often
*recoverable*, not a hard wall: Vimeo's restriction is a domain
**allowlist**, and the oEmbed endpoint honors a `Referer` header --
confirmed live 2026-08-30 by re-testing both real videos from that
section's own investigation, still blocked as of that date. Sending
`Referer: https://www.corvallisoregon.gov/` against Corvallis OR's
`1220285695` flips `domain_status_code` from `403` to `200` and returns
full metadata (title, author, duration); an unrelated Referer (or none)
leaves it `403`. Harpswell ME's `1131371113` needed a genuinely
different origin than the task's own premise assumed: it turned out NOT
to be a select-board meeting at all -- the real content is "Elijah
Kellogg Church 26Oct2025", a church service carried on the same
community-access Vimeo account (`vimeo.com/harpswelltv`) that also
carries the town's real government meetings. `harpswell.maine.gov` as
Referer does nothing; `https://harpswelltv.org/` (the community TV
nonprofit's own site, found by following the church's own "watch past
services" link, not the town government's site) is what actually
unblocks it. Two things follow: (1) the fix genuinely works -- both real
403s recovered; (2) the hint has to be *the real page that actually
links to this specific video*, not a plausible-sounding jurisdiction
guess -- a wrong Referer is silently a no-op (confirmed: it behaves
identically to no Referer at all, never worse), so there's no harm in
trying one, but only the *correct* origin recovers anything.

Confirmed harmless on an unrestricted video too (Salisbury NC
`1212025580` with an unrelated Referer still returns full metadata,
`domain_status_code: None`), so `domain_hint` is always safe to pass
when the caller has one -- no need to first probe without it and retry
only on failure. `resolve_video_id()` and `resolve()` both take it as an
optional keyword, following `base.py`'s
`CalendarPageError.jurisdiction_hint` precedent (a known-good signal
from the caller, carried through rather than discarded). Today's one
real caller with a known origin domain is `chicago_elms.py`, which
already knows its own portal domain. A bare `vimeo.com/...` URL with no
known origin (a cold user paste) still has no hint to give -- that's the
`<title>`/og:title fallback (`_title_from_video_page()`), which
`resolve_video_id()` uses when oEmbed gives no title.

## Captions ARE server-reachable after all, via the headless browser (2026-08-31)

The "what a plain HTTP client cannot get" section above is still true for
a *plain* `aiohttp` request, but it's no longer the full story. Real
experiment against Salisbury NC's `1212025580` (the same real, populated-
caption sample the section above names): navigating
`headless_browser.py`'s existing Cloudflare-bypass Chromium fetch
(originally built for Minneapolis LIMS/SLC, see that module's docstring)
straight to `player.vimeo.com/video/{id}/config` still fails -- it renders
Vimeo's own "Sorry, we're having a little trouble" `PrivacyError` page,
not JSON, even from a real browser context. But navigating that same
fetch to the **player page itself**
(`player.vimeo.com/video/{id}[?h=...]`, i.e. this module's own
`embed_url()`) succeeds, and the rendered DOM contains a real
`<track kind="subtitles" src="https://captions.vimeo.com/captions/
{id}.vtt?expires=...&sig=...">` element with a genuine signed caption
URL -- confirmed live, HTTP 200, a real ~2h03m/~2200-cue English
transcript, no browser needed for that second hop (the signed URL itself
is a plain, unauthenticated `aiohttp` GET once obtained). `/config` was
never actually necessary -- the player page already renders the one
piece `/config` would have carried.

`_fetch_captions_via_headless_browser()` below does exactly this: render
the player page, pull the first `<track kind="subtitles"|"captions">`
off it with BeautifulSoup, fetch that URL with the module's existing
`_fetch()`, and parse it through the shared `vtt_parser` pipeline every
other adapter uses. It is purely additive -- any failure (Playwright
unavailable, a genuine Cloudflare human-verification challenge, no
`<track>` found, the signed fetch itself failing) falls back to the
prior video-only behavior with `_NO_CAPTIONS_WARNING`, exactly as before
this was added. The real, accepted cost is a headless Chromium
render on every single-video Vimeo resolve (a few seconds, on top of the
~1-2s cold-launch the first time) purely to reach captions, since video +
metadata already come for free from oEmbed -- worth it because an
approximate transcript is one of this app's two core value props (see
CLAUDE.md's "why this exists"), and because the failure mode is silent
degradation, never a broken resolve.

## The headless render sometimes wasn't even necessary, and the failure was silent (WO-1089, 2026-09-26)

Re-verified live 2026-09-26: a real Vimeo meeting with a working CC
button in the player (Salisbury NC, `vimeo.com/1226646429`) got no
transcript through this app that day, even though the identical route
worked on a different Salisbury NC video three days earlier
(`1223368476`, 1,336 real segments -- see BACKLOG_DONE.md). 67 of 99
Vimeo pages in the Archive have a transcript and 32 don't, so this route
genuinely comes and goes -- and until this change, every one of those 32
failures logged nothing at all: `_fetch_captions_via_headless_browser()`
fell back to `_NO_CAPTIONS_WARNING` the same way whether Playwright was
missing, the render timed out, no `<track>` rendered, or the signed VTT
fetch itself failed, with no line in the logs saying which. Two things
follow, both below: (1) every one of those branches now logs through
`_log_caption_fallback()`, one line each, under the stable, greppable
prefix `"vimeo captions fallback"`, always naming the video id. (2) a
cheaper route is tried first, before ever starting a browser: a plain,
unauthenticated GET of the player page itself sometimes isn't
challenged at all (a real Chromium render is only needed to get past a
Cloudflare gate), and when it isn't, the page's own inline
`window.playerConfig.request.text_tracks` already carries the same real
signed caption URL a `<track>` element would -- confirmed against a real,
unmodified 2026-08-31 capture (`tests/fixtures/vimeo/
player_salisbury_1212025580.html`, the same fixture the headless-browser
route's own test already uses). `_fetch_captions()` tries this plain
route first and only falls back to the headless browser when it can't be
used, for any reason. Per CLAUDE.md's "politely" rule, the plain fetch
never tries to get past a real challenge when it hits one (401/403/429,
or a challenge-page body like Cloudflare's "Verify you are human") -- it
just logs that specific reason and moves on to the browser path, the same
one this module already used exclusively before.

This doesn't explain *why* the route comes and goes -- that diagnosis
needs a deploy and then real resolves through the webapp against the two
videos above, reading the new log lines (see BACKLOG.md).
"""

import asyncio
import contextlib
import contextvars
import json
import logging
import re
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse
from xml.etree import ElementTree

import aiohttp
from bs4 import BeautifulSoup

from .base import AssetFinder, CalendarCandidate, CalendarPageError
from .external_video import external_video_requests_off
from .headless_browser import HeadlessBrowserUnavailable, fetch_via_browser
from .models import ResolvedMeeting, TranscriptSegment
from ..utils import jurisdiction_enrich
from ..utils.url_guard import guarded_get, read_capped_text
from ..utils.vtt_parser import (
    detect_language_from_texts,
    is_likely_garbled,
    parse_captions_by_extension,
)

logger = logging.getLogger("rtr_deeplink.vimeo")

# Vimeo fronts some page requests with Cloudflare; a modern desktop UA is
# what a real visitor sends. Same scoped-to-this-adapter approach as
# openmedia.py's own UA (not applied app-wide).
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_OEMBED_ENDPOINT = "https://vimeo.com/api/oembed.json?url="

# A Vimeo video id is a plain integer, 6+ digits on every real government
# meeting checked (456202210 .. 1212025580). The privacy hash is a short
# lowercase hex string.
_ID = r"(\d{6,12})"
_HASH = r"([0-9a-f]{6,16})"

_PATH_PATTERNS = (
    # player.vimeo.com/video/{id}
    re.compile(rf"^/video/{_ID}(?:/{_HASH})?/?$"),
    # vimeo.com/showcase/{slug-or-id}/video/{id}
    re.compile(rf"^/showcase/[^/]+/video/{_ID}/?$"),
    # vimeo.com/channels/{channel}/{id}
    re.compile(rf"^/channels/[^/]+/{_ID}/?$"),
    # vimeo.com/groups/{group}/videos/{id}
    re.compile(rf"^/groups/[^/]+/videos/{_ID}/?$"),
    # vimeo.com/{id} and vimeo.com/{id}/{privacy-hash}
    re.compile(rf"^/{_ID}(?:/{_HASH})?/?$"),
)

# A listing page -- many meetings, not one. Only these two shapes are
# claimed: both confirmed live to server-render a real JSON-LD ItemList.
# A bare `vimeo.com/{username}` is deliberately NOT claimed (confirmed
# client-rendered, zero video ids in the raw HTML), which also keeps
# `base.find_platform_link()` from mistaking a city site's
# "vimeo.com/cityname" footer link for a real meeting link -- the same
# false-positive class that made "youtube" an excluded platform there.
#
# Optional trailing `/embed` (2026-08-28, BACKLOG.md): a real case,
# Birmingham MI (`bhamgov.org`'s watch-a-meeting page embeds
# `vimeo.com/showcase/11598114/embed`), previously fell through to the
# best-effort pointer instead of Vimeo's own pick-list. Confirmed live
# the `/embed` variant is the SAME showcase (57/54-play real City of
# Birmingham videos, e.g. "New Parking Equipment City of Birmingham,
# MI") -- just server-rendered with zero JSON-LD, unlike the bare
# showcase URL (one `application/ld+json` ItemList, confirmed live).
# `_listing_candidates()` strips this suffix back off before fetching so
# it reaches the JSON-LD-bearing page rather than the bare embed shell.
# Only confirmed live on `/showcase/`; extended to `/channels/` too on
# the same reasoning (an embeddable-iframe suffix is a Vimeo-wide
# mechanism, not per-listing-type), not yet independently confirmed on
# a real channels URL.
_LISTING_PATH_RE = re.compile(r"^/(?:showcase|channels)/[^/]+(?:/embed)?/?$")
_LISTING_EMBED_SUFFIX_RE = re.compile(r"/embed/?$", re.IGNORECASE)

# Real, confirmed meeting-date shapes inside Vimeo video titles. Nothing
# is inferred beyond these three, each taken from a real government
# account: "7/21/2026 City Council Meeting" (Salisbury NC), "Camino Real
# Regional Mobility Authority 5/14/2025" (El Paso TX), "EDITED - City
# Council Meeting - January 6, 2026" (Sebastopol CA), and "2026 July 16 -
# Committee on Budget and Government Operations" (Chicago's own Vimeo
# account -- year first, which matters: without this shape that title
# falls through to Vimeo's upload_date, which is the day BEFORE the real
# meeting on that exact sample).
_MONTH_NAMES = (
    r"January|February|March|April|May|June|July|August|September|October"
    r"|November|December"
)
_TITLE_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
# Same city, same channel, occasional two-digit year -- Salisbury NC's own
# listing really does mix "7/21/2026 City Council Meeting" and "6/2/26
# City Council Meeting" (confirmed live in its channel JSON-LD). Tried
# only after the four-digit shapes, and only ever expanded to 20xx: every
# meeting video on any of these accounts is this century, and a wrong
# guess here would be a wrong date on a public permanent page.
_TITLE_SHORT_YEAR_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2})\b")
_TITLE_MONTH_NAME_DATE_RE = re.compile(
    rf"\b({_MONTH_NAMES})\s+(\d{{1,2}}),?\s+(\d{{4}})\b",
    re.IGNORECASE,
)
_TITLE_YEAR_FIRST_DATE_RE = re.compile(
    rf"\b(\d{{4}})\s+({_MONTH_NAMES})\s+(\d{{1,2}})\b",
    re.IGNORECASE,
)
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

# WO-1089, 2026-09-26: every path that ends -- or continues past a
# recoverable stage -- toward the video-only caption fallback logs
# through `_log_caption_fallback()`, one line each, under this stable,
# greppable prefix, always naming the video id. Before this, several of
# these branches (no headless browser, no `<track>` found) logged
# nothing at all -- see this module's docstring for the real incident
# that motivated it.
_CAPTION_FALLBACK_LOG_PREFIX = "vimeo captions fallback"


def _log_caption_fallback(video_id: str, reason: str) -> None:
    logger.warning("%s: %s (video %s)", _CAPTION_FALLBACK_LOG_PREFIX, reason, video_id)


# The cheap route's own challenge detection (WO-1089, 2026-09-26) --
# separate from generic_fallback.py's WAF markers since this is Vimeo's
# own real observed challenge, not a government host's. 401/403/429
# match what's already been seen live against Vimeo directly: a real
# Cloudflare "Verify you are human" page (this module's docstring,
# Spokane WA) and the plain 401 challenge page both a cloud session and
# Ryan's own Mac got fetching a real player page directly on 2026-09-26.
# Per CLAUDE.md's "politely" rule, hitting one of these is the signal to
# stop and fall back to the browser -- never to try to get past it.
_CHALLENGE_STATUSES = (401, 403, 429)
_CHALLENGE_BODY_MARKERS = (
    "verify you are human",
    "just a moment",
    "attention required",
    "checking your browser",
)
_CHALLENGE_BODY_SNIFF_CHARS = 4096
# WO-1997: Vimeo's own human-check page ("Verify to continue", real capture
# tests/fixtures/vimeo/video_page_391007677_human_check.html) puts its text
# after ~5.8 KB of inline CSS, past the sniff window above, so the markers
# missed it. Its Turnstile script tag is matched anywhere in the body; none
# of the three real served player pages checked 2026-12-14 contain it.
_TURNSTILE_SCRIPT_MARKER = "challenges.cloudflare.com/turnstile"


def _looks_like_challenge_page(body: Optional[str]) -> bool:
    if not body:
        return False
    snippet = body[:_CHALLENGE_BODY_SNIFF_CHARS].lower()
    if any(marker in snippet for marker in _CHALLENGE_BODY_MARKERS):
        return True
    return _TURNSTILE_SCRIPT_MARKER in body.lower()


_NO_CAPTIONS_WARNING = (
    "Vimeo doesn't hand out caption files to anything but its own player, so we "
    "couldn't read a transcript for this meeting. If this video has captions, the "
    "CC button inside the player above will still turn them on."
)

# WO-1147 (2026-09-27): the PERMANENT-failure marker
# scripts/fetch_vimeo_transcripts.py records via POST
# /internal/pages/{slug}/video-status when a real, direct resolve_video_id()
# call (from a residential/office IP, never Render's -- see this module's
# docstring and BACKLOG.md's "Vimeo blocks Render" entry) confirms a video
# genuinely has no captions -- as opposed to merely being unreachable today
# because of Render's own challenge. Public here, mirroring how
# app/platforms/youtube.py's own YOUTUBE_CAPTIONS_DISABLED_MARKER etc. are
# public, so a caller outside this module (the fetch script) can reference
# the real string. archive/db/crud.py keeps its OWN private copy
# (_VIMEO_NO_CAPTIONS_CONFIRMED_MARKER) holding the identical value, kept in
# sync by hand -- the same established pattern that file's own YOUTUBE
# markers already use relative to this file's YouTube counterparts (no
# import between the two services' marker constants; see that file's
# comment). Do not reword without updating both sides.
VIMEO_NO_CAPTIONS_CONFIRMED_MARKER = (
    "Vimeo: no captions found from a direct check (not a Render challenge)"
)

# Per-account jurisdiction map for account names that are glued
# abbreviations validated_label_extract() has no generic way to expand --
# same pattern as telvue.py's _KNOWN_ORG_TOKEN_JURISDICTIONS, built one
# confirmed entry at a time, never guessed speculatively. Both entries
# below are corroborated by this project's own real investigation of the
# same 2026-08-29 direct-dorking batch (BACKLOG_DONE.md's "22 new real
# ingests" already names both cities), not a fresh guess:
#
# "UMTownship" -- the account's video content is "Board of Supervisors
# Meeting Live August 13, 2026"; Upper Merion Township, PA (a real PA
# township, governed by a Board of Supervisors) is one of the batch's
# named cities. "UM" as "Upper Merion" isn't derivable by any generic
# split/validate logic (it's an abbreviation, not a glued compound word).
_KNOWN_ACCOUNT_JURISDICTIONS = {
    "UMTownship": "Upper Merion Township, PA",
    # "SHCTV15" -- the account's video content is "Selectboard:
    # 08/11/2026" (New England town governance), and this session's own
    # separate "shselectboard" channel handle for the same real meeting
    # matches "South Hadley Select Board." South Hadley, MA is one of
    # the batch's named cities; "SHCTV" (South Hadley Community TV) is
    # a real local-access channel name, not derivable generically.
    "SHCTV15": "South Hadley, MA",
}


def _referer_from_domain_hint(domain_hint: Optional[str]) -> Optional[str]:
    """Normalize a `domain_hint` (a bare domain like "corvallisoregon.gov"
    or a full page URL like "https://www.corvallisoregon.gov/mc/page/...")
    down to the bare origin Vimeo's oEmbed endpoint checks against a
    video's domain allowlist. Confirmed live 2026-08-30 that only the
    origin matters, not the path -- `https://www.corvallisoregon.gov/`
    and the real meeting-materials page URL both unblocked the same
    video. Returns None for anything that doesn't parse to a real host,
    so a caller can pass a `domain_hint` unconditionally without an extra
    validity check of its own."""
    if not domain_hint:
        return None
    domain_hint = domain_hint.strip()
    if not domain_hint:
        return None
    if "://" not in domain_hint:
        domain_hint = "https://" + domain_hint
    parsed = urlparse(domain_hint)
    if not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}/"


def is_vimeo_host(netloc: str) -> bool:
    netloc = netloc.lower().split(":")[0]
    return netloc in ("vimeo.com", "www.vimeo.com", "player.vimeo.com")


def parse_vimeo_video(url: str) -> Optional[Tuple[str, Optional[str]]]:
    """`(video_id, privacy_hash_or_None)` for any real Vimeo *video* URL
    shape confirmed live, else None. Never matches a listing page, a bare
    user page, or a `/event/{id}` livestream (a different id space that
    `player.vimeo.com/video/{id}` does not accept)."""
    parsed = urlparse(url)
    if not is_vimeo_host(parsed.netloc):
        return None
    path = parsed.path
    query = parse_qs(parsed.query)

    # Showcase pages carry the real video id in `?video=`, e.g. Chicago
    # ELMS's `vimeo.com/showcase/8925576?video=1210310337`.
    if path.lower().startswith("/showcase/"):
        video_param = (query.get("video") or [""])[0]
        if video_param.isdigit():
            return video_param, None

    for pattern in _PATH_PATTERNS:
        match = pattern.match(path)
        if match:
            groups = match.groups()
            video_id = groups[0]
            privacy_hash = groups[1] if len(groups) > 1 else None
            # player.vimeo.com puts the privacy hash in `?h=` rather than
            # the path -- confirmed real on Vimeo's own embed code.
            if not privacy_hash:
                h_param = (query.get("h") or [""])[0].strip().lower()
                if re.fullmatch(_HASH, h_param):
                    privacy_hash = h_param
            return video_id, privacy_hash
    return None


def is_vimeo_listing(url: str) -> bool:
    """True for a showcase/channel listing page (many meetings), which
    `resolve()` answers with a `CalendarPageError` pick-list."""
    parsed = urlparse(url)
    if not is_vimeo_host(parsed.netloc):
        return False
    if parse_vimeo_video(url) is not None:
        return False
    return bool(_LISTING_PATH_RE.match(parsed.path))


# WO-1046: `vimeo.com/event/{id}` is a Vimeo LIVE EVENT (a different id
# space than a real video, see `parse_vimeo_video()`'s own docstring) --
# confirmed live on Suffolk County NY's Legislature homepage
# (`vimeo.com/event/4795861/embed`, alongside 14 real showcase embeds on
# the same page). Never a meeting-page answer on its own (there is no
# "resolve a live event" path -- it's either live right now or it's
# nothing), so Meeting Finder's Hop must not spend a fetch chasing it as
# a next hop the way it would a real vendor link.
_EVENT_PATH_RE = re.compile(r"^/event/\d+(?:/embed)?/?$")


def is_vimeo_event_url(url: str) -> bool:
    parsed = urlparse(url)
    if not is_vimeo_host(parsed.netloc):
        return False
    return bool(_EVENT_PATH_RE.match(parsed.path))


# WO-1046: the exact warning `resolve_video_id()` returns when Vimeo's own
# oEmbed response reports this video's owner restricted embedding/
# metadata to specific domains (see that method's own comment for the
# live evidence). A shared constant, not just an inline string, so
# `meeting_finder/resolve.py` can detect this exact case (and only this
# case -- an oEmbed fetch that merely FAILED, e.g. a network error, gets a
# different, milder warning a few lines below) without duplicating the
# wording or drifting from it.
EMBED_DOMAIN_RESTRICTED_WARNING = (
    "This video's privacy settings restrict it to specific "
    "domains and don't allow it to play here."
)


def embed_url(video_id: str, privacy_hash: Optional[str] = None) -> str:
    """The player URL `app/static/player.js`'s Vimeo branch embeds. Not a
    media file -- like YouTube's `youtube.com/embed/{id}`, this is an
    iframe page driven by a real cross-frame player API."""
    base = f"https://player.vimeo.com/video/{video_id}"
    return f"{base}?h={privacy_hash}" if privacy_hash else base


def canonical_video_url(video_id: str, privacy_hash: Optional[str] = None) -> str:
    """The `vimeo.com/{id}[/{hash}]` form -- the only shape the public
    oEmbed endpoint accepts (a showcase URL 404s there, confirmed live)."""
    base = f"https://vimeo.com/{video_id}"
    return f"{base}/{privacy_hash}" if privacy_hash else base


def _extract_caption_track(html: str) -> Optional[Tuple[str, str]]:
    """`(caption_url, srclang)` for the first real `<track kind="subtitles">`
    or `<track kind="captions">` in a headless-rendered Vimeo player page,
    or None. Confirmed live only one track exists on the one real sample
    checked (Salisbury NC, `srclang="en-x-autogen"`) -- reads generically
    off the DOM with BeautifulSoup rather than assuming that shape holds
    everywhere."""
    soup = BeautifulSoup(html, "html.parser")
    for track in soup.find_all("track"):
        kind = (track.get("kind") or "").strip().lower()
        src = (track.get("src") or "").strip()
        if kind in ("subtitles", "captions") and src:
            return src, (track.get("srclang") or "").strip()
    return None


def _extract_text_tracks_from_player_page(html: str) -> Optional[list]:
    """The real `request.text_tracks` array off a player page's own
    `window.playerConfig`, when the plain GET wasn't challenged -- e.g.
    `[{"id":314604795,"lang":"en-x-autogen","url":"https://captions.
    vimeo.com/captions/314604795.vtt?expires=...&sig=...",
    "kind":"subtitles","label":"English (auto-generated)",
    "provenance":"ai_generated","default":true}]`, confirmed present in a
    real, unmodified 2026-08-31 capture
    (`tests/fixtures/vimeo/player_salisbury_1212025580.html`) of the same
    video the headless-browser route's own test already uses.

    Uses `json.JSONDecoder().raw_decode()` at the marker's offset rather
    than a regex for the closing brace: `playerConfig` is one huge,
    deeply-nested object (media manifests, ab-test flags, and more), and
    `raw_decode()` parses exactly one valid JSON value starting there and
    stops, ignoring whatever JS statement follows (a trailing `;` here) --
    safe against nested braces in a way a non-greedy regex isn't.

    None for anything that doesn't match this shape (`playerConfig`
    missing, not real JSON, no `text_tracks` list) -- a normal, silent
    "this route doesn't apply here" outcome, not a wall worth reporting;
    only a genuine challenge response is logged (see
    `_fetch_captions_via_player_page_directly()`)."""
    marker = "window.playerConfig = "
    idx = html.find(marker)
    if idx == -1:
        return None
    try:
        config, _end = json.JSONDecoder().raw_decode(html, idx + len(marker))
    except ValueError:
        return None
    if not isinstance(config, dict):
        return None
    tracks = (config.get("request") or {}).get("text_tracks")
    return tracks if isinstance(tracks, list) and tracks else None


# WO-1997 (2026-12-14): the drip's Vimeo Whisper path needs the audio of a
# video whose plain player-page GET got Vimeo's human check (401) but whose
# headless render was served the ordinary player. That render's own
# `window.playerConfig.request.files` carries the signed HLS manifest the
# player itself plays -- confirmed live 2026-12-14 on Salisbury NC
# 1219600094 and Covington 1216910052 (both `dash` + `hls`, no
# `progressive`, host vod-adaptive-ak.vimeocdn.com), and a 5-minute slice
# of that HLS read through media_probe.extract_chunk_audio() transcribed
# cleanly in local Whisper. Opt-in only (`capture_media_url()`), so no
# ordinary resolve -- the webapp, the cloud worker -- changes behaviour.
_MEDIA_CAPTURE: "contextvars.ContextVar[Optional[Dict[str, str]]]" = (
    contextvars.ContextVar("vimeo_media_capture", default=None)
)


# WO-2035: every Vimeo request made inside `record_vimeo_requests()`, as
# (route, result) pairs -- route "fetch" (oEmbed, a video page's title, a
# signed caption file), "player-plain" (the plain GET of the player page) or
# "player-headless" (the headless render); result the HTTP status, or for
# the headless render "challenge" / "ok" / "error". The drip counts these
# per turn for its Vimeo pacing and reads its block signals from them.
# Opt-in like capture_media_url(): nothing records outside the block.
_REQUEST_LOG: "contextvars.ContextVar[Optional[List[Tuple[str, object]]]]" = (
    contextvars.ContextVar("vimeo_request_log", default=None)
)


def _note_request(route: str, result: object) -> None:
    log = _REQUEST_LOG.get()
    if log is not None:
        log.append((route, result))


@contextlib.contextmanager
def record_vimeo_requests() -> Iterator[List[Tuple[str, object]]]:
    """Within this block, each Vimeo request this module makes is appended
    to the yielded list (see _REQUEST_LOG). WO-2035."""
    log: List[Tuple[str, object]] = []
    token = _REQUEST_LOG.set(log)
    try:
        yield log
    finally:
        _REQUEST_LOG.reset(token)


@contextlib.contextmanager
def capture_media_url() -> Iterator[Dict[str, str]]:
    """Within this block, a headless render of a Vimeo player page records
    the page's HLS (or progressive) media URL, and `resolve_video_id()` sets
    it as `server_media_url`, so the local Whisper script
    (`media_probe.transcription_media_url()`) reads real audio instead of
    the iframe page. Yields the video_id -> URL dict it fills."""
    captured: Dict[str, str] = {}
    token = _MEDIA_CAPTURE.set(captured)
    try:
        yield captured
    finally:
        _MEDIA_CAPTURE.reset(token)


def media_url_from_player_html(html: Optional[str]) -> Optional[str]:
    """The media URL in a rendered player page's own `window.playerConfig`
    (`request.files`): the smallest progressive MP4 when there is one, else
    the default CDN's HLS manifest. None when the page carries no config (a
    challenge page, an error page) -- never a guess."""
    marker = "window.playerConfig = "
    idx = (html or "").find(marker)
    if idx == -1:
        return None
    try:
        config, _end = json.JSONDecoder().raw_decode(html, idx + len(marker))
    except ValueError:
        return None
    files = ((config or {}).get("request") or {}).get("files") or {}
    if not isinstance(files, dict):
        return None
    progressive = [
        p
        for p in (files.get("progressive") or [])
        if isinstance(p, dict) and p.get("url")
    ]
    if progressive:
        return sorted(progressive, key=lambda p: p.get("width") or 0)[0]["url"]
    hls = files.get("hls") or {}
    cdns = hls.get("cdns") or {}
    entry = cdns.get(hls.get("default_cdn")) or next(iter(cdns.values()), None)
    url = (entry or {}).get("url") if isinstance(entry, dict) else None
    return url or None


def _choose_text_track(tracks: list) -> Optional[Tuple[str, str]]:
    """`(caption_url, lang)` for the first usable entry in a
    `text_tracks` list -- chosen the same way `_extract_caption_track()`
    picks off the rendered `<track>` elements: the first real
    `kind="subtitles"`/`"captions"` entry with a URL, in listed order.
    No separate language-preference pass exists on that path either, so
    this mirrors it exactly rather than inventing a new rule only here."""
    for track in tracks:
        if not isinstance(track, dict):
            continue
        kind = str(track.get("kind") or "").strip().lower()
        url = str(track.get("url") or "").strip()
        if kind in ("subtitles", "captions") and url:
            return url, str(track.get("lang") or "").strip()
    return None


async def _fetch_player_page_directly(
    video_id: str, privacy_hash: Optional[str]
) -> Tuple[Optional[str], Optional[int]]:
    """`(body, status)` for a plain, unauthenticated GET of the player
    page -- the cheap route tried before ever starting a headless
    browser (WO-1089, 2026-09-26). A module-level function, not a
    classmethod, so a test can monkeypatch it directly -- the same
    pattern this suite already uses for `fetch_via_browser`.

    `status` is still returned on a non-exception failure (a real HTTP
    response, just not a 200) so the caller can tell a genuine challenge
    (401/403/429) apart from every other kind of failure and log it
    specifically; only a raised exception (network error, DNS failure)
    gives back `(None, None)` -- logged here (not by the caller), since
    this is the only place that has the actual exception to name."""
    url = embed_url(video_id, privacy_hash)
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": _UA}) as session:
            async with guarded_get(
                session, url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                status = response.status
                _note_request("player-plain", status)
                body = await read_capped_text(response)
                return body, status
    except Exception as exc:
        _note_request("player-plain", None)
        _log_caption_fallback(
            video_id,
            f"plain-fetch route: request raised {type(exc).__name__}: {exc}",
        )
        return None, None


_PAGE_TITLE_SUFFIX_RE = re.compile(r"\s+on Vimeo\s*$", re.IGNORECASE)


def _title_from_video_page(html: Optional[str]) -> Optional[str]:
    """A video's own title from its plain `vimeo.com/{id}` page: the
    `og:title` meta tag, else `<title>` minus Vimeo's " on Vimeo" suffix
    (both shapes as in tests/fixtures/vimeo/channel_coscouncil.html).
    `None` for a challenge page or a bare Vimeo error title."""
    if not html or _looks_like_challenge_page(html):
        return None
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", attrs={"property": "og:title"})
    title = (meta.get("content") or "").strip() if meta else ""
    if not title and soup.title and soup.title.string:
        title = _PAGE_TITLE_SUFFIX_RE.sub("", soup.title.string).strip()
    if not title or title.lower() == "vimeo" or title.lower().startswith("vimeo /"):
        return None
    return title


def _date_from_title(title: Optional[str]) -> Optional[str]:
    if not title:
        return None
    match = _TITLE_NUMERIC_DATE_RE.search(title)
    if match:
        month, day, year = (int(g) for g in match.groups())
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    match = _TITLE_MONTH_NAME_DATE_RE.search(title)
    if match:
        month = _MONTHS[match.group(1).lower()]
        day, year = int(match.group(2)), int(match.group(3))
        if 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    match = _TITLE_YEAR_FIRST_DATE_RE.search(title)
    if match:
        year = int(match.group(1))
        month = _MONTHS[match.group(2).lower()]
        day = int(match.group(3))
        if 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    match = _TITLE_SHORT_YEAR_DATE_RE.search(title)
    if match:
        month, day, short_year = (int(g) for g in match.groups())
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{2000 + short_year:04d}-{month:02d}-{day:02d}"
    return None


class VimeoAssetFinder(AssetFinder):
    """See this module's docstring for the full live investigation."""

    platform_name = "vimeo"

    async def resolve(
        self, url: str, *, domain_hint: Optional[str] = None
    ) -> ResolvedMeeting:
        if is_vimeo_listing(url):
            candidates = (
                []
                if external_video_requests_off()
                else await self._listing_candidates(url)
            )
            if candidates:
                raise CalendarPageError(
                    "This is a Vimeo channel/showcase listing many meetings, "
                    "not one specific meeting.",
                    candidates,
                )
            return ResolvedMeeting(
                platform=self.platform_name,
                source_url=url,
                video_warnings=[
                    "This looks like a Vimeo channel or showcase page, but we "
                    "couldn't read any meetings off it."
                ],
            )

        parsed = parse_vimeo_video(url)
        if parsed is None:
            return ResolvedMeeting(
                platform=self.platform_name,
                source_url=url,
                video_warnings=["We couldn't find a Vimeo video in this link."],
            )

        video_id, privacy_hash = parsed
        return await self.resolve_video_id(
            video_id,
            privacy_hash=privacy_hash,
            source_url=url,
            domain_hint=domain_hint,
        )

    @classmethod
    async def resolve_video_id(
        cls,
        video_id: str,
        *,
        privacy_hash: Optional[str] = None,
        source_url: Optional[str] = None,
        domain_hint: Optional[str] = None,
    ) -> ResolvedMeeting:
        """Shared entry point for platforms that WRAP Vimeo rather than
        being Vimeo -- today `chicago_elms.py`, which has a real Vimeo
        `videoLink` from its own API and wants the original ELMS URL kept
        as `source_url` (the PrimeGov/CivicWeb delegation pattern, see
        CLAUDE.md).

        `domain_hint` -- the real page/domain known to link to this
        specific video, if the caller has one -- is sent as the oEmbed
        fetch's `Referer` header, which can recover a domain-privacy-
        blocked video (see this module's own docstring, WO-86). Safe to
        pass unconditionally: confirmed live it's a no-op both on an
        unrestricted video and when it names the wrong domain for a
        blocked one -- never worse than omitting it."""
        if external_video_requests_off():
            return ResolvedMeeting(
                platform=cls.platform_name,
                source_url=source_url or canonical_video_url(video_id, privacy_hash),
                external_id=f"vimeo:{video_id}",
                video_url=embed_url(video_id, privacy_hash),
                video_format="vimeo",
            )

        oembed = await cls._fetch_oembed(video_id, privacy_hash, domain_hint)

        # `domain_status_code` is present (and non-200) on a real oEmbed
        # 200 response whenever the video owner has restricted *both*
        # embedding and metadata to specific domains -- confirmed live
        # 2026-08-29 on two real government meetings (Corvallis OR
        # `1220285695`, Harpswell ME `1131371113`): `player.vimeo.com/
        # video/{id}` itself 403s with a real "Sorry ... privacy settings"
        # page in this state, not just a stripped oEmbed body. This is a
        # DIFFERENT, worse case than an oEmbed fetch simply failing
        # (network error, non-200, bad JSON) -- that case's embed still
        # works in the browser (confirmed live on a real Salisbury NC
        # sample: `player.vimeo.com` there answers 401, not 403, and a
        # real browser plays it fine), so only THIS specific signal means
        # the embed itself is genuinely broken on this domain.
        blocked = isinstance(oembed, dict) and oembed.get("domain_status_code") not in (
            None,
            200,
        )

        if blocked:
            return ResolvedMeeting(
                platform=cls.platform_name,
                source_url=source_url or canonical_video_url(video_id, privacy_hash),
                external_id=f"vimeo:{video_id}",
                video_warnings=[EMBED_DOMAIN_RESTRICTED_WARNING],
            )

        title = (oembed or {}).get("title") or None
        if not title:
            # Vimeo's oEmbed 404s for some real, playable videos (Beaufort
            # County NC `844049346`, WO-196) while the plain video page
            # still names the meeting -- read its og:title/<title> so the
            # meeting isn't left untitled. Fills a blank only.
            title = await cls._fetch_page_title(video_id, privacy_hash, domain_hint)
        resolved = ResolvedMeeting(
            platform=cls.platform_name,
            source_url=source_url or canonical_video_url(video_id, privacy_hash),
            external_id=f"vimeo:{video_id}",
            title=title,
            date=_date_from_title(title) or cls._upload_date(oembed),
            jurisdiction=cls._jurisdiction(oembed),
            video_channel=cls._owner_slug(oembed),
            video_url=embed_url(video_id, privacy_hash),
            video_format="vimeo",
            transcript_warnings=[_NO_CAPTIONS_WARNING],
        )
        if oembed is None:
            # The embed itself still works -- the player fetches its own
            # (signed) config in the browser, which is exactly the request
            # this server can't make. Only the metadata is missing.
            resolved.video_warnings = [
                "We couldn't read this video's details from Vimeo, but the player "
                "above should still work."
            ]

        # See this module's docstring for both routes tried here: the
        # cheap plain-fetch route (WO-1089, 2026-09-26) is tried first,
        # then the headless-browser render (2026-08-31) whenever that
        # can't be used. Purely additive -- any failure on either route
        # (Playwright unavailable, no <track>/no `text_tracks`, a
        # Cloudflare challenge, a signed fetch failing) leaves the
        # video-only `_NO_CAPTIONS_WARNING` set above untouched, and is
        # logged (see `_log_caption_fallback()`).
        cues, caption_language = await cls._fetch_captions(video_id, privacy_hash)
        captured = _MEDIA_CAPTURE.get()
        if captured is not None and captured.get(video_id):
            resolved.server_media_url = captured[video_id]
        if cues:
            resolved.segments = [TranscriptSegment(**cue) for cue in cues]
            resolved.transcript_language = caption_language
            resolved.transcript_warnings = []
            if caption_language and caption_language != "en":
                resolved.transcript_warnings.append(
                    f"These captions appear to be in '{caption_language}', not "
                    "'en' -- no matching-language track was found for this meeting."
                )
            if is_likely_garbled(cues):
                resolved.transcript_warnings.append(
                    "This transcript looks garbled at the source (not a parsing "
                    "bug on our end) -- treat it as approximate."
                )
        return resolved

    @classmethod
    async def _fetch_captions(
        cls, video_id: str, privacy_hash: Optional[str]
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        """`(cues, language)`, trying the cheap plain-fetch route first
        (WO-1089, 2026-09-26) and only starting a headless browser when
        that route can't be used -- see this module's docstring for why
        the cheap route sometimes works and sometimes doesn't. Every
        failure reason on either route is logged (see
        `_log_caption_fallback()`); this method itself never raises, so
        `resolve_video_id()` can always fall back to the video-only
        warning."""
        cues, language = await cls._fetch_captions_via_player_page_directly(
            video_id, privacy_hash
        )
        if cues:
            return cues, language
        return await cls._fetch_captions_via_headless_browser(video_id, privacy_hash)

    @classmethod
    async def _fetch_captions_via_player_page_directly(
        cls, video_id: str, privacy_hash: Optional[str]
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        """`(cues, language)` for the real signed caption track read
        straight out of a plain, unauthenticated GET of the player page's
        own `window.playerConfig.request.text_tracks` (see this module's
        docstring) -- or `(None, None)` on any failure, including a
        genuine challenge (in which case that's logged and this falls
        back to the headless-browser route, never attempting to get past
        the challenge itself, per CLAUDE.md's "politely" rule)."""
        body, status = await _fetch_player_page_directly(video_id, privacy_hash)
        if status is None:
            # `_fetch_player_page_directly()` already logged the exception
            # reason (it has the exception itself; this method only ever
            # sees the (None, None) result of it).
            return None, None
        if status in _CHALLENGE_STATUSES or _looks_like_challenge_page(body):
            _log_caption_fallback(
                video_id,
                f"plain-fetch route: player page returned a challenge (HTTP {status})",
            )
            return None, None
        if status != 200:
            _log_caption_fallback(
                video_id, f"plain-fetch route: player page returned HTTP {status}"
            )
            return None, None
        if not body:
            _log_caption_fallback(
                video_id, "plain-fetch route: player page body was empty"
            )
            return None, None

        tracks = _extract_text_tracks_from_player_page(body)
        if not tracks:
            _log_caption_fallback(
                video_id,
                "plain-fetch route: no window.playerConfig text_tracks found",
            )
            return None, None
        chosen = _choose_text_track(tracks)
        if chosen is None:
            _log_caption_fallback(
                video_id, "plain-fetch route: no usable text_tracks entry"
            )
            return None, None
        caption_url, lang = chosen

        caption_body = await cls._fetch(caption_url)
        if not caption_body:
            _log_caption_fallback(
                video_id, "plain-fetch route: signed caption URL fetch failed"
            )
            return None, None
        cues, _fallback_text = parse_captions_by_extension(caption_url, caption_body)
        if not cues:
            _log_caption_fallback(
                video_id, "plain-fetch route: caption file parsed to zero cues"
            )
            return None, None
        language = detect_language_from_texts(c.get("text") for c in cues) or (
            lang.split("-")[0].lower() if lang else None
        )
        return cues, language

    @classmethod
    async def _fetch_captions_via_headless_browser(
        cls, video_id: str, privacy_hash: Optional[str]
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        """`(cues, language)` for the real signed caption track a headless
        render of the player page exposes (see this module's docstring),
        or `(None, None)` on any failure -- never raises, so a caller can
        always fall back to the video-only warning. `language` prefers the
        real detected language of the cue text (same
        `detect_language_from_texts()` every other adapter uses) over the
        track's own `srclang`, which on the one real sample checked reads
        "en-x-autogen" (a BCP-47 auto-generated-caption tag, not a plain
        ISO 639-1 code) rather than a clean "en"."""
        try:
            html = await asyncio.wait_for(
                # WO-1997: a page that IS the human check comes back at
                # once (no settle wait) and is treated as gated below --
                # never waited on, clicked or retried.
                fetch_via_browser(
                    embed_url(video_id, privacy_hash),
                    stop_if=_looks_like_challenge_page,
                ),
                timeout=30,
            )
        except HeadlessBrowserUnavailable:
            _log_caption_fallback(video_id, "no headless browser available")
            return None, None
        except asyncio.TimeoutError:
            _note_request("player-headless", "error")
            # `fetch_via_browser()`'s own `page.goto()` already has a 20s
            # timeout, but that only bounds page navigation -- the shared
            # module-level browser launch/reuse in headless_browser.py has
            # no timeout of its own, and a stuck launch (confirmed live:
            # reusing a browser bound to a since-closed event loop) hangs
            # indefinitely rather than raising. This outer bound makes
            # "no captions" a guaranteed worst case instead of a hung
            # request -- never worse than the video-only fallback below.
            _log_caption_fallback(video_id, "headless browser fetch timed out")
            return None, None
        except Exception as exc:
            _note_request("player-headless", "error")
            _log_caption_fallback(
                video_id,
                f"headless route: fetch raised {type(exc).__name__}: {exc}",
            )
            logger.warning(
                "Vimeo headless caption fetch failed for %s", video_id, exc_info=True
            )
            return None, None

        _note_request(
            "player-headless", "challenge" if _looks_like_challenge_page(html) else "ok"
        )
        if _looks_like_challenge_page(html):
            # WO-1997: the headless render got the human check too. Said
            # plainly (this used to read as "no <track>", see
            # scripts/fetch_vimeo_transcripts.py), and never retried or
            # waited out here.
            _log_caption_fallback(
                video_id, "headless route: player page returned a challenge"
            )
            return None, None
        captured = _MEDIA_CAPTURE.get()
        if captured is not None:
            media = media_url_from_player_html(html)
            if media:
                captured[video_id] = media
        track = _extract_caption_track(html)
        if track is None:
            _log_caption_fallback(video_id, "no <track> element found on player page")
            return None, None
        caption_url, srclang = track

        body = await cls._fetch(caption_url)
        if not body:
            _log_caption_fallback(video_id, "signed caption URL fetch failed")
            return None, None
        cues, _fallback_text = parse_captions_by_extension(caption_url, body)
        if not cues:
            _log_caption_fallback(video_id, "caption file parsed to zero cues")
            return None, None
        language = detect_language_from_texts(c.get("text") for c in cues) or (
            srclang.split("-")[0].lower() if srclang else None
        )
        return cues, language

    @staticmethod
    def _upload_date(oembed: Optional[dict]) -> Optional[str]:
        """Vimeo's own `upload_date` ("2026-07-22 10:01:23"), used only
        when the title carries no real meeting date. It's the *upload*
        timestamp -- on every real sample checked that's the meeting day
        or the morning after -- so it's a genuine approximation, not a
        published agenda date. Preferred over no date at all, since the
        Archive sorts and dates every permanent page."""
        raw = (oembed or {}).get("upload_date") or ""
        return raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", raw) else None

    @staticmethod
    def _owner_slug(oembed: Optional[dict]) -> Optional[str]:
        """The owning account's URL slug ("citysalisburync" from
        `author_url` https://vimeo.com/citysalisburync) -- the key a
        `tenant_overrides.csv` `match=channel=<slug>` row for vimeo.com is
        written against (gov-id audit, 2026-09-10; the 17 Vimeo rules in
        the shared-host study were learned from exactly this field). None
        when oEmbed was blocked or carried no author."""
        author_url = ((oembed or {}).get("author_url") or "").rstrip("/")
        slug = author_url.rsplit("/", 1)[-1].strip().lower() if author_url else ""
        return slug or None

    @staticmethod
    def _jurisdiction(oembed: Optional[dict]) -> Optional[str]:
        """oEmbed's `author_name` is a Vimeo *account* name, not a
        jurisdiction -- real values range from "City of Sebastopol"
        (usable) through "CitySalisburyNC" / "cityofcorvallis" (glued) to
        "COC" (Chicago's, meaningless out of context). A confirmed real
        institutional-suffix subcategory ("Hopkins Public Schools",
        "Peters Township School District" -- see
        `jurisdiction_enrich.strip_institutional_suffix()`'s own comment)
        is stripped first, since the suffix is never part of the place's
        own proper name. Run through the same Census-validated
        `validated_label_extract()` every other adapter uses, which
        declines rather than guessing -- so a genuinely unrecoverable
        Vimeo account name (no place name anywhere in it, e.g. "District
        113 Media") still carries no jurisdiction at all. That's the
        honest outcome, not a bug: see BACKLOG.md. A separate, narrower
        fallback (`_KNOWN_ACCOUNT_JURISDICTIONS`) covers the one real
        remaining category this can't reach at all: a glued abbreviation
        ("UMTownship") with no generic split/validate path to its real
        name.

        An account name already shaped "X, State" (e.g. "City of Medina,
        Minnesota") is checked directly, the same way `youtube.py`'s
        `_jurisdiction()` comma-branch does -- real only if the part
        before the comma independently validates as a real place/county
        on its own, OR the part after the comma is itself a real state/
        province that genuinely lists the name
        (`jurisdiction_enrich.resolve_claimed_state()`, added WO-70
        2026-08-30 for BACKLOG.md's "already 'X, State'-shaped" entry --
        "Medina" alone is ambiguous across 6 states, but this exact
        account name already names the real one). Added here to mirror
        `youtube.py`, which this docstring already said `_jurisdiction()`
        was "the direct model" for -- before this, Vimeo had no
        comma-handling at all and a comma-shaped account name fell
        through to the glued-label path below, which isn't built for
        spaces/commas and declines.
        """
        raw_author = ((oembed or {}).get("author_name") or "").strip()
        if not raw_author:
            return None
        if raw_author in _KNOWN_ACCOUNT_JURISDICTIONS:
            return _KNOWN_ACCOUNT_JURISDICTIONS[raw_author]
        if "," in raw_author:
            base = raw_author.split(",", 1)[0].strip()
            claimed_state = raw_author.split(",", 1)[1].strip()
            if (
                jurisdiction_enrich.lookup_city_state(base)
                or jurisdiction_enrich.lookup_county_state(base)
                or jurisdiction_enrich.is_literal_known_place(base)
                or jurisdiction_enrich.resolve_claimed_state(base, claimed_state)
            ):
                return jurisdiction_enrich.enrich_jurisdiction_text(
                    raw_author, netloc="vimeo.com"
                )
            return None
        author = jurisdiction_enrich.strip_institutional_suffix(raw_author)
        label = jurisdiction_enrich.validated_label_extract(author)
        if not label:
            return None
        # `validated_label_extract()` is built for glued subdomain labels,
        # so it title-cases what it returns ("City Of Sebastopol"). When
        # the account name was already real free text that validated
        # as-is, keep the account's own casing ("City of Sebastopol") --
        # these end up on public permanent pages.
        if label.lower() == author.lower():
            label = author
        return jurisdiction_enrich.enrich_jurisdiction_text(label, netloc="vimeo.com")

    @classmethod
    async def _fetch_oembed(
        cls,
        video_id: str,
        privacy_hash: Optional[str],
        domain_hint: Optional[str] = None,
    ) -> Optional[dict]:
        target = canonical_video_url(video_id, privacy_hash)
        referer = _referer_from_domain_hint(domain_hint)
        body = await cls._fetch(
            _OEMBED_ENDPOINT + quote(target, safe=""), referer=referer
        )
        if not body:
            return None
        try:
            payload = json.loads(body)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    @classmethod
    async def _fetch_page_title(
        cls,
        video_id: str,
        privacy_hash: Optional[str],
        domain_hint: Optional[str] = None,
    ) -> Optional[str]:
        body = await cls._fetch(
            canonical_video_url(video_id, privacy_hash),
            referer=_referer_from_domain_hint(domain_hint),
        )
        return _title_from_video_page(body)

    @classmethod
    async def _listing_candidates(cls, url: str) -> List[CalendarCandidate]:
        """Every showcase/channel listing page checked live server-renders
        a JSON-LD `ItemList` of `VideoObject`s. Read from that structured
        blob rather than by scraping the (client-rendered, class-hashed)
        visible markup.

        A trailing `/embed` is stripped before fetching -- confirmed live
        that shape server-renders zero JSON-LD (a bare iframe shell),
        while the identical listing at the un-suffixed URL carries the
        real `ItemList` this method depends on."""
        html = await cls._fetch(_LISTING_EMBED_SUFFIX_RE.sub("", url))
        if not html:
            return []
        candidates: List[CalendarCandidate] = []
        seen: set[str] = set()
        soup = BeautifulSoup(html, "html.parser")
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                blob = json.loads(script.string or "")
            except ValueError:
                continue
            for video in cls._iter_video_objects(blob):
                target = (
                    video.get("url")
                    or video.get("embedUrl")
                    or video.get("embedURL")
                    or ""
                )
                parsed = parse_vimeo_video(target) if target else None
                if not parsed:
                    continue
                video_id, privacy_hash = parsed
                if video_id in seen:
                    continue
                seen.add(video_id)
                title = (video.get("name") or "").strip()
                candidates.append(
                    CalendarCandidate(
                        title=title or f"Vimeo video {video_id}",
                        date=_date_from_title(title)
                        or (video.get("uploadDate") or "")[:10],
                        url=canonical_video_url(video_id, privacy_hash),
                    )
                )
        return candidates

    @classmethod
    def _iter_video_objects(cls, blob):
        """JSON-LD here nests differently between the two listing shapes
        (a showcase's `ItemList.itemListElement[]` holds `VideoObject`s
        directly; a channel's holds `ListItem`s wrapping them in `item`),
        and the top level is sometimes a list of graphs -- so walk the
        whole structure for anything `@type: VideoObject` rather than
        hardcoding either path."""
        if isinstance(blob, list):
            for entry in blob:
                yield from cls._iter_video_objects(entry)
        elif isinstance(blob, dict):
            if blob.get("@type") == "VideoObject":
                yield blob
            for value in blob.values():
                if isinstance(value, (list, dict)):
                    yield from cls._iter_video_objects(value)

    @staticmethod
    async def _fetch(url: str, referer: Optional[str] = None) -> Optional[str]:
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": _UA}) as session:
                extra_headers = {"Referer": referer} if referer else None
                async with guarded_get(
                    session,
                    url,
                    timeout=aiohttp.ClientTimeout(total=20),
                    headers=extra_headers,
                ) as response:
                    _note_request("fetch", response.status)
                    if response.status != 200:
                        logger.warning(
                            "Vimeo fetch got HTTP %s for %s", response.status, url
                        )
                        return None
                    return await read_capped_text(response)
        except Exception:
            _note_request("fetch", None)
            logger.warning("Vimeo fetch failed for %s", url, exc_info=True)
            return None


# --- Listing a video's OWNER account (2026-10-02, rtr-findmeeting request) ---
#
# A bare Vimeo video link (`vimeo.com/{id}`, `vimeo.com/{id}/{hash}`,
# `player.vimeo.com/video/{id}`) is often a weak find -- a parade, a promo
# -- while the same account carries the real meetings. These functions
# list that account so Meeting Finder's List step can look beside the
# weak video. Every step was confirmed live 2026-10-02 before it was
# written, from an office Mac, with the module's own `_UA`, one request
# at a time:
#
# 1. oEmbed's `author_url` names the owner (`_owner_slug()`), e.g.
#    `player.vimeo.com/video/168650512` -> `https://vimeo.com/malvernetv`.
#    When the owner hid the video from Vimeo (Tarentum PA's `391007677`),
#    oEmbed answers 200 with NO title and NO author -- and both
#    `vimeo.com/391007677` and the player page answer with a real
#    "verify you're a human" / Turnstile page. Per CLAUDE.md that is
#    where we stop: the owner is unknown, and nothing tries to pass it.
# 2. Vimeo's old public "simple API",
#    `vimeo.com/api/v2/{owner}/videos.json?page=N`, still answers a plain
#    unauthenticated GET with real JSON: 20 newest videos per page (id,
#    title, url, upload_date, duration, embed_privacy). Pages 1-3 work;
#    page 4 is a 403 "You are not permitted" page (MalverneTV, which has
#    387 videos), so 60 newest is the ceiling. A missing owner is a 404.
# 3. Fallback when (2) fails: the owner's RSS feed,
#    `vimeo.com/{owner}/videos/rss` -- 200 `application/rss+xml`, the 10
#    newest, each with title, `pubDate`, `vimeo.com/{id}` link and a
#    `player.vimeo.com/video/{id}?h={hash}` player URL.
# 4. NOT used: the owner's page (`vimeo.com/{owner}` and `/videos`). Its
#    raw HTML JSON-LD carries video ids but no titles, so it is worse than
#    (2) and (3); and no headless render is needed while (2)/(3) work.
#
# Only JSON/RSS is parsed, so a challenge page (HTML) on any step simply
# reads as "nothing listed" -- never something this code tries to get past.
_V2_VIDEOS_URL = "https://vimeo.com/api/v2/{owner}/videos.json?page={page}"
_V2_PAGE_SIZE = 20
_V2_MAX_PAGES = 3
_USER_RSS_URL = "https://vimeo.com/{owner}/videos/rss"
# A Vimeo account slug as `author_url` carries it: letters, digits,
# underscore (`malvernetv`, `user142310876`, `ncf`). Anything else (a
# path, a reserved word) is not an owner this code will build a URL for.
_OWNER_SLUG_RE = re.compile(r"^[a-z0-9_]{2,64}$")
_RESERVED_OWNER_SLUGS = frozenset(
    {"api", "channels", "showcase", "groups", "album", "event", "video", "videos"}
)

_MEDIA_RSS_NS = "http://search.yahoo.com/mrss/"

LISTER_V2_API = "vimeo_owner_v2_api"
LISTER_RSS = "vimeo_owner_rss"


@dataclass
class VimeoOwnerListing:
    """What `list_owner_videos()` found. `candidates` uses the same
    `CalendarCandidate` shape (title/date/url) as every `CalendarPageError`
    pick-list, newest first, the input video included when the owner's
    list carries it. `source` is `LISTER_V2_API`, `LISTER_RSS`, or None
    when nothing was listed; `note` says why in plain words."""

    video_id: Optional[str] = None
    # The input video's own title and date, from the same oEmbed call --
    # so a caller can keep the input video as a real, titled candidate
    # even when the owner's list doesn't reach it.
    video_title: Optional[str] = None
    video_date: Optional[str] = None
    owner_slug: Optional[str] = None
    owner_name: Optional[str] = None
    owner_url: Optional[str] = None
    source: Optional[str] = None
    pages_read: int = 0
    candidates: List[CalendarCandidate] = field(default_factory=list)
    note: str = ""


def _candidate_from_parts(
    video_id: str, privacy_hash: Optional[str], title: str, fallback_date: str
) -> CalendarCandidate:
    title = (title or "").strip()
    return CalendarCandidate(
        title=title or f"Vimeo video {video_id}",
        date=_date_from_title(title) or (fallback_date or "")[:10],
        url=canonical_video_url(video_id, privacy_hash),
    )


def parse_v2_videos_json(body: Optional[str]) -> Optional[List[CalendarCandidate]]:
    """One page of `vimeo.com/api/v2/{owner}/videos.json` -> candidates,
    in the API's own newest-first order. None when the body is not that
    JSON list at all (a 403/404 HTML page, a challenge page); `[]` for a
    real but empty page."""
    if not body:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if not isinstance(payload, list):
        return None
    out: List[CalendarCandidate] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        parsed = parse_vimeo_video(str(row.get("url") or ""))
        video_id = parsed[0] if parsed else str(row.get("id") or "")
        if not re.fullmatch(_ID, video_id):
            continue
        out.append(
            _candidate_from_parts(
                video_id,
                parsed[1] if parsed else None,
                str(row.get("title") or ""),
                str(row.get("upload_date") or ""),
            )
        )
    return out


def parse_user_rss(body: Optional[str]) -> Optional[List[CalendarCandidate]]:
    """`vimeo.com/{owner}/videos/rss` -> candidates, newest first. The
    privacy hash is read off each item's `media:player` URL (`?h=`), so a
    hashed video keeps the URL its player needs. None when the body is
    not an RSS feed (a 403/404 page, a challenge page)."""
    if not body or "<rss" not in body[:500]:
        return None
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return None
    out: List[CalendarCandidate] = []
    for item in root.iter("item"):
        player = item.find(f"{{{_MEDIA_RSS_NS}}}content/{{{_MEDIA_RSS_NS}}}player")
        parsed = (
            parse_vimeo_video(player.get("url", "")) if player is not None else None
        )
        parsed = parsed or parse_vimeo_video((item.findtext("link") or "").strip())
        if not parsed:
            continue
        pub_date = ""
        try:
            pub_date = parsedate_to_datetime(
                (item.findtext("pubDate") or "").strip()
            ).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            pub_date = ""
        out.append(
            _candidate_from_parts(
                parsed[0], parsed[1], item.findtext("title") or "", pub_date
            )
        )
    return out


def owner_slug_from_author_url(author_url: Optional[str]) -> Optional[str]:
    """`https://vimeo.com/malvernetv` -> `malvernetv`, or None for
    anything that is not a plain one-segment Vimeo account URL."""
    if not author_url:
        return None
    parsed = urlparse(author_url)
    if not is_vimeo_host(parsed.netloc):
        return None
    slug = parsed.path.strip("/").lower()
    if not _OWNER_SLUG_RE.match(slug) or slug in _RESERVED_OWNER_SLUGS:
        return None
    return slug


async def list_owner_videos(
    url: str,
    *,
    max_pages: int = _V2_MAX_PAGES,
    enough: Optional[Callable[[List[CalendarCandidate]], bool]] = None,
    domain_hint: Optional[str] = None,
) -> VimeoOwnerListing:
    """List the account that owns the Vimeo video at `url` -- see the
    comment block above for every step and what was confirmed live.

    Reads up to `max_pages` (at most 3, Vimeo's own limit) pages of the
    owner's newest videos, stopping early when a page is short (the end of
    the account) or `enough(candidates_so_far)` says the caller has what
    it needs. Falls back to the owner's RSS feed only when the first API
    page cannot be read. Never raises for an ordinary failure: an empty
    `candidates` list with a plain `note` is the answer then."""
    parsed = parse_vimeo_video(url)
    if parsed is None:
        return VimeoOwnerListing(note="not a single Vimeo video link")
    video_id, privacy_hash = parsed
    listing = VimeoOwnerListing(video_id=video_id)

    oembed = await VimeoAssetFinder._fetch_oembed(video_id, privacy_hash, domain_hint)
    if oembed is None:
        listing.note = "Vimeo's oEmbed lookup failed, so the owner is unknown"
        return listing
    author_url = (oembed.get("author_url") or "").strip() or None
    listing.video_title = (oembed.get("title") or "").strip() or None
    listing.video_date = _date_from_title(
        listing.video_title
    ) or VimeoAssetFinder._upload_date(oembed)
    listing.owner_name = (oembed.get("author_name") or "").strip() or None
    listing.owner_slug = owner_slug_from_author_url(author_url)
    if listing.owner_slug is None:
        listing.note = (
            "Vimeo's oEmbed names no owner for this video (the owner hid it), "
            "so the account can't be listed"
        )
        return listing
    listing.owner_url = f"https://vimeo.com/{listing.owner_slug}"

    candidates: List[CalendarCandidate] = []
    seen: set[str] = set()
    pages = max(1, min(max_pages, _V2_MAX_PAGES))
    for page in range(1, pages + 1):
        body = await VimeoAssetFinder._fetch(
            _V2_VIDEOS_URL.format(owner=listing.owner_slug, page=page)
        )
        rows = parse_v2_videos_json(body)
        if rows is None:
            break
        listing.pages_read = page
        listing.source = LISTER_V2_API
        for row in rows:
            key = parse_vimeo_video(row["url"])[0]
            if key not in seen:
                seen.add(key)
                candidates.append(row)
        if len(rows) < _V2_PAGE_SIZE or (enough is not None and enough(candidates)):
            break

    if listing.source is None:
        rss_rows = parse_user_rss(
            await VimeoAssetFinder._fetch(
                _USER_RSS_URL.format(owner=listing.owner_slug)
            )
        )
        if rss_rows is not None:
            listing.source = LISTER_RSS
            candidates = rss_rows

    listing.candidates = candidates
    if listing.source is None:
        listing.note = (
            f"owner {listing.owner_slug} found, but neither Vimeo's public video "
            "list nor its RSS feed could be read"
        )
    else:
        listing.note = (
            f"owner {listing.owner_slug} ({listing.owner_name or 'no name'}): "
            f"{len(candidates)} newest video(s) listed via "
            f"{'the public v2 API' if listing.source == LISTER_V2_API else 'RSS'}"
        )
    return listing

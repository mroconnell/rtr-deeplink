import asyncio
import logging
import re
import time
from datetime import date as _date
from typing import List, Optional
from urllib.parse import quote, urlparse

import aiohttp

from .base import AssetFinder, CalendarCandidate, CalendarPageError
from .models import ResolvedMeeting, TranscriptSegment
from ..utils import jurisdiction_enrich
from ..utils.meeting_body import stated_body
from ..utils.url_guard import read_capped_bytes
from ..utils.vtt_parser import (
    decode_vtt_bytes,
    detect_language_from_texts,
    is_likely_garbled,
    parse_captions_by_extension,
)

# CHAMP/ChampDS -- confirmed live 2026-08-13 against 6 independent real
# customers (Atlanta GA, Auburn NY, Gillette WY, Marlborough MA, Saco ME,
# Worcester MA), found by the user via a real Atlanta example
# (play.champds.com/atlantaga/event/1227). Every customer shares the
# exact same play.champds.com domain, with the customer as a path
# segment (`/{customer}/event/{id}`), not a subdomain -- unlike most
# platforms in this repo, no per-customer domain variation to worry
# about. The real page itself is a client-side-only shell (curl'd
# directly, confirmed empty -- title/date/player all start blank in the
# markup and get filled in by cds.event.js after load); the real data
# lives behind a plain, unauthenticated JSON GET at the same path on a
# different host: play.champds.com -> playapi.champds.com (mirrors
# cds.common.js's own client-side HOST-splicing logic).
_EVENT_PATH_RE = re.compile(r"/([^/]+)/event/(\d+)")


def event_page_url(customer: str, event_id: str) -> str:
    """ChampDS's own event page, the iframe player for a VOD2-only meeting.
    The page reads a start time from `/s/{seconds}` appended to this path
    (A9, 2026-10-17); the frontends add that, never this function."""
    return f"https://play.champds.com/{customer}/event/{event_id}"


logger = logging.getLogger("rtr_deeplink.champds")

# Hub pick list (2026-10-06): a pasted account page (`play.champds.com/{cust}`,
# an archive or live page) names no single meeting, so `resolve()` raises
# `CalendarPageError` with up to 15 past meetings (recorded first, each group
# newest first) from `list_archive_events`, held to two search requests, and
# cached per customer and archive for a few minutes. No Meeting Finder import.
_HUB_LIST_LIMIT = 15
_HUB_SEARCH_TERMS = ("meeting", "council")
_HUB_CACHE_TTL_SECONDS = 300
_HUB_CACHE_MAX = 200
_hub_cache: dict = {}

# WO-1045: shown when the only video is VOD2 (see ChampDSAssetFinder's
# docstring). Distinct from "No video found" on purpose -- the video
# exists, it just only plays inside ChampDS's own player.
_STREAM_ONLY_WARNING = (
    "ChampDS only streams this video inside its own player, so ChampDS's "
    "page for this meeting is shown here. Press play inside it. Clicking "
    "the transcript reloads that page at the moment you clicked."
)

# WO-308 (2026-09-12): the missing "list what's on this customer" step.
# `ChampDSAssetFinder.resolve()` only ever handles one already-known
# `/event/{id}` URL -- there was no way to find a customer's *recent*
# meetings at all. rtr-discovery has no ChampDS enumerator either (only
# a CDN host-group scan, `cdx-scans/champds_tenants_with_examples.csv`),
# confirmed by checking it before building this.
#
# Found the real data source by driving a real tenant page
# (play.champds.com/atlantaga/event/1077) in a browser and reading its
# JS, then confirming every candidate with plain curl -- no JS execution
# needed to fetch it. Two customer-level playapi.champds.com endpoints
# exist:
#   - `GET /{customer}/archive/{archive_id}` -- lists the customer's
#     "archive groups" (one row per meeting body, e.g. "City Council",
#     "Committee on Council" for Atlanta) but carries no events at all,
#     confirmed against the real Atlanta response (top-level keys are
#     only Customer/Archive/ArchiveGroups/CDSECI).
#   - `GET /{customer}/archive/{archive_id}/search/{query}` -- a plain,
#     unauthenticated keyword search (the same call cds.search.js's
#     "Search Archive" widget makes with `ARCHIVE_ID`/`CUSTOMER_ACCESS_ID`
#     filled in) that DOES return real events: CustomerEventID (the id
#     `resolve()`'s own `/event/{id}` URL takes), EventTitle,
#     EventDateTimeLocal. Confirmed live on two independent real
#     customers, Atlanta GA (archive_id 1, "Main") and Auburn NY (also
#     archive_id 1) -- both existing champds.py customers from the
#     original 2026-08-13 confirmation. `archive_id=1` is used as the
#     default rather than discovered per-customer because both real
#     customers checked have their primary archive at id 1 and there is
#     no unauthenticated "list archives" endpoint to look it up first;
#     unconfirmed whether every ChampDS customer's main archive is
#     always id 1.
#
# Three confirmed-live quirks that shape this function:
#   1. There is no "list everything" call -- the server requires a
#      search term at least 4 characters long (a shorter one, or the
#      empty string, returns `{"Error": "SEARCH_TOO_SHORT"}` with HTTP
#      200, not a 4xx). So this searches a fixed list of generic terms
#      that cover most meeting-body names (council, board, commission,
#      committee, session, hearing, meeting) and unions the results by
#      `CustomerEventID`, rather than a single "recent" call.
#   2. **Results are NOT sorted by date** -- confirmed live: Atlanta's
#      own "meeting" search returned event 1249 (2026-08-17) ahead of
#      1259 (2026-09-03) and 1257 (2026-09-01), out of date order. This
#      function always re-sorts by `EventDateTimeLocal` before
#      returning, never trusts API order.
#   3. `CustomerEventID` (used in `/event/{id}` URLs, and what this
#      function returns) is a different id from `EventMediaTargetID`
#      (an internal media-file id) -- confirmed on the same real rows;
#      only `CustomerEventID` is usable with `ChampDSAssetFinder`.
#
# This is a best-effort listing, not a complete one -- a customer whose
# meeting titles don't contain any of the default search terms (e.g. a
# body named only by an acronym) would be under-counted. Good enough for
# "find recent meetings to hand-check," the brief's actual ask; a
# caller wanting more coverage can pass its own `search_terms`.
_DEFAULT_LISTING_SEARCH_TERMS = (
    "meeting",
    "council",
    "board",
    "commission",
    "committee",
    "session",
    "hearing",
)


# ChampDS listing (2026-10-02): `EventMediaClassID` on each search row
# says whether the event has a recording at all. Confirmed live on Signal
# Mountain TN by resolving 10 events across all three values: 2 = a
# recording exists (4 of 4 had a VOD2 stream); 0 and 1 = no recording
# (6 of 6 had neither a download link nor a VOD2 stream; 1 is an event
# scheduled on a live channel, 0 has no media target). Class 2 does NOT
# mean a playable download: Signal Mountain has 193 class-2 events and
# only 5 download links. Nothing in a search row tells the two apart.
# Since 2026-10-16 (Ryan) that no longer matters to Meeting Finder: a
# VOD2-only recording counts as video (a tier-3 find), so class 2 alone
# decides it and the per-event download check was removed.
MEDIA_CLASS_RECORDED = 2

_NOT_A_CUSTOMER_SEGMENTS = frozenset(
    {"caption", "att", "download-media", "vod", "_common", "event", "archive", "live"}
)


def parse_account_url(url: str) -> Optional[tuple]:
    """`(customer, archive_id)` for any ChampDS page that names a customer,
    or None. Every shape below was confirmed live 2026-10-02:
    `play.champds.com/largofl` (the bare account page),
    `/thompsonsstationtn/archive/1` (an archive page; its id is kept --
    Atlanta GA, Fulton County GA and Lincolnwood IL also have
    `/archive/2`), `/signalmountaintn/live/5` (a live channel page -- the
    number is a channel, not an archive, so archive 1 is used), and
    `/{customer}/event/{id}` (one meeting). `playapi.champds.com` paths
    take the same shape. A path that starts with a ChampDS file prefix
    (`/CAPTION/`, `/ATT/`, `/DOWNLOAD-MEDIA/`, `/VOD/`, `/_COMMON/`) names
    no account page and returns None."""
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = parsed.netloc.lower().split(":")[0]
    if host not in ("play.champds.com", "playapi.champds.com"):
        return None
    segs = [s for s in parsed.path.split("/") if s]
    if not segs or segs[0].lower() in _NOT_A_CUSTOMER_SEGMENTS:
        return None
    archive_id = 1
    if len(segs) >= 3 and segs[1].lower() == "archive" and segs[2].isdigit():
        archive_id = int(segs[2])
    return segs[0].lower(), archive_id


async def list_archive_events(
    customer: str,
    *,
    archive_id: int = 1,
    limit: int = 10,
    search_terms: tuple = _DEFAULT_LISTING_SEARCH_TERMS,
) -> List[dict]:
    """Recent events for a ChampDS customer, newest first --
    `{"event_id", "title", "date", "event_datetime_local", "event_url",
    "media_class_id"}` per item, `event_url` ready to feed straight into
    `ChampDSAssetFinder.resolve()`. See the module-level comment above
    this function for the real API shape and its three confirmed quirks
    (no "list all" call, unsorted results, two different id fields), and
    `MEDIA_CLASS_RECORDED` for what `media_class_id` means.
    Skips any search term whose request fails, times out, or comes back
    as `{"Error": ...}` (e.g. a too-short term) rather than raising --
    one bad term should not lose the others."""
    seen: dict = {}
    # 2026-10-02: the same browser User-Agent the event resolve already
    # sends (the search calls had aiohttp's default one).
    async with aiohttp.ClientSession(headers=ChampDSAssetFinder().headers) as session:
        for term in search_terms:
            url = (
                f"https://playapi.champds.com/{customer}/archive/{archive_id}"
                f"/search/{quote(term)}"
            )
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=20)
                ) as response:
                    if response.status != 200:
                        continue
                    data = await response.json(content_type=None)
            except asyncio.TimeoutError:
                continue
            except aiohttp.ClientError:
                continue
            except Exception:
                continue
            if not data or data.get("Error"):
                continue
            for event in (data.get("SearchResult") or {}).get("Events") or []:
                event_id = event.get("CustomerEventID")
                if not event_id or event_id in seen:
                    continue
                local_dt = event.get("EventDateTimeLocal")
                seen[event_id] = {
                    "event_id": event_id,
                    "title": event.get("EventTitle") or "",
                    "date": (local_dt or "")[:10] or None,
                    "event_datetime_local": local_dt,
                    "event_url": f"https://play.champds.com/{customer}/event/{event_id}",
                    "media_class_id": event.get("EventMediaClassID"),
                }
    items = sorted(
        seen.values(),
        key=lambda item: item["event_datetime_local"] or "",
        reverse=True,
    )
    return items[:limit]


class ChampDSAssetFinder(AssetFinder):
    """CHAMP/ChampDS (play.champds.com) -- a government meeting-video
    platform, confirmed live 2026-08-13. Doesn't need a headless browser;
    the real API (playapi.champds.com) is a plain, unauthenticated JSON
    GET.

    Two real, independently-confirmed video shapes exist, but only one
    is actually usable here today:
    - `MediaInfo.DownloadURL` (e.g. Atlanta, Auburn NY): a direct,
      unauthenticated MP4 download -- confirmed live with a plain `curl`,
      no special headers needed. Used when present.
    - `MediaInfo.VOD2` (e.g. Gillette WY, Marlborough MA, Saco ME,
      Worcester MA -- the *majority* of the 6 customers checked, not an
      edge case): a relative HLS path, combined with the
      ServiceTypeID-8 entry's `URLBase` (found consistently at
      `ServicesAndMachineInfo["8"]` on every customer checked, though
      matched here by field, not assumed to always sit at that key)
      reconstructs the exact URL the page's own player requests
      (confirmed via its console log: "USING VOD2! {clipURL:
      https://securestream10.champds.com/VOD/event/Atlan.../master.m3u8}").
      **Deliberately NOT used as `video_url` here** -- confirmed live
      that `securestream10.champds.com` enforces a strict
      `Referer: https://play.champds.com/` check on every request for
      this master playlist (a plain `curl` with no referer, or any
      referer other than champds.com's own -- including this site's real
      domain -- gets a 406). The master playlist's own sub-resources
      (`index-v1-a1.m3u8`, then real `.ts` segments) are relative URLs on
      the same host, so the same check would presumably block every one
      of them too -- confirmed the check isn't just on the master file.
      Embedding this URL directly in `<video>`/hls.js on this site would
      send *this site's* referer, not champds.com's, and 406 in the
      browser. Making this playable for real would need a genuine
      streaming reverse-proxy (fetch server-side with the right header,
      rewrite every segment URL inside the playlist to route back through
      our own proxy) -- real, scoped infrastructure work, not a quick
      fix, and not attempted in this pass. See BACKLOG.md.

      **WO-1045 (2026-09-24): VOD2 is returned as `server_media_url`
      instead** -- a URL for our own transcription paths, never the
      reader's player. Re-checked live on Cobb County GA event 155 and
      Gwinnett County GA event 356 (both VOD2-only, no `DownloadURL`):
      with `Referer: https://play.champds.com/` the master playlist
      answers 302 to a `/VOD/version/{token}/master.m3u8` URL, the
      variant playlist and a real `.ts` segment answer 200, and `ffprobe`
      with that header read Cobb's full 6,197-second duration. With no
      referer, or this site's referer, every one of those answers 406.
      `media_probe`/`queue_probe` already send `Referer: {source page
      origin}/`, and a ChampDS source page's origin is exactly
      `https://play.champds.com`, so no new header code was needed. The
      reader instead gets a warning saying the video exists but is
      stream-only, so "no video" and "video we can't play here" read
      differently.
    - `MediaInfo.MediaPath` (an `.mp4` path such as
      `/2026-09/0007a1ff....mp4`) is present on every customer checked,
      but no URL built from it was found to work (WO-1045, same two
      meetings): `securestream10.champds.com{MediaPath}` -- what
      `embed.js`'s non-VOD2 branch builds from ServiceTypeID 8 -- is a
      404 with or without the ChampDS referer, as are
      `play.champds.com{MediaPath}` and
      `play.champds.com/{customer}{MediaPath}`. `DOWNLOAD-MEDIA/...`
      is a 403 on both. So it is not used.

    Real agenda items exist in `Agenda.AgendaItems` (confirmed live,
    e.g. Gillette's "A. Call to Order") but carry no per-item time
    offset, only ordering -- same shape mismatch as Legistar's own
    "Meeting Items" table (see BACKLOG.md), so not forced into
    `agenda_items` (which needs real timestamps). `Agenda.Attachments`
    (e.g. Marlborough's real "Packet" PDF) is a much better fit for the
    single-link `agenda_link` field instead, and is exactly what this
    adapter uses.

    `MediaInfo.Captions` was empty on all 6 customers checked when this
    adapter was built, so it was not read until WO-1045 (2026-09-24).
    Two real populated examples now exist: El Paso County CO event 164
    and Atlanta GA event 1077, each `[{"LanguageName": "English",
    "LanguageID": "en", "MediaPath": "/2026-09/....vtt"}]`. The file is
    served at `https://play.champds.com/CAPTION/{customer}{MediaPath}` --
    the path in a commented-out block of ChampDS's own player script
    (`_COMMON/players/vjs2026/embed.js`, `localEmbed()`); fetched with
    plain `curl` and no referer, both returned a real WEBVTT file (El
    Paso's: 101 KB, a coherent Board of County Commissioners transcript).
    A bare `MediaPath` on `play.champds.com` is not tried -- only the
    `/CAPTION/` path was confirmed.

    **WO-1052 (2026-09-24): VOD2 is now returned as `server_media_url`
    even when a `DownloadURL` exists**, and the transcription paths
    prefer it. Reason: many DOWNLOAD-MEDIA MP4s keep their index (the
    `moov` atom) at the END of the file, and ChampDS's download server
    is slow to reach a late byte. Measured live: a ranged GET for the
    last 4 MB took 52 s to its first byte on a 263 MB file (Collegedale
    TN event 154) and 206 s on a 1 GB file (El Paso County CO event
    164); a repeat was no faster, and a read at byte 100M took 20 s. So
    time-to-first-byte grows with the offset, about 5 MB per second.
    ffprobe must read that index before it can report anything, so the
    shared 120 s timeout killed every large one ("reject-dead: ffprobe
    could not read a duration"). An MP4 with its index at the start
    (Augusta GA event 669) was never affected -- it is atom order, not
    size. The VOD2 stream has no such cost: ffprobe read Collegedale's
    duration off it in 1.7 s, exactly matching the MP4 (4432.133 s),
    and a 300 s audio chunk from 4,800 s into El Paso's meeting came
    back in 11 s. The reader's player still gets the MP4 (`video_url`);
    only our own server-side reads switch.
    """

    platform_name = "champds"

    def __init__(self):
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
            ),
        }

    @staticmethod
    async def _list_hub_meetings(
        customer: str, archive_id: int
    ) -> List[CalendarCandidate]:
        """Past events for the account (one request per term in
        `_HUB_SEARCH_TERMS`), recorded ones first, each group newest first,
        capped at `_HUB_LIST_LIMIT`. Any failure gives []."""
        try:
            events = await list_archive_events(
                customer,
                archive_id=archive_id,
                limit=500,
                search_terms=_HUB_SEARCH_TERMS,
            )
        except Exception:
            logger.warning("ChampDS hub listing failed for %s", customer, exc_info=True)
            return []
        today = _date.today().isoformat()
        recorded: List[CalendarCandidate] = []
        other: List[CalendarCandidate] = []
        for e in events:
            if not e.get("date") or e["date"] > today:
                continue
            row: CalendarCandidate = {
                "title": e.get("title") or "Meeting",
                "date": e["date"],
                "url": e["event_url"],
            }
            (
                recorded if e.get("media_class_id") == MEDIA_CLASS_RECORDED else other
            ).append(row)
        # list_archive_events returns newest first; keep that order per group.
        return (recorded + other)[:_HUB_LIST_LIMIT]

    @classmethod
    async def _raise_hub_pick_list(cls, customer: str, archive_id: int) -> None:
        """Raise `CalendarPageError` for an account page; return (so the old
        warning stands) when the listing is empty or fails."""
        key = f"{customer}/{archive_id}"
        cached = _hub_cache.get(key)
        if cached and time.monotonic() - cached[0] < _HUB_CACHE_TTL_SECONDS:
            candidates = cached[1]
        else:
            candidates = await cls._list_hub_meetings(customer, archive_id)
            if candidates:
                if len(_hub_cache) >= _HUB_CACHE_MAX:
                    _hub_cache.clear()
                _hub_cache[key] = (time.monotonic(), candidates)
        if candidates:
            raise CalendarPageError(
                message=(
                    "This is a ChampDS list of many meetings, not a link to "
                    "one specific meeting."
                ),
                candidates=[dict(c) for c in candidates],
            )

    async def resolve(self, url: str) -> ResolvedMeeting:
        match = _EVENT_PATH_RE.search(urlparse(url).path)
        if not match:
            account = parse_account_url(url)
            if account:
                await self._raise_hub_pick_list(*account)
            return ResolvedMeeting(
                platform=self.platform_name,
                source_url=url,
                video_warnings=[
                    "Could not find a customer/event id in this ChampDS URL."
                ],
            )
        customer, event_id = match.group(1), match.group(2)
        api_url = f"https://playapi.champds.com/{customer}/event/{event_id}"

        async with aiohttp.ClientSession(headers=self.headers) as session:
            data, failure_reason = await self._fetch_json(session, api_url)
            caption_url = self._caption_url(data or {}, customer)
            caption_bytes = (
                await self._fetch_bytes(session, caption_url) if caption_url else None
            )

        if not data:
            # The reader-facing sentence stays deliberately generic -- a
            # status code is not useful to someone looking for a meeting.
            # The log line is where the real cause goes, and it is the
            # thing that was missing entirely.
            logger.warning(
                "ChampDS API fetch failed for %s -- %s", api_url, failure_reason
            )
            return ResolvedMeeting(
                platform=self.platform_name,
                source_url=url,
                video_warnings=["Could not reach the ChampDS API for this meeting."],
            )

        event = data.get("Event") or {}
        title = event.get("EventTitle") or None
        date = self._extract_date(event.get("EventDateTimeCustomerLocal"))
        jurisdiction = self._extract_jurisdiction(
            (data.get("Customer") or {}).get("CustomerName"), url
        )
        # The event response names the board outright, apart from the title:
        # "BOCC Regular Meeting" has BoardName "Board of County
        # Commissioners" (WO-2069, six real tenants in tests/fixtures/champds).
        meeting_body = stated_body((data.get("Board") or {}).get("BoardName"), title)
        video_url, video_format = self._extract_video(data)
        # WO-1052: set even when a DownloadURL exists -- see the class
        # docstring's WO-1052 note (moov-at-end MP4s).
        server_media_url = self._extract_vod2_stream(data)
        agenda_link = self._extract_agenda_link(data.get("Agenda") or {}, customer)

        if video_url:
            video_warnings = []
        elif server_media_url:
            # A9 (2026-10-17, office-Mac test, reports/wo-a9_champds_embed.md):
            # the event page has no X-Frame-Options or CSP frame-ancestors,
            # plays VOD2 inside an iframe (its own requests carry the
            # ChampDS Referer the stream demands), and starts at a time given
            # as a path segment, `/event/{id}/s/{seconds}`. So the reader gets
            # ChampDS's own page as an iframe player (`video_format="champds"`,
            # an IFRAME_EMBED_VIDEO_FORMATS member, like Viebit). Our own
            # transcription still reads `server_media_url`.
            video_url = event_page_url(match.group(1), match.group(2))
            video_format = "champds"
            video_warnings = [_STREAM_ONLY_WARNING]
        else:
            video_warnings = ["No video found for this ChampDS meeting."]

        segments, language, transcript_warnings = self._parse_captions(
            caption_url, caption_bytes
        )

        return ResolvedMeeting(
            platform=self.platform_name,
            source_url=url,
            title=title,
            date=date,
            jurisdiction=jurisdiction,
            meeting_body=meeting_body,
            video_url=video_url,
            video_format=video_format,
            server_media_url=server_media_url,
            segments=segments,
            transcript_language=language,
            agenda_link=agenda_link,
            video_warnings=video_warnings,
            transcript_warnings=transcript_warnings,
        )

    @staticmethod
    def _caption_url(data: dict, customer: str) -> Optional[str]:
        """The `/CAPTION/` URL for this meeting's caption track (see the
        class docstring), preferring English when several are listed.
        None when `MediaInfo.Captions` is empty -- the usual case."""
        captions = [
            c
            for c in (data.get("MediaInfo") or {}).get("Captions") or []
            if isinstance(c, dict) and c.get("MediaPath")
        ]
        if not captions:
            return None
        chosen = next(
            (c for c in captions if (c.get("LanguageID") or "").lower() == "en"),
            captions[0],
        )
        path = chosen["MediaPath"]
        if not path.startswith("/"):
            path = "/" + path
        return f"https://play.champds.com/CAPTION/{customer}{path}"

    @staticmethod
    def _parse_captions(caption_url: Optional[str], raw: Optional[bytes]):
        """(segments, language, transcript_warnings) from a fetched caption
        file, through the same shared `vtt_parser` pipeline every other
        adapter uses (roll-up dedupe, language detection, garbled check)."""
        if not caption_url:
            return [], None, ["No captions found for this ChampDS meeting."]
        cues = []
        if raw:
            cues, _fallback_text = parse_captions_by_extension(
                caption_url, decode_vtt_bytes(raw)
            )
        if not cues:
            logger.warning("ChampDS caption file unreadable or empty: %s", caption_url)
            return (
                [],
                None,
                ["ChampDS lists captions for this meeting, but we couldn't read them."],
            )
        language = detect_language_from_texts(c.get("text") for c in cues)
        warnings = []
        if is_likely_garbled(cues, lang=language):
            warnings.append(
                "This transcript looks garbled at the source (not a parsing "
                "bug on our end) -- treat it as approximate."
            )
        return [TranscriptSegment(**cue) for cue in cues], language, warnings

    @staticmethod
    def _extract_date(customer_local: Optional[str]) -> Optional[str]:
        # "2025-02-11 18:30:00" -> "2025-02-11" -- already customer-
        # timezone-adjusted server-side, no conversion needed here.
        if not customer_local or len(customer_local) < 10:
            return None
        return customer_local[:10]

    @staticmethod
    def _extract_jurisdiction(customer_name: Optional[str], url: str) -> Optional[str]:
        if not customer_name:
            return None
        # Real shape confirmed live: "Atlanta GA"/"Worcester MA" -- a
        # space-separated city + state abbreviation, not a comma. No
        # "City of"/"County" framing to preserve here, unlike most other
        # adapters' free-text extraction.
        parts = customer_name.rsplit(" ", 1)
        if len(parts) == 2 and len(parts[1]) == 2 and parts[1].isalpha():
            return jurisdiction_enrich.enrich_jurisdiction_text(
                f"{parts[0]}, {parts[1].upper()}", netloc=urlparse(url).netloc
            )
        return customer_name

    @staticmethod
    def _extract_video(data: dict):
        # Only the direct MP4 download is used -- see the module
        # docstring for why MediaInfo.VOD2's HLS URL is deliberately not
        # returned here even when present (a confirmed-live referer
        # check on securestream10.champds.com would 406 in this site's
        # own browser context). It goes to `server_media_url` instead,
        # via _extract_vod2_stream() below (WO-1045).
        media_info = data.get("MediaInfo") or {}
        download_url = media_info.get("DownloadURL")
        if download_url:
            return f"https://play.champds.com{download_url}", "mp4"
        return None, None

    @staticmethod
    def _extract_vod2_stream(data: dict) -> Optional[str]:
        """The VOD2 HLS master URL, for `server_media_url` only (see the
        class docstring, WO-1045). Built the way ChampDS's own
        `embed.js` `loadPlayer()` builds it: the ServiceTypeID-2048 entry's
        `URLBase` when one exists, else ServiceTypeID 8's, plus `VOD2`.
        None when either piece is missing -- no host is guessed."""
        vod2 = (data.get("MediaInfo") or {}).get("VOD2")
        if not vod2:
            return None
        services = data.get("ServicesAndMachineInfo") or {}
        for key in ("2048", "8"):
            svc = services.get(key)
            if isinstance(svc, list):
                svc = svc[0] if svc else None
            base = (svc or {}).get("URLBase") if isinstance(svc, dict) else None
            if base and base.startswith("https://"):
                path = vod2 if vod2.startswith("/") else "/" + vod2
                return base.rstrip("/") + path
        return None

    @staticmethod
    def _extract_agenda_link(agenda: dict, customer: str) -> Optional[str]:
        attachments = agenda.get("Attachments") or []
        if not attachments:
            return None
        # Prefers a PDF-looking one, same convention as generic_fallback's
        # own agenda-link preference -- confirmed real shape so far
        # (Marlborough's single "Packet" attachment) only ever had one,
        # but a customer with several is plausible and unconfirmed.
        for att in attachments:
            name = att.get("MediaFileName") or ""
            if name.lower().endswith(".pdf"):
                return ChampDSAssetFinder._attachment_url(customer, att)
        first = attachments[0]
        return ChampDSAssetFinder._attachment_url(customer, first)

    @staticmethod
    def _attachment_url(customer: str, att: dict) -> Optional[str]:
        location, name = att.get("MediaFileLocation"), att.get("MediaFileName")
        if not location or not name:
            return None
        # Real path confirmed live via play.champds.com's own
        # cds.event.js (getAttachmentPath()) -- a commented-out older
        # `/ATT/{customer}/...` shape sits right next to it in the same
        # file, but this is the one still actually called.
        return f"https://play.champds.com/ATT/{customer}/{location}/{name}"

    @staticmethod
    async def _fetch_bytes(session: aiohttp.ClientSession, url: str) -> Optional[bytes]:
        """Raw body of a caption file, or None on any failure (logged).
        Never raises: a caption failure must not lose the video/agenda."""
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "ChampDS caption fetch got HTTP %s for %s", response.status, url
                    )
                    return None
                return await read_capped_bytes(response)
        except Exception as e:
            logger.warning(
                "ChampDS caption fetch failed for %s -- %s: %s",
                url,
                type(e).__name__,
                e,
            )
            return None

    @staticmethod
    async def _fetch_json(
        session: aiohttp.ClientSession, url: str
    ) -> tuple[Optional[dict], Optional[str]]:
        """Returns (data, reason). `reason` is None on success and a short,
        real diagnostic on every failure path.

        **Why this exists.** Every failure used to collapse into a bare
        `return None` with no logging at all, and the caller turned that
        into one fixed sentence ("Could not reach the ChampDS API for this
        meeting") regardless of cause. A 404 for a meeting that no longer
        exists, a 429 from a per-IP limit, a connection reset, and a
        malformed body were indistinguishable from outside the process --
        so ChampDS's "symptom B" (instant 0.2s failures) sat unexplained
        across two separate investigations because diagnosing it required
        re-curling the API by hand afterwards. The distinction is cheap to
        record and impossible to recover later.

        Status is called out specifically because it is the one that
        separates the interesting hypotheses: 4xx means the API answered
        and declined, 5xx means it broke, and a timeout or client error
        means we never got an answer at all. A rate limit looks like the
        first; a blocked IP usually looks like the third.
        """
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                if response.status != 200:
                    # A short body snippet, because these APIs routinely
                    # explain themselves in it and the status alone does
                    # not distinguish "no such meeting" from "slow down".
                    body = (await response.text())[:200].strip()
                    return None, (
                        f"HTTP {response.status}" + (f": {body}" if body else "")
                    )
                try:
                    return await response.json(content_type=None), None
                except Exception as e:
                    return None, f"HTTP 200 but the body was not JSON ({e})"
        except asyncio.TimeoutError:
            return None, "timed out after 20s"
        except aiohttp.ClientError as e:
            return None, f"{type(e).__name__}: {e}"
        except Exception as e:
            return None, f"unexpected {type(e).__name__}: {e}"


# WO-1052: `/DOWNLOAD-MEDIA/{customer}/eventmainmedia/{event_id}` -- the
# DownloadURL shape every ChampDS customer with downloads enabled uses.
_DOWNLOAD_MEDIA_PATH_RE = re.compile(
    r"^/DOWNLOAD-MEDIA/([^/]+)/eventmainmedia/(\d+)", re.IGNORECASE
)


async def vod2_stream_for_download_url(download_url: str) -> Optional[str]:
    """The VOD2 HLS stream for the same event as a ChampDS DOWNLOAD-MEDIA
    URL, or None (not that URL shape, API unreachable, no VOD2).

    For callers that hold only a stored `video_url` and never resolve --
    `scripts/bulk_ingest.py`'s WO-156 gate passes the payload's MP4
    straight to the queue probe. See ChampDSAssetFinder's WO-1052 note
    for why the stream, not the MP4, is what a server should read.
    Never raises."""
    parsed = urlparse(download_url)
    if parsed.netloc.lower() != "play.champds.com":
        return None
    match = _DOWNLOAD_MEDIA_PATH_RE.match(parsed.path)
    if not match:
        return None
    customer, event_id = match.group(1), match.group(2)
    api_url = f"https://playapi.champds.com/{customer}/event/{event_id}"
    try:
        async with aiohttp.ClientSession(
            headers=ChampDSAssetFinder().headers
        ) as session:
            data, failure_reason = await ChampDSAssetFinder._fetch_json(
                session, api_url
            )
    except Exception as e:
        logger.warning("ChampDS VOD2 lookup failed for %s -- %s", api_url, e)
        return None
    if not data:
        logger.warning(
            "ChampDS VOD2 lookup failed for %s -- %s", api_url, failure_reason
        )
        return None
    return ChampDSAssetFinder._extract_vod2_stream(data)

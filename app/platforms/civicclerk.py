import html
import logging
import re
from datetime import datetime
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup

from . import media_probe
from .base import (
    AssetFinder,
    CalendarCandidate,
    CalendarPageError,
    detect_platform,
    resolve_via_platform,
)
from .boxcast import BoxcastAssetFinder, parse_boxcast_id
from .models import AgendaItem, AlternateTranscript, ResolvedMeeting, TranscriptSegment
from .youtube import YouTubeAssetFinder
from ..utils import jurisdiction_enrich
from ..utils.vtt_parser import (
    STRUCTURED_CAPTION_PARSERS,
    decode_vtt_bytes,
    detect_language_from_texts,
    is_likely_garbled,
    parse_captions_by_extension,
)

logger = logging.getLogger("rtr_deeplink.civicclerk")

TARGET_LANGUAGE = "en"

# Bookmark times (WO-2056), see _bookmark_offsets(). The five real pages where
# the conversion was confirmed differ by 0 to 18 s; the nearest page where it
# can't be confirmed differs by 106 s.
_LIVE_WINDOW_TOLERANCE_SECONDS = 30
_TIME_OF_DAY_FLOOR_SECONDS = 6 * 3600

# Portal-root pick-list (a government page that iframes the bare portal,
# e.g. vallejo.gov -> vallejoca.portal.civicclerk.com/, 2026-10-05): how
# many of the newest past events to scan, and how many to offer.
_PORTAL_LISTING_SCAN = 100
_PORTAL_LISTING_MAX = 25
# Event fields that mean a recording exists. Same signals resolve() reads.
_EVENT_VIDEO_FIELDS = (
    "mediaSourcePath",
    "mediaStreamPath",
    "mediaSourcePathMp4",
    "externalMediaUrl",
    "youtubeVideoId",
    "mobileMediaSourcePath",
    "mobileMediaStreamPath",
)
# The API returns at most 15 events per page whatever $top says (measured live
# 2026-10-06) and gives `@odata.nextLink` for the next page. One request per
# page; 7 pages is about _PORTAL_LISTING_SCAN events.
_PORTAL_LISTING_MAX_PAGES = 7

# Events/{id}'s own categoryName is a real, independent grouping of the
# committee/body -- confirmed live across multiple customers (WO-904):
# South Fulton, GA has 5 events under one categoryName "City Council"
# with 3 different eventNames ("City Council Regular Meeting",
# "Alcohol License and Zoning Public Hearings", ...), and Edinburg, TX's
# "Planning and Zoning Commission Meeting" category covers two
# differently-worded eventNames for the same recurring body -- so this
# is not just a repeat of the meeting's own title. The one confirmed
# non-informative value is "General" (Ingleside, TX, event 597) --
# add to this set only from another real, confirmed example, not a guess.
_NON_INFORMATIVE_CATEGORY_NAMES = frozenset({"general"})

# A county tenant's subdomain, when it encodes one at all, reads
# "{countyname}(co|county){state-code}" -- all four real production
# instances confirmed live 2026-08-23: churchillconv (Churchill County,
# NV), lincolncoor (Lincoln County, OR), fultoncoin (Fulton County, IN),
# lancastercosc (Lancaster County, SC). Never trusted alone: the parse
# only wins when the meeting venue's own ZIP independently maps to the
# SAME county via the Census ZCTA crosswalk (see
# _county_tenant_jurisdiction()), which is what keeps a city subdomain
# that merely contains "co{state}" letters (chicoca -> "chi"+co+ca,
# sanfranciscoca -> "sanfrancis"+co+ca) from ever matching -- their ZIP
# counties don't agree with the accidental name fragment.
_COUNTY_SUBDOMAIN_RE = re.compile(
    r"^(?P<name>[a-z][a-z.\-]*?)(?:co|county)(?P<st>[a-z]{2})\d*$"
)

# County-body meeting names, anchored at the start so "Joint Meeting
# with County Board" (a city meeting that merely involves the county)
# can never match. Both real shapes confirmed live: "County Board of
# Supervisors" (sccwi -- St. Croix County, WI, whose subdomain encodes
# nothing parseable), "Board of County Commissioners - ..."
# (churchillconv).
# WO-1048 (2026-09-24): "Board of County Commission" (no "-ers") is the
# third real shape -- Clay County, MO's own categoryName on its
# `claycomo` tenant, confirmed live.
_COUNTY_BODY_EVENT_RE = re.compile(
    r"^\s*(?:county\s+(?:board|council|commission)\b"
    r"|board\s+of\s+county\s+commission(?:ers)?\b)",
    re.IGNORECASE,
)


# `mediaStreamPath`/`mediaSourcePathMp4` are a relative CDN path, not a
# URL -- confirmed live 2026-08-30/31 (WO-85/WO-88) on a real stuck page,
# kaysville-ut-2023-04-28-city-council-work-session (event 823):
# `media.videoUrl` was `""`, so the chain fell through to
# `event.mediaStreamPath = "stream/KAYSVILLEUT/87a33df6-4669-4c97-a6fe-
# 3e5c25fadd0f.mp3"` (no scheme, no host) and used it unmodified as
# `video_url` -- ffprobe/ffmpeg can never open that, which is why this
# page sat failing in `_in_auto_transcription_cooldown()` repeatedly.
# Reconstructing `https://cpmedia.azureedge.net/{tenant.lower()}/
# {filename}` (strip a leading "stream/", lowercase the tenant segment,
# keep the filename as-is) produces the exact same absolute URL shape
# two OTHER real events already return directly via `videoUrl` --
# wawona-ca-2023-08-11 and layton-ut-2025-02-20 (WO-85, see
# BACKLOG_DONE.md) both have a real, already-absolute
# `https://cpmedia.azureedge.net/{subdomain}/{guid}.{ext}` `videoUrl` on
# the same CDN host, confirming this naming convention is genuine and
# shared, not something invented for kaysville alone. `HEAD`-equivalent
# fetch on the reconstructed kaysville URL returns a real 200 (101999092
# bytes, application/octet-stream), confirmed live. A full sweep of
# every other already-archived CivicClerk page (all 407, 2026-08-31)
# found no second real event using this specific fallback field --
# kaysville is the only one -- so this is the one confirmed-real
# example the transform is built from; the CDN-naming-convention match
# above is what gives confidence it generalizes rather than a second
# mediaStreamPath sample.
def _reconstruct_cdn_stream_url(path: str) -> Optional[str]:
    if not path or "://" in path:
        # Already absolute (or empty) -- nothing to reconstruct.
        return path or None
    remainder = path[len("stream/") :] if path.startswith("stream/") else path
    if "/" not in remainder:
        # Not the "{tenant}/{filename}" shape this transform is built
        # for -- decline rather than guess at an unfamiliar layout.
        return None
    tenant, _, rest = remainder.partition("/")
    if not tenant or not rest:
        return None
    return f"https://cpmedia.azureedge.net/{tenant.lower()}/{rest}"


_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)


def _agenda_title(raw: Optional[str]) -> str:
    """Plain text of an agenda title. Many customers paste markup into them
    (`<span style=...>`, `<strong>`, `<br>`, links). Struck-out text is
    dropped, since it is what the clerk removed: "One Hundred <s>Eight</s>
    Twelve Thousand" (Los Altos Hills CA, event 4567)."""
    text = raw or ""
    if "<" in text or "&" in text:
        soup = BeautifulSoup(text, "html.parser")
        for struck in soup.find_all(["s", "strike", "del"]):
            struck.decompose()
        for br in soup.find_all("br"):
            br.replace_with(" ")
        text = soup.get_text()
    return " ".join(text.split())


def _outline_items(items: Optional[list]) -> List[AgendaItem]:
    """Flatten a `Meetings/{id}` item tree, parents before children, each
    with its own outline number ("1.", "A.", "a.") when it has one."""
    out: List[AgendaItem] = []
    for item in items or []:
        title = _agenda_title(item.get("agendaObjectItemName"))
        if title:
            number = (item.get("agendaObjectItemOutlineNumber") or "").strip()
            text = f"{number} {title}" if number else title
            out.append(AgendaItem(start=0, end=0, text=text, untimed=True))
        out.extend(_outline_items(item.get("childItems")))
    return out


def _seconds(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _bookmarks_need_video_length(bookmarks: list, event: dict) -> bool:
    """Whether the bookmarks' times can only be judged by measuring the
    video. `durationMin` holds the length in SECONDS despite its name (136
    of 140 real events matched ffprobe within 5 s, 2026-12-27) but is 0 on
    about a third of events. When it already covers the last mark there is
    nothing to check, so the common case costs no extra request."""
    latest = max((_seconds(b.get("markerTimeStart")) for b in bookmarks), default=0)
    return latest > _seconds(event.get("durationMin"))


def _live_window(event: dict) -> Optional[Tuple[float, float]]:
    """(local time of day the live stream started, seconds it ran), or None.
    The API labels these local times "Z"; an unset one is year 1900."""
    try:
        start, end = (
            datetime.fromisoformat((event.get(k) or "")[:19])
            for k in ("liveStartTime", "liveEndTime")
        )
    except ValueError:
        return None
    if start.year < 2000 or end <= start:
        return None
    midnight = start.replace(hour=0, minute=0, second=0)
    return (start - midnight).total_seconds(), (end - start).total_seconds()


def _bookmark_offsets(
    marks: List[float], event: dict, duration: Optional[float]
) -> List[Optional[float]]:
    """Each bookmark's place in the video in seconds, or None when its
    `markerTimeStart` can't be trusted (WO-2056).

    Usually the field is seconds into the video. Measured 2026-12-27 on the
    216 archived CivicClerk pages that have bookmarks, it is also:

    * all zero, never filled in (22 pages);
    * the time of day the clerk clicked, in seconds since midnight, in some
      cases plus whole extra days (Lawton OK 66152, Santa Rosa County FL
      463042, Herndon VA 673551);
    * past the end of the video for one or a few marks.

    A time of day is converted only when the recording is the whole live
    stream, i.e. the stream ran as long as the video lasts: then video time
    is `mark - stream start`. Checked by listening at several marks in Santa
    Rosa 1231/1247 and Herndon 2432, and against transcripts made from the
    audio for Lawton 23 and St. Joseph MO 1310. Without that length check it
    is wrong: Chickasha OK 1584 streamed 2,120 s but kept 1,956 s of video,
    and the rule is off by about two and a half minutes there.
    """
    timed = [m for m in marks if m > 0]
    if not timed:
        # One mark at 0:00 is an ordinary first chapter; several are unset.
        return [None] * len(marks) if len(marks) > 1 else list(marks)

    if duration is None:
        # Nothing to check against. A first item six hours in is a time of day.
        if min(timed) >= _TIME_OF_DAY_FLOOR_SECONDS:
            return [None] * len(marks)
        return list(marks)

    if min(timed) <= duration:
        return [m if m <= duration else None for m in marks]

    window = _live_window(event)
    if (
        window
        and len(timed) > 1
        and abs(window[1] - duration) <= _LIVE_WINDOW_TOLERANCE_SECONDS
    ):
        converted = [(m - window[0]) % 86400 if m > 0 else None for m in marks]
        if all(c is None or c <= duration for c in converted):
            return converted
    return [None] * len(marks)


def _agenda_items_from_bookmarks(
    bookmarks: list, event: dict, duration: Optional[float]
) -> List[TranscriptSegment]:
    """`eventBookmarks` as agenda items, timed only where the time is real.

    Fully timed lists are in time order, as before. Once any item has no
    time, the list is in the agenda's own order (`sortorder`), so an untimed
    heading stays above the items under it."""
    marks = [
        (_seconds(b.get("markerTimeStart")), b)
        for b in bookmarks
        if _agenda_title(b.get("markerTitle") or b.get("markerText"))
    ]
    offsets = _bookmark_offsets([m for m, _ in marks], event, duration)
    entries = [
        (
            offset,
            b.get("sortorder") or 0,
            _agenda_title(b.get("markerTitle") or b.get("markerText")),
        )
        for offset, (_, b) in zip(offsets, marks)
    ]
    starts = sorted(o for o, _, _ in entries if o is not None)
    any_untimed = len(starts) < len(entries)
    entries.sort(key=lambda e: e[1] if any_untimed else e[0])

    items: List[TranscriptSegment] = []
    for i, (offset, _, text) in enumerate(entries):
        if offset is None:
            items.append(AgendaItem(start=0, end=0, text=text, untimed=True))
            continue
        if any_untimed:
            end = next((s for s in starts if s > offset), offset)
        else:
            end = entries[i + 1][0] if i + 1 < len(entries) else offset
        items.append(TranscriptSegment(start=offset, end=end, text=text))
    return items


def _is_youtube_host(url: str) -> bool:
    return (urlparse(url).hostname or "").lower() in _YOUTUBE_HOSTS


def _is_live_meeting_join_link(url: str) -> bool:
    """A Zoom/Zoom Gov, WebEx, Teams or Google Meet join link -- matched by
    host plus each vendor's join path, so a Zoom `rec/share` recording
    is not caught here."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()

    def on(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)

    if on("zoom.us") or on("zoomgov.com"):
        return path.startswith(("/j/", "/w/", "/wc/join/"))
    if on("webex.com"):
        return path.endswith("/j.php") or path.startswith(("/meet/", "/join/"))
    if host in ("teams.microsoft.com", "teams.live.com"):
        return "meetup-join" in path or path.startswith("/meet/")
    return host == "meet.google.com"


class CivicClerkAssetFinder(AssetFinder):
    """Resolves video + transcript/chapters for a CivicClerk meeting page.

    CivicClerk portal pages (`<subdomain>.portal.civicclerk.com/event/<id>/media`)
    are a client-rendered SPA with no server HTML to scrape — unlike Granicus,
    there's nothing to BeautifulSoup. Instead it's backed by a clean public REST
    API at `<subdomain>.api.civicclerk.com/v1/...` (found by watching network
    requests in a real browser against clovisca.portal.civicclerk.com), so this
    adapter calls that API directly rather than rendering the page.

    Real API responses observed (2026-08-06) across 3 sample cities:
      - `Events/{id}`: title (eventName), date (eventDate), jurisdiction
        (eventLocation.city/state) — far more reliable than Granicus's
        subdomain-guessing.
      - `EventsMedia/{id}`: `videoUrl` (direct mp4, no HLS involved) or, when
        empty, `externalVideoUrl` pointing to a file hosted on the city's own
        site (seen for Highland, CA — an MP3 audio recording, not video).
      - `EventsMedia.eventBookmarks`: agenda-item markers with `markerTitle`
        and `markerTimeStart` (usually seconds; see _bookmark_offsets()). Used here as a deep-link fallback
        when there's no real transcript — deep-linking to a moment is this
        app's primary goal, so "no captions" shouldn't mean "no deep links."
      - `EventsMedia.closedCaptionUrl` / `.closedCaptionTracks`: real,
        populated caption data — confirmed 2026-08-08 via a real Emporia, KS
        event (id 585, user-supplied example) after three earlier sample
        cities all had these null/empty. The file is **SRT, not VTT**
        (`.closedCaptionTracks[].file` ends in `.srt`) — the first real
        CivicClerk sample with populated captions.
      - `EventsMedia.transcriptionUrl` (the fallback below, when
        `closedCaptionTracks` is empty): confirmed live 2026-08-30 via a
        second real customer, Los Altos Hills, CA (`losaltoshillsca.
        portal.civicclerk.com`, event 4581) — a real, coherent VTT
        transcript, previously only assumed possible from the schema.
        CLAUDE.md used to describe CivicClerk's populated-captions gap as
        "still real and unconfirmed either way"; that was stale as of this
        confirmation (corrected the same day) — two independent real
        customers now confirm two different real fields on this API, both
        already handled by the fallback chain below with no code change
        needed.
      - `externalVideoUrl`/`externalMediaUrl` can also point at a Cablecast
        show page rather than a direct file or YouTube/BoxCast link (WO-291,
        2026-09-17) — confirmed real and previously unqueued on Belle Meade
        city TN, Oak Hill city TN, and West Lake Hills city TX (WO-290, see
        BACKLOG.md). Delegates to CablecastAssetFinder via
        `resolve_via_platform()` (`base.py`'s own `detect_platform()`+
        `get_finder()` wrapper) rather than a new URL check -- the same
        lookup PrimeGov's own Swagit/Granicus delegation uses.
    """

    platform_name = "civicclerk"

    async def resolve(self, url: str) -> ResolvedMeeting:
        video_warnings: List[str] = []
        transcript_warnings: List[str] = []

        parsed = urlparse(url)
        subdomain = parsed.netloc.split(".")[0]
        api_base = f"https://{subdomain}.api.civicclerk.com/v1"

        match = re.search(r"/event/(\d+)", parsed.path)
        if not match:
            # A portal root (or any non-event page) is a listing, not one
            # meeting -- offer the recent meetings as a pick-list.
            await self._raise_portal_listing(url, subdomain, api_base)
        event_id = match.group(1)

        segments: List[TranscriptSegment] = []
        transcript_language: Optional[str] = None
        alternate_transcripts: List[AlternateTranscript] = []

        async with aiohttp.ClientSession() as session:
            event, media = await self._fetch_json_pair(
                session,
                f"{api_base}/Events/{event_id}",
                f"{api_base}/EventsMedia/{event_id}",
            )

            title = event.get("eventName") or None
            # Some tenants send it HTML-escaped ("Planning &amp; Zoning
            # Commission"); the page template escapes it again.
            category_name = html.unescape(event.get("categoryName") or "").strip()
            meeting_body = (
                category_name
                if category_name
                and category_name.lower() not in _NON_INFORMATIVE_CATEGORY_NAMES
                else None
            )
            date = (event.get("eventDate") or "")[:10] or None
            location = event.get("eventLocation") or {}
            city = location.get("city")
            state = location.get("state")
            if city and not state:
                # The API's own location.state is empty for some customers
                # (unconfirmed how common -- no real example seen yet, see
                # BACKLOG.md's "no-state jurisdiction audit") -- falls back
                # to the same shared lookup every free-text adapter uses.
                state = jurisdiction_enrich.lookup_city_state(city)
            jurisdiction = ", ".join(p for p in (city, state) if p) or None
            # eventLocation is the meeting VENUE's address, not the
            # government's name -- for a county tenant the venue city is
            # the county seat, so the plain join above files a county
            # government under an unrelated city. See
            # _county_tenant_jurisdiction() for the four real production
            # rows this produced and the two signals that correct it.
            county_jurisdiction = self._county_tenant_jurisdiction(
                subdomain, event, location
            )
            if county_jurisdiction:
                jurisdiction = county_jurisdiction
            # WO-1048: with no venue at all, the chain below reads the
            # subdomain as a place name -- and a county-shaped slug can
            # also spell a real city ("claycomo" is both Clay County, MO
            # and the village of Claycomo, MO). Settle that from the
            # tenant's own meeting bodies first; if they don't settle it,
            # don't let the slug name a place at all.
            slug_url = url
            if not jurisdiction:
                slug_county, slug_is_ambiguous = await self._slug_county(
                    session, api_base, subdomain, event
                )
                if slug_county:
                    jurisdiction = slug_county
                elif slug_is_ambiguous:
                    slug_url = ""
            if not jurisdiction:
                # eventLocation is sometimes entirely empty (city AND
                # state both null, not just a missing state) -- confirmed
                # live on Los Altos Hills, CA (event 4567), where the
                # chain's validated-subdomain tier alone resolves this
                # correctly with zero extra network calls, no page_text/
                # html needed.
                jurisdiction = jurisdiction_enrich.extract_jurisdiction_chain(
                    page_text="", html="", url=slug_url
                )
            if not jurisdiction:
                # Richer, costlier fallback: CivicClerk's own agenda file
                # is fetchable as plain text (confirmed live on Los Altos
                # Hills' real "Town of Los Altos Hills / City Council..."
                # agenda) and is a stronger signal than the subdomain
                # alone -- it doesn't depend on wordninja splitting a
                # customer's subdomain cleanly. Only tried once the free
                # subdomain-only tier above has already failed, since it
                # costs two extra requests (the GetMeetingFile lookup,
                # then the SAS-signed blob itself).
                agenda_text = await self._fetch_agenda_text(session, event)
                if agenda_text:
                    jurisdiction = jurisdiction_enrich.extract_jurisdiction_chain(
                        page_text=agenda_text, html="", url=slug_url
                    )

            video_url = media.get("videoUrl") or _reconstruct_cdn_stream_url(
                event.get("mediaStreamPath") or event.get("mediaSourcePathMp4") or ""
            )
            if not video_url:
                video_url = media.get("externalVideoUrl") or event.get(
                    "externalMediaUrl"
                )
            video_format = None
            if video_url:
                ext = video_url.rsplit(".", 1)[-1].split("?")[0].lower()
                video_format = ext if ext in ("mp4", "mp3", "m3u8", "wav") else None
            if not video_url:
                video_warnings.append("No playable video found for this event.")

            # Real gap found + fixed 2026-08-16: some customers set
            # externalVideoUrl/externalMediaUrl to a plain YouTube link,
            # but the extension-based video_format check above always
            # left format=None for one (no file extension in a youtube.com
            # URL) -- the frontend needs video_format="youtube" specifically
            # for the iframe+Player-API playback path, so this wasn't just
            # a missing-captions gap, the video may not have played at all.
            # Confirmed live on a real customer (ashlandcowi, event 362):
            # externalVideoUrl was a bare youtube.com/watch?v= link,
            # video_format came back None, segments=0. Delegates to
            # YouTubeAssetFinder for real captions the same way escribe.py/
            # primegov.py/civicweb.py/clerkbase.py already do -- CivicClerk's
            # own captions (fetched below) are still preferred when present,
            # since those are usually curated per-meeting rather than
            # auto-generated.
            # WO-227b (2026-09-11): some customers' externalVideoUrl/
            # externalMediaUrl is a BoxCast view/channel link rather than
            # YouTube -- confirmed live on Ingleside, TX (event 597,
            # `https://boxcast.tv/view/city-of-ingleside-regular-council-
            # meeting-okftysv6biolmfmu9du3`), which without this the
            # extension-based video_format check above always left
            # format=None for (no file extension in a boxcast.tv URL,
            # same shape of gap the YouTube case above was fixed for
            # 2026-08-16) and never resolved the real signed .m3u8 at
            # all. Same source_url-preserving delegation pattern as the
            # YouTube case (and PrimeGov's own Swagit/Granicus
            # delegation, primegov.py) -- keeps the CivicClerk event URL
            # as source_url/external_id, since agenda items and the
            # meeting date already come from CivicClerk's own Events API,
            # a better source than a BoxCast broadcast's own name/date
            # for this purpose. CivicClerk's own caption fields (fetched
            # below) are still preferred when present, the same fallback
            # order as the YouTube case.
            # WO-291 (2026-09-17): some customers' externalVideoUrl/
            # externalMediaUrl points at a Cablecast show page (e.g.
            # `reflect-*.cablecast.tv/CablecastPublicSite/show/{id}`)
            # instead of a direct file or YouTube/BoxCast link -- the
            # exact same shape of gap PR #206 already fixed for
            # primegov.py's own Swagit/Granicus delegation. Confirmed real
            # and currently unqueued on three CivicClerk customers (Belle
            # Meade city TN, Oak Hill city TN, West Lake Hills city TX --
            # see BACKLOG.md's WO-290 entry) and worked around by hand once
            # already (Excelsior city MN, WO-363b, queuing the direct
            # Cablecast URL instead of the CivicClerk wrapper page).
            # `detect_platform()` already recognizes every real Cablecast
            # URL shape (bare `reflect-*.cablecast.tv`, the
            # `/CablecastPublicSite/show/` template, and non-cablecast.tv-
            # domain tenants via `/cablecastapi/v1/shows/`), so this reuses
            # that rather than writing a new URL check. Same
            # source_url-preserving pattern as the YouTube/BoxCast branches
            # above: the CivicClerk event page stays `source_url`, since
            # its own Events API is a better source for title/date/
            # jurisdiction than a bare Cablecast show page.
            youtube_delegated = None
            boxcast_delegated = None
            cablecast_delegated = None
            if video_url:
                yt_video_id = YouTubeAssetFinder.extract_video_id(video_url)
                if yt_video_id:
                    youtube_delegated = await YouTubeAssetFinder.resolve_video_id(
                        yt_video_id, source_url=url
                    )
                    video_url = youtube_delegated.video_url
                    video_format = youtube_delegated.video_format
                    # Real bug found 2026-08-29 (same as hyland.py): a
                    # YouTube anti-bot block on the delegated video still
                    # returns a playable ResolvedMeeting with a real
                    # video_warnings message -- without copying it through,
                    # a bot-blocked page looked identical to a fully
                    # successful delegation.
                    video_warnings.extend(youtube_delegated.video_warnings)
                elif parse_boxcast_id(video_url):
                    boxcast_delegated = await BoxcastAssetFinder().resolve(video_url)
                    video_url = boxcast_delegated.video_url
                    video_format = boxcast_delegated.video_format
                    video_warnings.extend(boxcast_delegated.video_warnings)
                elif detect_platform(video_url) == "cablecast":
                    cablecast_delegated = await resolve_via_platform(video_url)
                    cablecast_delegated.source_url = url
                    video_url = cablecast_delegated.video_url
                    video_format = cablecast_delegated.video_format
                    video_warnings.extend(cablecast_delegated.video_warnings)
                elif _is_youtube_host(video_url):
                    # WO-350 (South Kingstown RI, event 2286): the field was
                    # a bare youtube.com/channel/... link -- a YouTube host
                    # with no video id. That's a lead, not this meeting's
                    # video, so it never goes out as video_url.
                    video_warnings.append(
                        "This event links a YouTube channel or page, not one "
                        f"meeting video: {video_url}"
                    )
                    video_url = None
                    video_format = None
                elif _is_live_meeting_join_link(video_url):
                    # WO-325/338/342 (Jo Daviess County IL, Bemidji MN): a
                    # Zoom/WebEx join link is a live meeting, not a
                    # recording -- never a playable video_url.
                    video_warnings.append(
                        "This event links a live-meeting join page, not a "
                        f"recording: {video_url}"
                    )
                    video_url = None
                    video_format = None

            # Real order confirmed live (Emporia, KS, event 585):
            # closedCaptionUrl and closedCaptionTracks[0].file point at the
            # same file, so a bare closedCaptionUrl alone is enough when
            # there's no tracks array -- but closedCaptionTracks is the
            # richer source when there's more than one language, so it's
            # preferred when present.
            caption_urls = [
                t["file"]
                for t in (media.get("closedCaptionTracks") or [])
                if t.get("file")
            ]
            if not caption_urls:
                fallback = media.get("closedCaptionUrl") or media.get(
                    "transcriptionUrl"
                )
                if fallback:
                    caption_urls = [fallback]

            if caption_urls:
                candidates = []  # (url, cues, detected_language) -- structured formats only
                text_fallback_candidates = []  # (url, text) -- no real timing available
                unreadable_urls = []
                for caption_url in caption_urls:
                    cues, fallback_text = await self._fetch_captions(
                        session, caption_url
                    )
                    if cues:
                        candidates.append(
                            (
                                caption_url,
                                cues,
                                detect_language_from_texts(c.get("text") for c in cues),
                            )
                        )
                    elif fallback_text:
                        text_fallback_candidates.append((caption_url, fallback_text))
                    elif (
                        caption_url.lower().split("?")[0].rsplit(".", 1)[-1]
                        not in STRUCTURED_CAPTION_PARSERS
                    ):
                        unreadable_urls.append(caption_url)

                target_match = next(
                    (c for c in candidates if c[2] == TARGET_LANGUAGE), None
                )
                chosen = target_match or (candidates[0] if candidates else None)

                if chosen:
                    _url, cues, lang = chosen
                    segments = [TranscriptSegment(**cue) for cue in cues]
                    transcript_language = lang
                    if lang and lang != TARGET_LANGUAGE:
                        transcript_warnings.append(
                            f"These captions appear to be in '{lang}', not '{TARGET_LANGUAGE}' — "
                            "no matching-language track was found for this meeting."
                        )
                    if is_likely_garbled(cues, lang=lang):
                        transcript_warnings.append(
                            "This transcript looks garbled at the source (not a parsing "
                            "bug on our end) — treat it as approximate. You can request "
                            "a transcript from the audio instead."
                        )
                    alternate_transcripts = [
                        AlternateTranscript(
                            language=lang,
                            segments=[
                                TranscriptSegment(**cue) for cue in candidate_cues
                            ],
                        )
                        for candidate_url, candidate_cues, lang in candidates
                        if candidate_url != _url
                    ]
                elif text_fallback_candidates:
                    # No structured (timed) transcript available, but real
                    # caption text exists in a format with no parser here
                    # -- see Granicus's resolve() for the same reasoning.
                    # Never verified against a real CivicClerk sample in
                    # this format (only .srt has been observed live); see
                    # BACKLOG.md.
                    _url, fallback_text = text_fallback_candidates[0]
                    segments = [
                        TranscriptSegment(start=0.0, end=0.0, text=line)
                        for line in fallback_text.split("\n")
                        if line.strip()
                    ]
                    transcript_warnings.append(
                        "This meeting has captions, but in a format we can only show "
                        "as plain text, not a clickable per-line transcript."
                    )
                elif unreadable_urls:
                    transcript_warnings.append(
                        "This meeting has a caption file, but in a format we can't "
                        f"read at all yet — you can view it directly: {unreadable_urls[0]}"
                    )
                else:
                    transcript_warnings.append(
                        "A caption file is referenced for this event but couldn't be fetched or parsed."
                    )
            else:
                transcript_warnings.append(
                    "No caption or transcript data found for this event."
                )

            if not segments and youtube_delegated and youtube_delegated.segments:
                segments = youtube_delegated.segments
                transcript_language = youtube_delegated.transcript_language
                transcript_warnings = list(youtube_delegated.transcript_warnings)
            elif not segments and boxcast_delegated and boxcast_delegated.segments:
                segments = boxcast_delegated.segments
                transcript_language = boxcast_delegated.transcript_language
                transcript_warnings = list(boxcast_delegated.transcript_warnings)
            elif not segments and cablecast_delegated and cablecast_delegated.segments:
                segments = cablecast_delegated.segments
                transcript_language = cablecast_delegated.transcript_language
                transcript_warnings = list(cablecast_delegated.transcript_warnings)

        # Real gap found 2026-08-31: this adapter already fetches `event`
        # (which carries publishedFiles) but never set agenda_link at
        # all -- readers got no agenda document link whatsoever, despite
        # the data sitting right here. Direct publishedFiles URLs, not
        # the plaintext-conversion path _fetch_agenda_text() uses (that
        # one exists purely to mine text for jurisdiction guessing).
        agenda_link = self._published_file_url(event, "Agenda")
        packet_link = self._published_file_url(event, "Agenda Packet")

        # Agenda is fetched independently of whether a real transcript was
        # found -- useful navigation context either way, not just a
        # fallback. Kept in its own field, never folded into `segments`.
        video_duration_seconds = (
            youtube_delegated.video_duration_seconds if youtube_delegated else None
        )
        bookmarks = media.get("eventBookmarks") or []
        if (
            video_duration_seconds is None
            and video_url
            and video_format in ("mp4", "m3u8")
            and _bookmarks_need_video_length(bookmarks, event)
        ):
            video_duration_seconds = await media_probe.probe_duration(
                video_url, source_page_url=url
            )
        agenda_items = _agenda_items_from_bookmarks(
            bookmarks, event, video_duration_seconds
        )
        if not agenda_items:
            agenda_items = await self._fetch_agenda_outline(api_base, event)

        return ResolvedMeeting(
            platform=self.platform_name,
            source_url=url,
            # Namespaced by host, not just the bare event ID -- CivicClerk
            # is multi-tenant and every customer numbers events from near 1
            # independently, so two different cities routinely share the
            # same event_id. Real bug, confirmed live 2026-08-18: unnamespaced
            # external_id let _find_existing_page() (archive/db/crud.py)
            # match "civicclerk:395" across 3 unrelated cities (Montrose CO /
            # Ashland WI / Liberty MO) and silently overwrite each other's
            # title/date/jurisdiction on one shared row. See BACKLOG.md.
            external_id=f"civicclerk:{parsed.netloc}:{event_id}",
            title=title,
            meeting_body=meeting_body,
            date=date,
            jurisdiction=jurisdiction,
            video_url=video_url,
            video_format=video_format,
            segments=segments,
            agenda_items=agenda_items,
            agenda_link=agenda_link,
            packet_link=packet_link,
            transcript_language=transcript_language,
            alternate_transcripts=alternate_transcripts,
            video_warnings=video_warnings,
            transcript_warnings=transcript_warnings,
            # The partial-transcript check (WO-923) needs the video's
            # length; set when the YouTube delegate carries one or when
            # the bookmark check above had to measure it.
            video_duration_seconds=video_duration_seconds,
        )

    @staticmethod
    def _county_tenant_jurisdiction(
        subdomain: str, event: dict, location: dict
    ) -> Optional[str]:
        """The county government's own "{Name} County, {ST}" when this
        tenant is demonstrably a county, else None.

        eventLocation is a street address for the meeting VENUE. For a
        county government the venue sits in the county seat, so using
        `location.city` as the jurisdiction files the county's meetings
        under an unrelated city government -- four real production rows
        confirmed live 2026-08-23: St. Croix County WI stored as
        "Hudson, WI", Churchill County NV as "Fallon, NV", Lincoln
        County OR as "Newport, OR", Fulton County IN as "Rochester, IN"
        (each city is exactly that county's seat).

        The county identity is recovered from the venue ZIP via the
        Census ZCTA-county crosswalk, but only when a second,
        independent signal says "this tenant is a county" at all:
        either the subdomain encodes the same county
        (`_COUNTY_SUBDOMAIN_RE` -- the ZIP county and the subdomain
        name must AGREE, see that regex's comment for why neither
        signal is trusted alone), or the meeting's own name is
        anchored county-body phrasing (`_COUNTY_BODY_EVENT_RE`). A
        plain city meeting matches neither and keeps today's behavior
        untouched.
        """
        zip_code = (location.get("zipCode") or "").strip()[:5]
        if not zip_code:
            return None
        zip_county = jurisdiction_enrich.lookup_county_by_zip(zip_code)
        if not zip_county:
            return None
        county_name, county_state = zip_county
        result = f"{county_name}, {county_state}"

        m = _COUNTY_SUBDOMAIN_RE.match(subdomain)
        if m and m.group("st").upper() == county_state:
            county_key = re.sub(
                r"[^a-z]", "", re.sub(r"(?i)\s+county$", "", county_name).lower()
            )
            subdomain_key = re.sub(r"[^a-z]", "", m.group("name"))
            if county_key and county_key == subdomain_key:
                return result

        for field in ("eventName", "categoryName", "agendaName"):
            if _COUNTY_BODY_EVENT_RE.match(event.get(field) or ""):
                return result
        return None

    @staticmethod
    async def _slug_county(
        session: aiohttp.ClientSession, api_base: str, subdomain: str, event: dict
    ) -> Tuple[Optional[str], bool]:
        """`(county, ambiguous)` for a tenant with no venue address.

        Real case (WO-1048, 2026-09-24): `claycomo.portal.civicclerk.com`
        is Clay County, MO -- its only meeting category is "Board of
        County Commission" on every county body -- but the event carries
        no venue, no organization name (`organizationId` is null), and a
        blank portal name, so the subdomain chain read "claycomo" as the
        village of Claycomo, MO, a separate real government inside the
        county.

        The slug is read with `_COUNTY_SUBDOMAIN_RE` ("clay"+"co"+"mo")
        and must name a real county in the slug's own state. That alone
        is not enough -- it is the same letters as a city name -- so a
        second, independent signal must say "county government": the
        event's own county-body name, or else any of the tenant's own
        `EventCategories` (one extra request, made only for a
        county-shaped slug). Returns `(None, True)` when the slug names a
        real county but nothing confirms it: the caller then stops the
        slug from naming any place, rather than pick one of the two."""
        m = _COUNTY_SUBDOMAIN_RE.match(subdomain)
        if not m:
            return None, False
        state = m.group("st").upper()
        county = jurisdiction_enrich.county_display_in_state(m.group("name"), state)
        if not county:
            return None, False
        result = f"{county}, {state}"
        for field in ("eventName", "categoryName", "agendaName"):
            if _COUNTY_BODY_EVENT_RE.match(event.get(field) or ""):
                return result, False
        try:
            async with session.get(
                f"{api_base}/EventCategories",
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                categories = (
                    (await response.json(content_type=None)).get("value") or []
                    if response.status == 200
                    else []
                )
        except (aiohttp.ClientError, TimeoutError, ValueError):
            categories = []
        for category in categories:
            if _COUNTY_BODY_EVENT_RE.match(category.get("categoryDesc") or ""):
                return result, False
        return None, True

    @staticmethod
    async def _fetch_captions(session: aiohttp.ClientSession, caption_url: str):
        """Returns (cues, fallback_text) via parse_captions_by_extension.
        Real confirmed format so far is .srt (Emporia, KS); .vtt is in the
        schema's shape but has never actually been observed either."""
        try:
            async with session.get(
                caption_url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "CivicClerk caption fetch got HTTP %s for %s",
                        response.status,
                        caption_url,
                    )
                    return None, None
                raw = await response.read()
        except Exception:
            logger.warning(
                "CivicClerk caption fetch failed for %s", caption_url, exc_info=True
            )
            return None, None
        content = decode_vtt_bytes(raw)
        return parse_captions_by_extension(caption_url, content)

    @staticmethod
    def _published_file_url(
        event: dict, file_type: str, *, legacy_only: bool = False
    ) -> Optional[str]:
        """The direct, vendor-typed file URL for a `publishedFiles` entry
        of the given `type` ("Agenda", "Agenda Packet", "Minutes", ...),
        or None when no such entry exists. Vendor-typed, so it needs no
        content-sniffing or viewer-page disambiguation to trust -- this
        is the field CivicClerk's own frontend uses to label a document,
        confirmed the reliable one live 2026-08-26: the event's own
        `agendaId`/`GetMeetingFile(fileId=agendaId,...)` path streams 0
        bytes, a stale document, or another event's paperwork in real
        confirmed cases; `publishedFiles` never has that problem, since
        it's a direct file reference, not a derived id.

        By 2026-10-16 CivicClerk's API sets `url` to null on every entry
        and fills only `streamUrl` (`GetMeetingFileStream(...)`); the old
        `GetMeetingFile(...)` address now answers 404 (checked on 5 tenants,
        including Kaysville 823, whose 2026-08 fixture still has `url`; see
        `kaysvilleut_event823_2026-10-17.json`). So `url` is used when
        present and `streamUrl` otherwise. `legacy_only` returns only a
        `url`, for the plain-text lookup that works on nothing else.
        """
        for f in event.get("publishedFiles") or []:
            if f.get("type") != file_type:
                continue
            if f.get("url"):
                return f["url"]
            if not legacy_only and f.get("streamUrl"):
                return f["streamUrl"]
        return None

    @classmethod
    async def _fetch_agenda_text(
        cls, session: aiohttp.ClientSession, event: dict
    ) -> Optional[str]:
        """Best-effort plaintext of this event's real agenda file, when one
        exists -- never raises, returns None on any failure. `publishedFiles`
        entries carry a `GetMeetingFile(fileId=...,plainText=false)` URL by
        default; swapping in `plainText=true` returns a small JSON
        `{"blobUri": ...}` pointing to a SAS-signed Azure blob `.txt`
        (confirmed live on Los Altos Hills, CA, event 4567, fileId 8983) --
        fetched here as a second request, since the blob itself isn't JSON.
        Only a legacy `url` has a plain-text form; a `streamUrl`-only entry
        (every one since 2026-10) makes no request here.
        """
        agenda_url = cls._published_file_url(event, "Agenda", legacy_only=True)
        if not agenda_url:
            return None
        plaintext_url = agenda_url.replace("plainText=false", "plainText=true")
        try:
            async with session.get(
                plaintext_url, timeout=aiohttp.ClientTimeout(total=20)
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "CivicClerk agenda-text fetch got HTTP %s for %s",
                        resp.status,
                        plaintext_url,
                    )
                    return None
                blob_info = await resp.json()
            blob_uri = blob_info.get("blobUri")
            if not blob_uri:
                logger.warning(
                    "CivicClerk agenda-text response had no blobUri for %s",
                    plaintext_url,
                )
                return None
            async with session.get(
                blob_uri, timeout=aiohttp.ClientTimeout(total=20)
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "CivicClerk agenda-text blob fetch got HTTP %s for %s",
                        resp.status,
                        blob_uri,
                    )
                    return None
                return await resp.text()
        except Exception:
            logger.warning(
                "CivicClerk agenda-text fetch failed for %s",
                plaintext_url,
                exc_info=True,
            )
            return None

    @staticmethod
    async def _fetch_agenda_outline(api_base: str, event: dict) -> List[AgendaItem]:
        """The event's published agenda items as a plain, untimed list, from
        `Meetings/{agendaId}`. Never raises; [] on any failure.

        Used only when the event has no usable bookmarks. The item tree does
        belong to the event: on 60 customers whose events also have
        bookmarks, every bookmark's `agendaObjectItemId` was in the tree
        (two events missed one each, measured 2026-12-27). That is not true
        of the old `GetMeetingFile(fileId=agendaId)` file lookup, see
        _published_file_url(). An agenda the vendor marks unpublished is
        left out.
        """
        agenda_id = event.get("agendaId")
        if not isinstance(agenda_id, int) or agenda_id <= 0:
            return []
        meeting_url = f"{api_base}/Meetings/{agenda_id}"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    meeting_url, timeout=aiohttp.ClientTimeout(total=20)
                ) as resp:
                    if resp.status != 200:
                        logger.warning(
                            "CivicClerk agenda items got HTTP %s for %s",
                            resp.status,
                            meeting_url,
                        )
                        return []
                    meeting = await resp.json()
            if not meeting.get("agendaIsPublish"):
                return []
            return _outline_items(meeting.get("items"))
        except Exception:
            logger.warning(
                "CivicClerk agenda items fetch failed for %s",
                meeting_url,
                exc_info=True,
            )
            return []

    async def _raise_portal_listing(
        self, url: str, subdomain: str, api_base: str
    ) -> None:
        """Always raises: `CalendarPageError` with the tenant's newest past
        events that have a recording (falling back to the newest past events
        of any kind when none do), or `ValueError` when the tenant has no
        events at all or the API can't be read."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params = {
            "$top": str(_PORTAL_LISTING_SCAN),
            "$orderby": "startDateTime desc",
            "$filter": f"startDateTime lt {now}",
        }
        events: list[dict] = []
        next_url: str | None = f"{api_base}/Events"
        next_params: dict | None = params
        async with aiohttp.ClientSession() as session:
            for page in range(_PORTAL_LISTING_MAX_PAGES):
                if not next_url or len(events) >= _PORTAL_LISTING_SCAN:
                    break
                try:
                    async with session.get(
                        next_url,
                        params=next_params,
                        timeout=aiohttp.ClientTimeout(total=20),
                    ) as resp:
                        resp.raise_for_status()
                        body = await resp.json()
                except Exception:
                    # A later page failing keeps what earlier pages gave us.
                    if page == 0:
                        raise
                    logger.warning(
                        "CivicClerk Events page %s failed for %s; using %s events",
                        page + 1,
                        subdomain,
                        len(events),
                        exc_info=True,
                    )
                    break
                events.extend(body.get("value") or [])
                next_url = body.get("@odata.nextLink")
                next_params = None  # the nextLink already carries its query
                if next_url and not next_url.startswith(f"{api_base}/"):
                    break  # never follow a link off this tenant's API
        events = events[:_PORTAL_LISTING_SCAN]

        def candidate(e: dict) -> CalendarCandidate:
            return {
                "title": (e.get("eventName") or "").strip() or "Meeting",
                "date": (e.get("eventDate") or e.get("startDateTime") or "")[:10],
                "url": f"https://{subdomain}.portal.civicclerk.com/event/{e['id']}/media",
            }

        def has_video(e: dict) -> bool:
            return bool(e.get("hasMedia")) or any(e.get(f) for f in _EVENT_VIDEO_FIELDS)

        # Newest first (the API already sorts this way; kept explicit), then
        # recordings only when any exist.
        events.sort(key=lambda e: e.get("startDateTime") or "", reverse=True)
        with_video = [e for e in events if has_video(e)]
        chosen = (with_video or events)[:_PORTAL_LISTING_MAX]
        if not chosen:
            raise ValueError(f"No meetings found on CivicClerk portal {url}")
        raise CalendarPageError(
            message=(
                "This is a CivicClerk portal home page with multiple meetings, "
                "not a link to one specific meeting."
            ),
            candidates=[candidate(e) for e in chosen],
        )

    @staticmethod
    async def _fetch_json_pair(session: aiohttp.ClientSession, url_a: str, url_b: str):
        async def get(u):
            async with session.get(u, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                resp.raise_for_status()
                return await resp.json()

        import asyncio

        return await asyncio.gather(get(url_a), get(url_b))

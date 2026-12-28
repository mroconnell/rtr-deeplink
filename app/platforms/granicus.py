import asyncio
import csv
import html as _html
import logging
import random
import re
import time
from datetime import date as _date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Dict, Tuple
from urllib.parse import urlparse, parse_qs, urljoin

import aiohttp
import wordninja
from bs4 import BeautifulSoup

from .base import AssetFinder, CalendarPageError
from .media_scan import is_hls_url, scan_media_urls, media_type
from .models import AlternateTranscript, ResolvedMeeting, TranscriptSegment
from ..utils import jurisdiction_enrich
from ..utils.meeting_dates import title_date
from ..utils.url_guard import read_capped_text
from ..utils.vtt_parser import (
    STRUCTURED_CAPTION_PARSERS,
    decode_vtt_bytes,
    detect_language_from_texts,
    is_likely_garbled,
    parse_captions_by_extension,
)

logger = logging.getLogger("rtr_deeplink.granicus")

# WO-1965: a Granicus tenant lists its video meetings under a numbered
# `view_id` (`ViewPublisherRSS.php?view_id=N&mode=video`), and a bare host
# like `cityoftacoma.granicus.com` does not say which number. The
# 2026-10-07 measurement (274 tenants with no known feed) found 25 feeds,
# 11 of them only at ids 44-50, so a short live probe inside a reader's
# request would miss most of them. This file stores each tenant's view
# once, found by `scripts/probe_granicus_view_ids.py` (run from the office
# Mac: this repo's cloud sessions get a 403 from granicus.com). One row
# per (host, view_id). A host shared by several governments has one row
# per body, and `channel_title` (the feed's own channel title, minus
# "(Videos Feed)") is what tells them apart. Same idea as Swagit's
# `swagit_views.csv`.
GRANICUS_VIEWS_FILE = (
    Path(__file__).resolve().parent.parent
    / "utils"
    / "jurisdiction_data"
    / "granicus_views.csv"
)


def _normalize_granicus_host(host: str) -> str:
    host = (host or "").strip().lower().split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


@lru_cache(maxsize=1)
def known_granicus_views() -> Dict[str, List[Tuple[str, str]]]:
    """Granicus host -> [(view_id, channel_title)], in file order. A
    repeated (host, view_id) row is dropped."""
    views: Dict[str, List[Tuple[str, str]]] = {}
    if not GRANICUS_VIEWS_FILE.exists():
        return views
    with GRANICUS_VIEWS_FILE.open(newline="") as f:
        for row in csv.DictReader(f):
            host = _normalize_granicus_host(row.get("host") or "")
            view = (row.get("view_id") or "").strip()
            if not host or not view.isdigit():
                continue
            rows = views.setdefault(host, [])
            if view not in {v for v, _ in rows}:
                rows.append((view, (row.get("channel_title") or "").strip()))
    return views


def known_granicus_views_for(host: str) -> List[Tuple[str, str]]:
    """Every stored (view_id, channel_title) for a Granicus host, or []."""
    return list(known_granicus_views().get(_normalize_granicus_host(host), []))


TARGET_LANGUAGE = "en"
_MAX_KNOWN_VIEWS_FOR_DATE = 3

# Real bug confirmed live 2026-08-10 (Memphis, TN, clip 9789): the page's
# own body text has no date for *this* meeting anywhere, but does have
# "V. APPROVAL OF PREVIOUS MEETING MINUTES (December 5, 2023)" -- a
# standard agenda item referencing the *prior* meeting's date, which the
# body-text date scan below previously grabbed as if it were this
# meeting's own date (wrong by 14 days: the real date was December 19,
# 2023). A wrong date is worse than a missing one, so this is stripped
# out before date-parsing gets a chance to match inside it -- confirmed
# via the same real page that no OTHER date-shaped text exists there at
# all, so the fix correctly turns a wrong date into an honest missing one
# (matching how a different real Memphis clip with no date-shaped text
# anywhere, 10031, already came through with date=None), not a different
# wrong guess. Deliberately scoped to a parenthetical right after
# "previous/prior/last meeting" (the exact real shape confirmed) rather
# than a loose N-character window -- a wider window risks eating a real,
# unrelated date that happens to follow shortly after on some other
# page's differently-worded text.
_PREVIOUS_MEETING_DATE_RE = re.compile(
    r"(?:previous|prior|last)\s+meeting[^()]{0,40}\([^)]{0,40}\)", re.IGNORECASE
)

# Governing-body keywords used to decide whether the RSS channel title's
# second half ("City Council", "New View", "All City Dockets", ...) is
# worth appending to a page-scraped title that doesn't already name a body,
# versus a generic/unhelpful channel label not worth adding as noise.
GOVERNING_BODY_KEYWORDS = ("council", "commission", "board", "committee", "hearing")

# Meeting-access boilerplate a customer pastes into the clip's own title:
# Zoom join URLs, meeting IDs, passcodes, attend-in-person instructions.
# All five markers are real, confirmed live in production titles on
# 2026-08-23 (San Mateo County x2: trailing "https://smcgov.zoom.us/j/...";
# Hercules: "...7:00 P.M.In-Person in Council Chambers or to Listen only:
# Zoom ID: 853 6598 5956Zoom Passcode: ..." -- one title even carried a
# live Zoom passcode into Google's crawl; Blount County: "Live stream via
# https://zoom.us/join / Zoom Meeting ID: ..."; one unknown-jurisdiction
# clip: "Meeting ID: 895 1103 3332 Passcode: 193069"). Everything from
# the first marker on is dropped; the marker list is closed and curated
# (the repo's stoplist idiom) rather than a general "looks like
# instructions" guess, and a title that would become empty is left alone.
_ACCESS_TAIL_RE = re.compile(
    r"""[\s\-–—:,]*
    (?:
        (?:https?://)?[a-z0-9.\-]*zoom\.us/\S*
      | zoom\s+(?:meeting\s+)?id\s*:
      | zoom\s+passcode\s*:
      | meeting\s+id\s*:\s*\d[\d\s]{4,}
      | passcode\s*:\s*\S+
      | in-?person\s+(?:in|at)\s
      | live\s+stream\s+via\s
    ).*$""",
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)


def _strip_meeting_access_tail(title: str) -> str:
    stripped = _ACCESS_TAIL_RE.sub("", title).strip(" \t\r\n-–—:,")
    return stripped or title


# AgendaViewer.php's agenda-attachment redirect lands, for at least Benicia
# and Clayton (confirmed live 2026-09-02), on a *virtual-hosted-style* S3 URL
# for a bucket whose name contains an underscore --
# `granicus_production_attachments.s3.amazonaws.com`. An underscore is a
# syntactically invalid DNS label, so AWS's own wildcard cert for
# `*.s3.amazonaws.com` never matches it and the TLS handshake fails outright
# (`ClientConnectorCertificateError: ... Hostname mismatch`) before any
# response is ever received -- confirmed this isn't the local-venv trust-
# store gap CLAUDE.md documents elsewhere (that's already handled via
# SSL_CERT_FILE/certifi and would fail differently, with a "self-signed
# certificate" style error, not a hostname mismatch against a real CA-issued
# cert). *Path-style* addressing (`s3.amazonaws.com/{bucket}/{key}`) uses
# AWS's real `s3.amazonaws.com` certificate instead and serves the identical
# object -- confirmed live, byte-identical PDF, same Content-Length. This
# bucket is shared across Granicus's whole customer base (it's Granicus's
# own infra, not per-tenant), so the same silent failure very plausibly
# affects every customer's agenda-attachment redirect, not just these two.
_S3_UNDERSCORE_BUCKET_RE = re.compile(
    r"^([a-z0-9][a-z0-9_.\-]*)\.s3\.amazonaws\.com$", re.IGNORECASE
)


def _is_broken_s3_underscore_host(host: str) -> bool:
    match = _S3_UNDERSCORE_BUCKET_RE.match(host or "")
    return bool(match and "_" in match.group(1))


# Every Granicus page's own `<meta name="description">` follows this exact
# template regardless of tenant type -- confirmed live 2026-09-10 on 4
# distinct real tenants: a water district ("Live and Recorded Public
# meetings of February 2025 Governing Board Meeting for South Florida
# Water Management District"), a transit authority ("...for Utah Transit
# Authority (UTA)"), a council of governments ("...for Southern California
# Association of Governments"), and an ordinary city ("...for Panama City
# Beach"). This is the one reliable jurisdiction source for the special-
# district/agency population that has no "City of X" phrasing anywhere on
# the page and no Census-table subdomain match either (BACKLOG.md's
# "sfwmd -> S Fw, MD" case) -- those pages correctly decline to guess today
# and land as "Unknown Jurisdiction". `.+ for` is deliberately greedy so it
# matches the LAST " for " in the string, not the first -- a meeting title
# containing its own "for" ("Request for Proposals Committee Meeting")
# must not truncate the match before the real organization name.
_META_DESCRIPTION_ORG_RE = re.compile(
    r"^Live and Recorded Public [Mm]eetings? of .+ for (.+)$"
)


def _extract_org_from_meta_description(soup: BeautifulSoup) -> Optional[str]:
    """The organization name Granicus itself prints after "for" in the
    page's own meta description, or None when the tag is missing or
    doesn't match the known template (never guessed from a looser
    pattern -- see `_META_DESCRIPTION_ORG_RE`'s own comment).

    This is deliberately NOT run through the same validation gate
    `extract_jurisdiction_chain()` applies to its own candidates -- a real
    special district (water/utility/transit/regional authority) will
    never validate against the national place/county tables (they aren't
    in any lookup table, by design -- see `GOVERNMENT_IDENTITY_
    ARCHITECTURE.md` decision D3), and discarding an unvalidatable
    candidate here would just reproduce the current "Unknown Jurisdiction"
    outcome this exists to fix. The caller passes this straight to
    `finalize_jurisdiction()` like any other adapter-native candidate,
    which already keeps an unvalidatable name unchanged at confidence
    "unverified" rather than guessing or discarding it -- the same trust
    level real school districts and MPOs already get.

    Rejects a domain-shaped result (has a dot, no spaces) the same way
    `_fetch_channel_info()`'s RSS-title tier already does -- confirmed
    real and live on this exact template: lcd.granicus.com's own meta
    description is "...for lcd.granicus.com", the identical misconfigured-
    customer-echoes-their-own-hostname shape already documented on that
    tenant's RSS `<title>` (see the comment above `channel_jurisdiction`'s
    use in `resolve()`). A domain string is never a real jurisdiction.
    """
    tag = soup.find("meta", attrs={"name": "description"})
    content = (tag.get("content") or "").strip() if tag else ""
    if not content:
        return None
    match = _META_DESCRIPTION_ORG_RE.match(content)
    if not match:
        return None
    org = match.group(1).strip()
    if not org:
        return None
    if "." in org and " " not in org:
        return None
    return org


def _s3_path_style(url: str) -> str:
    """Rewrites a virtual-hosted-style S3 URL to path-style, but only when
    the bucket name actually contains an underscore -- the one confirmed
    TLS-breaking case. Every other URL (including ordinary `*.s3.amazonaws.
    com` hosts, which verify fine) is returned unchanged."""
    parsed = urlparse(url)
    if not _is_broken_s3_underscore_host(parsed.netloc):
        return url
    bucket = _S3_UNDERSCORE_BUCKET_RE.match(parsed.netloc).group(1)
    return parsed._replace(
        netloc="s3.amazonaws.com", path=f"/{bucket}{parsed.path}"
    ).geturl()


US_STATE_ABBREVIATIONS = {
    "al",
    "ak",
    "az",
    "ar",
    "ca",
    "co",
    "ct",
    "de",
    "fl",
    "ga",
    "hi",
    "id",
    "il",
    "in",
    "ia",
    "ks",
    "ky",
    "la",
    "me",
    "md",
    "ma",
    "mi",
    "mn",
    "ms",
    "mo",
    "mt",
    "ne",
    "nv",
    "nh",
    "nj",
    "nm",
    "ny",
    "nc",
    "nd",
    "oh",
    "ok",
    "or",
    "pa",
    "ri",
    "sc",
    "sd",
    "tn",
    "tx",
    "ut",
    "vt",
    "va",
    "wa",
    "wv",
    "wi",
    "wy",
    "dc",
}


# WO-1005 (2026-09-22): a real access-ladder run (BACKLOG_DONE.md's
# WO-919 entry) reported tnga.granicus.com (Tennessee's legislature) and
# nvleg.granicus.com (Nevada's) both answering the adapter's plain fetch
# with HTTP 403 and a realistic browser header set with HTTP 200. Live
# re-verification on 2026-09-22 (this WO) could NOT reproduce a 403 on
# either host on any of several fetch attempts (bare aiohttp defaults,
# empty User-Agent, a `python-requests/...` UA, and this adapter's own
# existing Windows-Chrome `self.headers` all returned 200) -- a real,
# full `resolve()` succeeded end-to-end for a real clip on each tenant
# with no header changes needed. Per CLAUDE.md's "a backlog entry is a
# lead, not a spec" rule this is flagged rather than silently assumed:
# the block was very plausibly real and IP-reputation/rate/time-of-day
# dependent (an Apache host with no Cloudflare WAF in front of either
# tenant, so not a JS challenge -- more likely a UA/behavior-based rule
# that wasn't triggered this session), not a wrong original finding. This
# rung is kept as a real, narrowly-scoped defensive fallback for
# whatever produced it, exactly like CLAUDE.md's "politely" bullet
# already describes for this same file's hotlink-check UA and Vimeo's
# accepted-video-format precedent -- giving a host the specific,
# realistic request shape it's asking for, not evading anything.
_BROWSER_RETRY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}


# Granicus's own captions.vtt appears to stop at exactly this many cues
# on very long meetings (see resolve()'s check). Same name as
# scripts/scan_truncated_transcripts.py's copy. A named constant so a test
# can prove the "exactly N" rule with a 3-cue file (WO-1090).
GRANICUS_CUE_CAP = 36000


class GranicusAssetFinder(AssetFinder):
    """Resolves video + transcript for a Granicus meeting page.

    Ported from rtr-transcripts/app/services/granicus.py, which we validated
    against 12 real Granicus-hosted cities (San Diego, Oakland, Berkeley,
    Alexandria VA, Boston, San Francisco, etc.) — the fetch/parse/media-URL
    logic works. Stripped of MongoDB/Beanie/job-queue/websocket dependencies,
    since this app has no database. Two real bugs found during that testing
    are fixed here:
      1. extract_media_urls no longer returns relative paths (e.g.
         "/videos/5361/captions.vtt") unresolved — everything is run through
         urljoin() against the page URL before being treated as fetchable.
      2. Caption text is parsed and returned directly in the response
         (as `segments`), instead of only being persisted to a database and
         never surfaced to the caller.
    """

    platform_name = "granicus"

    def __init__(self):
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

    async def _fetch_page(
        self, session: aiohttp.ClientSession, url: str, max_retries: int = 3
    ) -> Tuple[str, str]:
        """Returns (html, final_url) -- final_url is the post-redirect URL,
        which matters because a real MediaPlayer.php?clip_id=... URL (how
        Granicus's own UI shares links) always redirects to /player/clip/{id}
        before we ever see it. Callers that pattern-match on URL shape (see
        _extract_clip_id) must use final_url, not the originally-submitted
        one, or that matching silently never fires -- confirmed via a real
        Mountain View meeting submitted as a MediaPlayer.php URL, where the
        old code (matching against the pre-redirect url) never guessed the
        captions.vtt path at all.

        WO-1005 (2026-09-22): a 403 specifically (not any other error) gets
        ONE extra, one-shot attempt with a fuller browser header set
        (`_BROWSER_RETRY_HEADERS`, see its own module comment) before this
        falls through to the ordinary backoff-and-retry loop below with the
        original headers. A 404 never reaches this -- a missing page stays
        missing regardless of what headers ask for it, so retrying one with
        different headers would just waste a request, exactly the case
        this is deliberately NOT built to handle.
        """
        last_error = None
        tried_browser_headers = False
        for attempt in range(max_retries):
            try:
                async with session.get(
                    url,
                    headers=self.headers,
                    allow_redirects=True,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    if response.status == 403 and not tried_browser_headers:
                        tried_browser_headers = True
                        async with session.get(
                            url,
                            headers=_BROWSER_RETRY_HEADERS,
                            allow_redirects=True,
                            timeout=aiohttp.ClientTimeout(total=30),
                        ) as retry_response:
                            if retry_response.status < 400:
                                return (
                                    await read_capped_text(retry_response),
                                    str(retry_response.url),
                                )
                            raise aiohttp.ClientError(
                                f"HTTP {response.status} for {url} (browser-"
                                f"headers retry also got HTTP {retry_response.status})"
                            )
                    if response.status >= 400:
                        raise aiohttp.ClientError(f"HTTP {response.status} for {url}")
                    # WO-938, 2026-09-21: a real `AgendaViewer.php`
                    # response (Harrisonburg, VA, WO-134) raised an
                    # unhandled `UnicodeDecodeError` out of the plain
                    # `response.text()` call this used to make -- the
                    # same shape `civicplus.py` (WO-285) and
                    # `escribe.py` (WO-938) already fixed, both via
                    # `url_guard.read_capped_text()`. Reused here rather
                    # than a new adapter-local fallback, same reasoning
                    # -- plus a free response-size cap this fetch had
                    # none of before.
                    return await read_capped_text(response), str(response.url)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e
                if attempt == max_retries - 1:
                    raise
                await asyncio.sleep((2**attempt) * random.uniform(0.5, 1.5))
        raise aiohttp.ClientError(f"Failed to fetch {url}: {last_error}")

    def _extract_metadata(
        self, soup: BeautifulSoup, url: str, html: str
    ) -> Dict[str, Optional[str]]:
        def text_of(selector) -> Optional[str]:
            el = soup.select_one(selector)
            if el:
                content = el.get_text(" ", strip=True)
                return content.strip() or None
            return None

        def meta_content(selector) -> Optional[str]:
            el = soup.select_one(selector)
            if el:
                content = el.get("content")
                return content.strip() if content else None
            return None

        title = (
            meta_content('meta[property="og:title"]')
            or text_of("h1")
            or (soup.title.get_text(strip=True) if soup.title else None)
        )
        if title:
            title = _strip_meeting_access_tail(title)

        date = None
        # Where the date came from matters downstream: resolve() lets the
        # RSS item's structured date beat a "body"-sourced one (a guess
        # mined from arbitrary agenda text) but never a "meta"/"title"
        # one (the page's own statement about this meeting) -- see the
        # Tulsa case in _parse_date_string()'s docstring, where the RSS
        # feed had the real date all along and the body guess won.
        date_source = None
        date_str = meta_content('meta[property="article:published_time"]')
        if date_str:
            date = self._parse_date_string(date_str)
            date_source = "meta" if date else None
        if not date and title:
            date = self._parse_date_string(title)
            date_source = "title" if date else None
        if not date:
            body_text = soup.get_text(" ", strip=True)[:2000]
            body_text = _PREVIOUS_MEETING_DATE_RE.sub("", body_text)
            # +1 day of tolerance: "today" in the server's timezone can
            # trail the customer's own local date for a same-day archive.
            date = self._parse_date_string(
                body_text,
                max_date=(_date.today() + timedelta(days=1)).isoformat(),
            )
            date_source = "body" if date else None

        # "City of San Diego" in the page body is a more reliable jurisdiction
        # source than guessing from the subdomain -- confirmed present on
        # multiple real Granicus pages (San Diego, Richmond via eScribe/
        # iSiLIVE). Preferred over subdomain segmentation; itself overridden
        # later in resolve() by the RSS channel title when available (see
        # _fetch_channel_info), which is the most reliable source of all.
        jurisdiction = None
        # Include the meta description, not just visible body text -- found
        # a real case (sdcounty.granicus.com) where "San Diego County" only
        # appears inside <meta name="description" content="...">, which
        # soup.get_text() never sees since it only walks text nodes, not
        # attribute values.
        page_text = (
            soup.get_text(" ", strip=True)
            + " "
            + (meta_content('meta[name="description"]') or "")
        )
        # Real bug fixed 2026-08-16 (WO-14, BACKLOG.md): this used to be a
        # bare `re.search(r"\b(City|County|Town) of ([A-Z][A-Za-z .]{1,40})",
        # ...)` with no sentence/tag boundary, so once "City of X" matched it
        # kept consuming letters/spaces/periods for up to 40 more characters
        # regardless of whether that text was still the city name --
        # confirmed live on 9 real customers (Sarasota, Punta Gorda,
        # Huntsville, Fort Worth, Edgewater, Castle Rock, Castle Pines,
        # Boston, Milwaukee), e.g. hercules.granicus.com/player/clip/1306
        # producing 'City of Hercules. XIV. PUBLIC COMMUNICATIONS XV. '
        # character for character. extract_jurisdiction_chain() is the same
        # bounded stop-rule/capitalization-walk chain already shipped for
        # swagit/civicclerk/generic_fallback -- every candidate it returns
        # is validated against the Census tables (directly or via
        # trim-repair) before being accepted, so it declines instead of
        # guessing when nothing cleanly bounds the match.
        jurisdiction = jurisdiction_enrich.extract_jurisdiction_chain(
            page_text=page_text, html=html, url=url
        )
        if not jurisdiction:
            # Some counties are phrased the other way round on their own
            # pages ("San Diego County" rather than "County of San Diego") --
            # confirmed on a real sdcounty.granicus.com page, where the
            # City-of/County-of pattern above doesn't match at all. Not
            # covered by extract_jurisdiction_chain(), which only handles
            # "X of Y" phrasing.
            reversed_match = re.search(
                r"\b([A-Z][A-Za-z]+(?: [A-Z][A-Za-z]+){0,2}) (County|Parish)\b",
                page_text,
            )
            if reversed_match:
                jurisdiction = (
                    f"{reversed_match.group(1).strip()} {reversed_match.group(2)}"
                )

        netloc = urlparse(url).netloc
        domain_parts = netloc.split(".")
        if (
            not jurisdiction
            and len(domain_parts) > 1
            and domain_parts[0] not in ("www", "granicus")
        ):
            candidate = self._humanize_subdomain(domain_parts[0], url)
            if candidate:
                jurisdiction = candidate

        # Last resort before giving up: Granicus's own meta description
        # names the real organization even when neither the page's visible
        # text nor its subdomain does -- the special-district/agency
        # population `_humanize_subdomain()` correctly declines to guess
        # for (an acronym subdomain never validates as a place). See
        # `_extract_org_from_meta_description()`'s own docstring.
        if not jurisdiction:
            candidate = _extract_org_from_meta_description(soup)
            if candidate:
                jurisdiction = candidate

        jurisdiction = jurisdiction or "Unknown Jurisdiction"

        if not title:
            title = f"{jurisdiction} Meeting" + (f" - {date}" if date else "")

        return {
            "title": title[:500],
            "date": date,
            "date_source": date_source,
            "jurisdiction": jurisdiction[:200],
            "page_text": page_text,
        }

    @staticmethod
    def _humanize_subdomain(subdomain: str, url: str) -> Optional[str]:
        """Turn a concatenated subdomain like "sandiego" or "leaguecitytx"
        into "San Diego" / "League City, TX". The name itself comes from
        `jurisdiction_enrich.validated_subdomain_extract()` -- Census-
        table-validated (raw label tried first, then a wordninja split),
        declining (returning None) rather than guessing when neither form
        is a real place name. Real bug this replaced: a bare
        wordninja-always-guess produced confident garbage on acronym
        subdomains, e.g. "sfwmd" -> "S Fw, MD" (South Florida Water
        Management District's trailing "md" misread as a Maryland state
        suffix), "psrc2" -> "Psr C 2", "rideuta" -> "Ride Uta" -- see
        BACKLOG.md. A trailing US state abbreviation is still stripped and
        reattached as a ", ST" suffix independently of validation, same as
        before -- some subdomains encode it specifically to disambiguate a
        nationally-ambiguous city name (e.g. "leaguecitytx").
        """
        words = wordninja.split(subdomain)
        state_suffix = None
        if words and len(words) > 1 and words[-1].lower() in US_STATE_ABBREVIATIONS:
            state_suffix = words[-1].upper()

        name = jurisdiction_enrich.validated_subdomain_extract(url)
        if not name:
            return None

        return f"{name}, {state_suffix}" if state_suffix else name

    @staticmethod
    def _parse_date_string(text: str, max_date: Optional[str] = None) -> Optional[str]:
        """First parseable date in `text`, as YYYY-MM-DD. `max_date`
        (YYYY-MM-DD, inclusive) skips any match after it and keeps
        scanning -- used ONLY by the body-text last-resort scan in
        `_extract_metadata()`: a date mined out of arbitrary agenda text
        can legitimately be a *future* date that isn't the meeting's own
        (confirmed live 2026-08-23 on three separate real customers:
        Mission Viejo's "Calling for a General Municipal Election on
        November 3, 2026" agenda item, Tulsa's "current term expires
        December 31, 2026" appointment item, Tarrant County College's
        "Consulting Services Through August 31, 2026" contract item --
        every one stored as the meeting's date in production). A
        recorded clip's own meeting date is never meaningfully in the
        future, so for that one guessing path a future match is
        evidence of a wrong match, not a future meeting. Title/meta/RSS
        dates never pass max_date -- a legitimately-scheduled upcoming
        meeting resolved early keeps its real future date there."""
        if not text:
            return None
        patterns = [
            r"\b(20\d{2})-(0?[1-9]|1[0-2])-(0?[1-9]|[12]\d|3[01])\b",
            r"\b(0?[1-9]|1[0-2])[/-](0?[1-9]|[12]\d|3[01])[/-](20\d{2})\b",
            r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* "
            r"(0?[1-9]|[12]\d|3[01]),? (20\d{2})\b",
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                for fmt in (
                    "%Y-%m-%d",
                    "%m-%d-%Y",
                    "%m/%d/%Y",
                    "%B %d, %Y",
                    "%b %d, %Y",
                ):
                    try:
                        parsed = datetime.strptime(match.group(0), fmt).strftime(
                            "%Y-%m-%d"
                        )
                    except ValueError:
                        continue
                    if max_date and parsed > max_date:
                        break  # this match is future junk; try the next match
                    return parsed
        return None

    _DOCKET_DATE_RE = re.compile(r"_(\d{2})-(\d{2})-(\d{2})_")

    @staticmethod
    def _extract_date_from_document_links(soup: BeautifulSoup) -> Optional[str]:
        """Last-resort date fallback, tried only after both page text and
        the RSS feed have failed -- confirmed real and needed on
        Alexandria, VA's Granicus pages (clip 6490), which are thin
        client-rendered shells with almost no static visible text (no
        og:title, no h1, under 700 characters of body text total) and no
        view_id to cross-reference against an RSS feed either.

        Agenda/Minutes document links are still server-rendered as plain
        `data-url="...pdf"` attributes even on a page this thin -- missed
        by every text-based source above since attribute values aren't
        visible text -- and Legistar-hosted Granicus cities name those
        files with a "_YY-MM-DD_" fragment, e.g.
        "..._25-04-02_Docket.pdf" for an April 2, 2025 meeting (confirmed
        consistent across that same real meeting's Agenda and Minutes
        links both).
        """
        for el in soup.select("[data-url]"):
            match = GranicusAssetFinder._DOCKET_DATE_RE.search(el.get("data-url") or "")
            if not match:
                continue
            yy, mm, dd = match.groups()
            try:
                return datetime.strptime(f"20{yy}-{mm}-{dd}", "%Y-%m-%d").strftime(
                    "%Y-%m-%d"
                )
            except ValueError:
                continue
        return None

    @staticmethod
    def _extract_clip_id(page_url: str) -> Optional[str]:
        """Pull the numeric clip id out of any of Granicus's three
        *archived-clip* URL shapes: path-based /player/clip/{id},
        path-based /videos/{id}/, or query-based ?clip_id={id}
        (MediaPlayer.php). Must be called with the post-redirect URL --
        see _fetch_page's docstring.

        Deliberately does NOT also match the fourth known shape,
        ?event_id={id} (MediaPlayer.php, redirecting to /player/event/{id})
        -- see _extract_event_id() below for why that id is a genuinely
        different, non-interchangeable namespace and must never be
        returned from here.
        """
        if "granicus.com/player/clip/" in page_url:
            return page_url.split("/player/clip/")[1].split("?")[0].split("/")[0]
        if "granicus.com/videos/" in page_url:
            return page_url.split("/videos/")[1].split("/")[0]
        query = parse_qs(urlparse(page_url).query)
        return query.get("clip_id", [None])[0]

    @staticmethod
    def _extract_event_id(page_url: str) -> Optional[str]:
        """Pull the numeric event id out of Granicus's fourth URL shape --
        query-based ?event_id={id} (MediaPlayer.php), which 302-redirects
        to path-based /player/event/{id}?redirect=true. Confirmed live
        2026-08-21 across 4 real cities discovered via PrimeGov's own
        video delegation (Calabasas CA, Elk Grove CA, Emeryville CA --
        real Granicus subdomain "emeryville.granicus.com", NOT
        "emeryvilleca.granicus.com" as the PrimeGov tenant name would
        suggest; that subdomain 404s -- and Nassau County FL, real
        Granicus subdomain "nassaufl.granicus.com"), one directly fetched
        (both plain HTTP and, for Calabasas, a real rendered-browser
        check) per tenant, plus 11 more historical event_id examples
        (15 total) surfaced from the same 4 tenants' own PrimeGov
        ListArchivedMeetings history.

        Deliberately kept as a fully separate id namespace from clip_id,
        never merged into it or passed to any clip_id-shaped endpoint
        (video URL guess, AgendaViewer.php, MinutesViewer.php, the
        /videos/{id}/player fallback) -- confirmed real and necessary,
        not a hypothetical caution: every one of the 15 confirmed
        examples above has an event_id far outside that same tenant's
        real clip_id range (e.g. Calabasas event_id=1525 vs. real
        clip_ids in the 7000s-8000s), so treating them as
        interchangeable risks either a wasted request or -- worse -- a
        coincidental collision with a real, unrelated clip_id on the
        same tenant, silently producing a wrong meeting's video.

        Every one of the 15 confirmed examples also corresponds, per
        PrimeGov's own ListArchivedMeetings API, to a meeting with
        streamCompleted=False and mediaManagerClipPubliclyAvailable=False
        -- i.e. genuinely not yet archived, not merely a shape this
        scanner failed to detect. Confirmed by fetching the real
        post-redirect /player/event/{id} page directly (all 4 tenants,
        both via plain HTTP and a real rendered-browser check on
        Calabasas): no video-player library is even loaded, no video
        element or media URL of any kind appears anywhere in the page,
        and the page's own static, server-rendered
        `<div id="player-error">` reads "The event you selected is not
        currently in progress." -- see _extract_live_status_message(),
        which surfaces that exact real message as the video warning
        instead of guessing at a nonexistent video.
        """
        if "granicus.com/player/event/" in page_url:
            return page_url.split("/player/event/")[1].split("?")[0].split("/")[0]
        query = parse_qs(urlparse(page_url).query)
        return query.get("event_id", [None])[0]

    @staticmethod
    def _extract_live_status_message(soup: BeautifulSoup) -> Optional[str]:
        """Granicus's /player/event/{id} page (the event_id URL shape --
        see _extract_event_id()) renders a real, specific, server-side
        status message in a static `#player-error` div when there's no
        video to show -- confirmed verbatim identical across 4 real
        cities (Calabasas CA, Elk Grove CA, Emeryville CA, Nassau County
        FL, 2026-08-21): "The event you selected is not currently in
        progress." Surfaced directly as the video warning when present
        (see resolve()) since it's Granicus's own accurate explanation,
        more honest than a generic "no playable video found" that implies
        we merely failed to find one that exists. Not limited to the
        event_id case specifically -- if this div shows up on any other
        Granicus page shape, its message is equally real and worth
        surfacing the same way.
        """
        el = soup.select_one("#player-error")
        if not el:
            return None
        text = el.get_text(" ", strip=True)
        return text or None

    def _extract_media_urls(self, html: str, page_url: str) -> List[str]:
        """Find media asset URLs on the page: Granicus's own guessed-VTT-path
        heuristic (its player/clip URLs don't always embed the caption URL
        directly in HTML) plus the shared generic regex scan.
        """
        media_urls = set()

        video_id = self._extract_clip_id(page_url)
        if video_id:
            domain = urlparse(page_url).netloc
            media_urls.add(f"https://{domain}/videos/{video_id}/captions.vtt")

        media_urls.update(scan_media_urls(html, page_url))

        return list(media_urls)

    _media_type = staticmethod(media_type)

    @staticmethod
    def _pick_video_url(media_urls: List[str]) -> Tuple[Optional[str], Optional[str]]:
        """m3u8 preferred over a bare mp4 when both are present -- HLS gets
        adaptive bitrate via hls.js, a direct mp4 doesn't."""
        for candidate in media_urls:
            if media_type(candidate) == "video" and is_hls_url(candidate):
                return candidate, "m3u8"
        for candidate in media_urls:
            if media_type(candidate) == "video":
                return candidate, "mp4"
        return None, None

    @staticmethod
    async def _fetch_video_from_player_page(
        session: aiohttp.ClientSession, domain: str, clip_id: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Fallback video discovery for cities whose MediaPlayer.php still
        embeds the legacy Flash player object (a `stream_type=rtmp` URL --
        unplayable in any modern browser, Flash is gone) instead of a
        scannable HLS/mp4 reference. Confirmed real via Fountain Valley CA
        (clip 607, user-reported 2026-08-08): MediaPlayer.php's HTML has
        zero .m3u8/.mp4 anywhere, only that Flash embed -- but Granicus's
        newer `/videos/{id}/player` page for the same clip loads hls.js
        against a real, working .m3u8 stream. Only called when the main
        page scan already found nothing, so cities where the video's
        already on the main page (the common case) pay no extra request.
        Single-attempt, not `_fetch_page`'s retry-with-backoff -- this is an
        opportunistic probe on top of an already-successful resolve, not
        the one request the whole resolve depends on, so it fails cheap
        and fast the same way `_fetch_caption_file` does.
        """
        player_url = f"https://{domain}/videos/{clip_id}/player"
        try:
            async with session.get(
                player_url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                if response.status != 200:
                    return None, None
                html = await response.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None, None
        return GranicusAssetFinder._pick_video_url(scan_media_urls(html, player_url))

    async def resolve(self, url: str) -> ResolvedMeeting:
        stored_hub_urls = stored_view_urls_for_bare_host(url)
        if stored_hub_urls:
            # WO-1965: a bare tenant host whose view is stored in
            # granicus_views.csv lists that view's meetings. A host with
            # no stored row keeps the old behavior below.
            candidates = await list_stored_view_meetings(stored_hub_urls)
            if candidates:
                raise CalendarPageError(
                    message=(
                        "This is a Granicus meeting list with multiple "
                        "meetings, not a link to one specific meeting."
                    ),
                    candidates=candidates,
                )
        if _is_view_publisher_hub(url):
            # A ViewPublisher hub is a list of meetings, not one meeting:
            # hand the user the pick-list instead of "no playable video".
            # An empty/unreadable feed falls through to the old behavior.
            candidates = await list_hub_meetings(url)
            if candidates:
                raise CalendarPageError(
                    message=(
                        "This is a Granicus meeting list with multiple "
                        "meetings, not a link to one specific meeting."
                    ),
                    candidates=candidates,
                )
        video_warnings: List[str] = []
        transcript_warnings: List[str] = []
        async with aiohttp.ClientSession() as session:
            html, final_url = await self._fetch_page(session, url)
            soup = BeautifulSoup(html, "html.parser")
            metadata = self._extract_metadata(soup, final_url, html)
            media_urls = self._extract_media_urls(html, final_url)
            clip_id = self._extract_clip_id(final_url)
            # Only looked up when there's no real clip_id -- a meeting
            # that hasn't been streamed/archived yet (see
            # _extract_event_id's docstring). Never treated as
            # interchangeable with clip_id anywhere below.
            event_id = None if clip_id else self._extract_event_id(final_url)

            # The RSS channel title (constant per view_id, distinct from each
            # meeting's own often-poor-quality title -- confirmed real
            # examples like San Diego's "Tuesday Agenda Revised Added
            # S500-S511") is the most reliable source of both jurisdiction
            # and governing-body name, when it's available at all. The RSS
            # item matched by clip_id is likewise the most reliable date
            # source when the page itself has none -- confirmed real (San
            # Francisco Board of Supervisors, clip 52945: no date anywhere
            # on the page, but a real RSS pubDate).
            (
                channel_jurisdiction,
                channel_body,
                item_date,
            ) = await self._fetch_channel_info(session, final_url, clip_id)
            if channel_jurisdiction:
                metadata["jurisdiction"] = channel_jurisdiction
            if not item_date and (
                not metadata["date"] or metadata.get("date_source") == "body"
            ):
                item_date = await self._date_from_known_views(
                    session, final_url, clip_id
                )
            # Neither source above (body-text match or the RSS channel
            # title that can just override it) ever includes a state --
            # fill one in via the shared jurisdiction_enrich module once
            # whichever of the two has won, reusing the same page_text
            # _extract_metadata() already built (visible text + meta
            # description, since a real address has been found living in
            # only one or the other on different real pages).
            metadata["jurisdiction"] = jurisdiction_enrich.enrich_jurisdiction_text(
                metadata["jurisdiction"],
                netloc=urlparse(final_url).netloc,
                page_text=metadata["page_text"],
                placeholder="Unknown Jurisdiction",
            )
            # The RSS item's structured <gran:pubDateParts> is the feed's
            # own record of when THIS clip's meeting happened -- it beats
            # a date that was only ever guessed out of body text (see
            # _extract_metadata()'s date_source and the Tulsa case in
            # _parse_date_string()'s docstring), but never overrides the
            # page's own meta/title statement of its date.
            if item_date and (
                not metadata["date"] or metadata.get("date_source") == "body"
            ):
                metadata["date"] = item_date
            if not metadata["date"] and clip_id:
                # Real gap confirmed live 2026-08-10 (Memphis, TN clip
                # 10031, "Parks & Environment"): no date anywhere on the
                # page itself and not in the RSS feed either (an old-
                # enough or otherwise-excluded item), but Granicus's own
                # published Minutes document has the real date right at
                # the top. Tried before the document-link-filename last
                # resort below since this is real structured content, not
                # a filename guess.
                metadata["date"] = await self._fetch_minutes_date(
                    session, final_url, clip_id
                )
            if not metadata["date"]:
                # True last resort, tried only once page text, RSS, and
                # published minutes have all failed -- confirmed real and
                # needed on Alexandria, VA's Granicus pages (clip 6490),
                # thin client-rendered shells with almost no static
                # visible text and no view_id to cross-reference against
                # an RSS feed either.
                metadata["date"] = self._extract_date_from_document_links(soup)
            title_has_body = metadata["title"] and any(
                kw in metadata["title"].lower() for kw in GOVERNING_BODY_KEYWORDS
            )
            body_is_meaningful = channel_body and any(
                kw in channel_body.lower() for kw in GOVERNING_BODY_KEYWORDS
            )
            if body_is_meaningful and not title_has_body and metadata["title"]:
                metadata["title"] = f"{channel_body} — {metadata['title']}"

            video_url, video_format = self._pick_video_url(media_urls)
            if not video_url and clip_id:
                domain = urlparse(final_url).netloc
                video_url, video_format = await self._fetch_video_from_player_page(
                    session, domain, clip_id
                )
            if not video_url:
                # Prefer Granicus's own real, specific explanation when the
                # page has one (confirmed real on every event_id case --
                # see _extract_live_status_message()) over the generic
                # message, which implies a video exists somewhere we
                # merely failed to find.
                video_warnings.append(
                    self._extract_live_status_message(soup)
                    or "No playable video found on this page."
                )

            # No longer .vtt-only: media_type() now classifies a wider set
            # of caption-shaped extensions as "subtitle" (see
            # media_scan.CAPTION_EXTENSIONS) -- .srt is structurally
            # parseable the same way .vtt is (see parse_captions_by_extension),
            # and the rest at least get a best-effort text fallback or a
            # direct link instead of being silently invisible.
            caption_urls = [u for u in media_urls if self._media_type(u) == "subtitle"]

            segments: List[TranscriptSegment] = []
            transcript_language: Optional[str] = None
            alternate_transcripts: List[AlternateTranscript] = []
            if caption_urls:
                fetched = await asyncio.gather(
                    *(self._fetch_caption_file(session, u) for u in caption_urls),
                    return_exceptions=True,
                )

                # Evaluate every successfully-fetched track's *actual content*
                # language rather than trusting the page's srclang label —
                # confirmed via a real Simi Valley meeting (clip 2840) that
                # a track labeled srclang="en" was actually Spanish content.
                candidates = []  # (url, cues, detected_language) -- structured formats only
                text_fallback_candidates = []  # (url, text) -- no real timing available
                unreadable_urls = []  # fetched fine, but format has no extractable content at all
                empty_or_failed_count = 0
                for caption_url, result in zip(caption_urls, fetched):
                    if isinstance(result, Exception):
                        transcript_warnings.append(
                            f"Failed to fetch captions from {caption_url}: {result}"
                        )
                        continue
                    cues, fallback_text = result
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
                        in STRUCTURED_CAPTION_PARSERS
                    ):
                        # A real, fetchable file in a format we DO understand
                        # structurally, but it came back with zero cues --
                        # Granicus's own real placeholder case for .vtt
                        # (confirmed: an 8-byte "WEBVTT\n\n" every meeting
                        # gets whether or not captioning was ever generated),
                        # not an unsupported-format problem.
                        empty_or_failed_count += 1
                    else:
                        # A format with no structured parser and nothing
                        # extractable even as best-effort text (binary
                        # formats like .scc/.stl, or a text-based one that
                        # happened to come back empty) -- surface the link
                        # directly rather than silently dropping it, same
                        # reasoning as the AgendaViewer fallback-link case
                        # below.
                        unreadable_urls.append(caption_url)

                target_match = next(
                    (c for c in candidates if c[2] == TARGET_LANGUAGE), None
                )
                chosen = target_match or (candidates[0] if candidates else None)

                if (
                    not chosen
                    and not text_fallback_candidates
                    and empty_or_failed_count
                ):
                    transcript_warnings.append(
                        "Caption file was blank, so we don't have a transcript for "
                        "this meeting yet — you can request one be generated from "
                        "the audio below."
                    )

                if chosen:
                    _vtt_url, cues, lang = chosen
                    segments = [TranscriptSegment(**cue) for cue in cues]
                    transcript_language = lang
                    if len(segments) == GRANICUS_CUE_CAP:
                        # Granicus's own captions.vtt appears to hard-cap at
                        # exactly 36,000 cues on very long meetings, cutting
                        # off mid-sentence with no warning of its own --
                        # confirmed live on 3 independent real customers
                        # (College Park GA, Coral Gables FL, Marion County
                        # FL), see BACKLOG.md. A real meeting landing on
                        # this exact count by chance is essentially
                        # impossible, so flag it rather than silently
                        # presenting a truncated transcript as complete.
                        # First heuristic, not a full fix -- doesn't catch
                        # a cap at some other round number.
                        #
                        # Substring shared with archive/db/crud.py's own
                        # _GRANICUS_TRUNCATION_MARKER -- added 2026-08-23
                        # so a page stuck at this cap stays eligible for a
                        # real re-transcription attempt (e.g. local Whisper
                        # via scripts/transcribe_backlog_locally.py)
                        # instead of silently counting as "good enough"
                        # forever just because it has *a* transcript.
                        transcript_warnings.append(
                            "This transcript may be cut off — it hit exactly "
                            "36,000 lines, a known limit in Granicus's own "
                            "captioning for very long meetings."
                        )
                    if lang and lang != TARGET_LANGUAGE:
                        transcript_warnings.append(
                            f"These captions appear to be in '{lang}', not '{TARGET_LANGUAGE}' — "
                            "no matching-language track was found for this meeting."
                        )
                    if len(candidates) > 1 and not target_match:
                        other_langs = sorted({c[2] for c in candidates if c[2]})
                        transcript_warnings.append(
                            f"Multiple caption tracks found ({other_langs}); none matched '{TARGET_LANGUAGE}'."
                        )
                    if is_likely_garbled(cues, lang=lang):
                        transcript_warnings.append(
                            "This transcript looks garbled at the source (not a parsing "
                            "bug on our end) — treat it as approximate. You can request "
                            "a transcript from the audio instead."
                        )
                    # Every other real (non-blank) track that was fetched but
                    # not chosen -- carried through with full segments (not
                    # just a language label) so the frontend can offer a
                    # switcher without a second round-trip.
                    alternate_transcripts = [
                        AlternateTranscript(
                            language=lang,
                            segments=[
                                TranscriptSegment(**cue) for cue in candidate_cues
                            ],
                        )
                        for candidate_vtt_url, candidate_cues, lang in candidates
                        if candidate_vtt_url != _vtt_url
                    ]
                elif text_fallback_candidates:
                    # No structured (timed) transcript available anywhere,
                    # but real caption text exists in a format with no
                    # parser here (e.g. SBV/SUB/SMI) -- shown as a single
                    # untimed block rather than discarded. Deep-linking to
                    # the video's playhead via `t=` never depended on
                    # transcript timing (works with zero transcript at
                    # all), so this is still real added value even without
                    # per-line clickability. Never verified against a real
                    # sample from any platform this app supports -- see
                    # BACKLOG.md.
                    fallback_url, fallback_text = text_fallback_candidates[0]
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
                    "No caption/transcript file found on this page."
                )

            # Agenda is fetched independently of whether a real transcript
            # was found -- it's useful navigation context either way, not
            # just a fallback for when there's nothing else. Kept in its
            # own field (never folded into `segments`) so it's never
            # mistaken for real transcript content.
            agenda_items: List[TranscriptSegment] = []
            agenda_link: Optional[str] = None
            if clip_id:
                raw_items, agenda_fallback_url = await self._fetch_agenda_items(
                    session, final_url, clip_id
                )
                if not raw_items:
                    # The player page we already downloaded carries the
                    # clerk's index points too. Read them when
                    # AgendaViewer.php gave none (Napa sends it to a PDF).
                    # agenda_fallback_url still becomes agenda_link below.
                    raw_items = self._extract_index_points(soup, html)
                if raw_items:
                    raw_items.sort(key=lambda item: item[0])
                    for i, (start, item_title) in enumerate(raw_items):
                        end = raw_items[i + 1][0] if i + 1 < len(raw_items) else start
                        agenda_items.append(
                            TranscriptSegment(
                                start=start, end=max(end, start), text=item_title
                            )
                        )
                if agenda_fallback_url:
                    # Kept even when index points above filled agenda_items:
                    # the page then shows both the chapters and the PDF.
                    # No AgendaViewer.php chapter data (e.g. Berkeley/Paradise Valley AZ,
                    # which redirect AgendaViewer.php to their own external site or a
                    # PDF instead of Granicus's native structure) -- still a real,
                    # fetchable agenda, just not one we can parse into clickable
                    # moments. `agenda_link` (not a transcript_warnings sentence --
                    # matches generic_fallback.py's own best-effort agenda link, same
                    # field, same "we think we found an agenda here: <link>" frontend
                    # treatment in player.js/meeting_page.html) so it renders as real
                    # structured content rather than being buried in a warning string.
                    agenda_link = agenda_fallback_url

            return ResolvedMeeting(
                platform=self.platform_name,
                source_url=url,
                # Namespaced by host, not just the bare clip_id -- Granicus
                # is multi-tenant and every customer numbers clips from near
                # 1 independently, so two different cities routinely share
                # the same clip_id. Real bug, confirmed live 2026-08-18: an
                # unnamespaced external_id let _find_existing_page()
                # (archive/db/crud.py) match e.g. "granicus:453" across 3
                # unrelated counties and silently overwrite each other's
                # title/date/jurisdiction on one shared row. See BACKLOG.md.
                external_id=(
                    f"granicus:{urlparse(final_url).netloc}:{clip_id}"
                    if clip_id
                    # "event:" infix keeps this permanently distinct
                    # from a real clip_id-based id above (always a
                    # bare number) -- event_id and clip_id are
                    # separate number spaces on the same tenant (see
                    # _extract_event_id's docstring), so this must
                    # never collide with or be mistaken for a real
                    # archived clip's external_id.
                    else (
                        f"granicus:{urlparse(final_url).netloc}:event:{event_id}"
                        if event_id
                        else None
                    )
                ),
                transcript_language=transcript_language,
                title=metadata["title"],
                date=metadata["date"],
                jurisdiction=metadata["jurisdiction"],
                # The RSS channel title's second half ("{Jurisdiction}:
                # {Body} (Videos Feed)") IS the governing body, when it
                # names one -- same keyword gate the title-prefixing
                # above already uses, so "New View"-style channel labels
                # never land here. Feeds the Archive's meeting_body
                # column, which classification (County / City / School
                # district & agency) reads with the jurisdiction string
                # as its fallback.
                meeting_body=(channel_body if body_is_meaningful else None),
                video_url=video_url,
                video_format=video_format,
                segments=segments,
                agenda_items=agenda_items,
                agenda_link=agenda_link,
                alternate_transcripts=alternate_transcripts,
                video_warnings=video_warnings,
                transcript_warnings=transcript_warnings,
            )

    @staticmethod
    async def _fetch_caption_file(session: aiohttp.ClientSession, caption_url: str):
        """Returns (cues, fallback_text) via parse_captions_by_extension --
        (None, None) on a fetch failure or a genuinely unparseable format."""
        async with session.get(
            caption_url, timeout=aiohttp.ClientTimeout(total=20)
        ) as response:
            if response.status != 200:
                return None, None
            raw = await response.read()
        content = decode_vtt_bytes(raw)
        return parse_captions_by_extension(caption_url, content)

    @staticmethod
    async def _fetch_agenda_html(
        session: aiohttp.ClientSession, url: str
    ) -> Tuple[int, Optional[str], Optional[str]]:
        """GETs `url` the normal way -- aiohttp's own automatic redirect
        following, unchanged from before -- and returns
        (status, final_url, html). `html` is None when the body isn't
        text-decodable (a real, expected outcome for a raw PDF redirect
        target, not a failure -- see `_fetch_agenda_items`' docstring).

        The one special case: when the redirect *target itself* fails TLS
        verification because it's an S3 virtual-hosted bucket URL with an
        underscore in the bucket name (`_S3_UNDERSCORE_BUCKET_RE`'s comment
        above has the full story), aiohttp's automatic following raises
        `ClientConnectorCertificateError` before any response -- including
        the final redirect Location -- is available to inspect. So on
        exactly that error, this re-fetches `url` once with
        `allow_redirects=False` (safe -- `url` itself isn't the broken
        host) purely to read the `Location` header, rewrites *that* to
        path-style, and retries from there. Every other failure (a
        different host, a different kind of error) just propagates
        unchanged, exactly as a plain `session.get()` would have."""
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=15)
            ) as response:
                return await GranicusAssetFinder._read_agenda_response(response)
        except aiohttp.ClientConnectorCertificateError as e:
            if not _is_broken_s3_underscore_host(e.host):
                raise
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=15), allow_redirects=False
            ) as first_hop:
                location = first_hop.headers.get("Location")
            if not location:
                raise
            retry_url = _s3_path_style(urljoin(url, location))
            async with session.get(
                retry_url, timeout=aiohttp.ClientTimeout(total=15)
            ) as response:
                return await GranicusAssetFinder._read_agenda_response(response)

    @staticmethod
    async def _read_agenda_response(
        response: aiohttp.ClientResponse,
    ) -> Tuple[int, Optional[str], Optional[str]]:
        final_url = str(response.url)
        if response.status != 200:
            return response.status, final_url, None
        try:
            return 200, final_url, await response.text()
        except (UnicodeDecodeError, LookupError):
            return 200, final_url, None

    @staticmethod
    def _unwrap_google_docs_viewer(url: str) -> str:
        """AgendaViewer.php's redirect can land on Google's own
        docs.google.com/gview (or /viewer) -- a viewer for arbitrary
        external URLs, confirmed live on Paradise Valley AZ and (2026-09-04)
        Walnut CA. That endpoint is flaky/semi-deprecated: on Walnut it
        fell through to serving the wrapped file directly instead of a
        preview, and framing that inline (meeting_page.html's
        `agenda-inline-frame`) triggered Chrome's download flow on page
        load instead of an inline render -- an unwanted download with no
        user click involved. Unwrapping back to the real document URL
        (its `url=` query param) sidesteps Google's wrapper entirely: the
        underlying Granicus `DocumentViewer.php` URL is confirmed live to
        serve plain `application/pdf` with no `Content-Disposition:
        attachment`, so it frames inline safely on its own.
        """
        parsed = urlparse(url)
        if parsed.netloc != "docs.google.com" or parsed.path not in (
            "/gview",
            "/viewer",
        ):
            return url
        inner = parse_qs(parsed.query).get("url", [None])[0]
        return inner or url

    @staticmethod
    async def _fetch_agenda_items(
        session: aiohttp.ClientSession, page_url: str, clip_id: str
    ) -> Tuple[List[Tuple[float, str]], Optional[str]]:
        """Best-effort fallback chapter markers for meetings with no usable
        transcript: Granicus's own agenda-index feature (AgendaViewer.php),
        when a customer has it turned on, renders each agenda item as
        `<a name="agenda{id}" onclick="top.SetPlayerPosition('0:{seconds}',
        null)">{title}</a>` -- confirmed live on Simi Valley and San
        Francisco (case/whitespace vary by customer template, matched
        case-insensitively via html.parser's own attribute normalization).

        Returns (items, fallback_url). Not every customer has the native
        structure on: confirmed Berkeley redirects AgendaViewer.php to its
        own external site instead (empty cuepoints too), and Paradise
        Valley AZ redirects it to a Google Docs PDF preview (HTML, still
        text-decodable). Napa (confirmed live 2026-08-11, City Council/
        Housing Authority/Measure G clips) redirects straight to a *raw*
        binary PDF instead -- `response.text()` raises `UnicodeDecodeError`
        on that, which must be caught separately from real request
        failures (bad status/connection error): those still return
        `fallback_url=None` (nothing real to link to), but a 200 response
        that simply isn't decodable as text is exactly the "real,
        fetchable agenda, just not parseable" case this fallback exists
        for, so `final_url` -- captured before the read, since the read
        itself is what can fail -- is still returned as `fallback_url`.

        Note SetPlayerPosition's argument isn't real H:MM:SS -- Granicus's
        own JS does `time.replace(':', '')` and parses the result as an
        integer, so '0:638' means 638 seconds, not 6 minutes 38 seconds.
        """
        domain = urlparse(page_url).netloc
        agenda_url = f"https://{domain}/AgendaViewer.php?clip_id={clip_id}&embedded=1"
        try:
            status, final_url, html = await GranicusAssetFinder._fetch_agenda_html(
                session, agenda_url
            )
        except Exception:
            logger.warning(
                "Granicus agenda fetch failed for %s", agenda_url, exc_info=True
            )
            return [], None
        if status != 200:
            logger.warning(
                "Granicus agenda fetch got HTTP %s for %s", status, agenda_url
            )
            return [], None
        final_url = GranicusAssetFinder._unwrap_google_docs_viewer(final_url)
        if html is None:
            return [], final_url

        soup = BeautifulSoup(html, "html.parser")
        items = []
        for a in soup.find_all("a", attrs={"name": re.compile(r"^agenda\d+$")}):
            match = re.search(r"SetPlayerPosition\('0:(\d+)'", a.get("onclick") or "")
            title = a.get_text(" ", strip=True)
            if match and title:
                items.append((float(match.group(1)), title))

        return items, (None if items else final_url)

    @staticmethod
    def _extract_index_points(
        soup: BeautifulSoup, html: str
    ) -> List[Tuple[float, str]]:
        """The clerk's index points, read off the player page itself.

        Granicus's /player/clip/{id} page lists each index point as
        `<div class="index-point" time="{seconds}" data-id="{meta_id}">
        {title}</div>` (real fixtures: Tulsa 7694, Mission Viejo 2515,
        Albemarle 1452, Hercules 1306). These are the same points that
        `?meta_id=` and `&entrytime=` links jump to. `_fetch_agenda_items`
        only reads AgendaViewer.php, which some tenants send to a PDF
        instead (Napa, 2026-08-11), so their index points were dropped
        even though this page already had them.

        `time` here is plain seconds. The page's own flowplayer
        `cuepoints: [...]` list names each point's type; the player's JS
        treats type "Document" as a slide, not an agenda item, so an id
        that list marks as anything other than "Agenda" is skipped. An id
        missing from that list is kept.
        """
        types: Dict[str, str] = {}
        for match in re.finditer(
            r'\{[^{}]*"type"\s*:\s*"([^"]+)"[^{}]*"id"\s*:\s*"(\d+)"[^{}]*\}', html
        ):
            types[match.group(2)] = match.group(1)

        items: List[Tuple[float, str]] = []
        for div in soup.select("div.index-point"):
            raw_time = (div.get("time") or "").strip()
            title = " ".join(div.get_text(" ", strip=True).split())
            if not raw_time or not title:
                continue
            try:
                start = float(raw_time)
            except ValueError:
                continue
            point_type = types.get((div.get("data-id") or "").strip())
            if point_type and point_type != "Agenda":
                continue
            items.append((start, title))
        return items

    @staticmethod
    async def _fetch_minutes_date(
        session: aiohttp.ClientSession, page_url: str, clip_id: str
    ) -> Optional[str]:
        """Granicus's own Minutes-viewer feature (MinutesViewer.php), when a
        customer has published minutes for this specific meeting, is a
        real, plain HTTP-fetchable page (no headless browser needed --
        unlike the player page's own "Minutes" tab, which loads this same
        content into an iframe via JS the user has to click, confirmed
        live 2026-08-10) with the real meeting date right at the top.
        Confirmed on a real Memphis, TN clip (10031, "Parks & Environment")
        that had no date-shaped text anywhere else at all: MinutesViewer.
        php's own text opens with "MINUTES / COUNCIL COMMITTEE MEETING /
        CITY OF MEMPHIS / July 23, 2024".

        Requires both clip_id and view_id (unlike AgendaViewer.php, which
        only needs clip_id) -- matches the query string Granicus's own
        player page uses to embed this content.

        `allow_redirects=False` deliberately -- confirmed live on a
        second real Memphis clip (9789) with no published minutes: this
        endpoint 302-redirects to a raw scanned PDF (binary content, not
        real HTML text) rather than 404ing. Treating a redirect the same
        as any other failure (no minutes available) avoids ever handing
        binary PDF bytes to BeautifulSoup.
        """
        query = parse_qs(urlparse(page_url).query)
        view_id = query.get("view_id", [None])[0]
        if not view_id:
            return None
        domain = urlparse(page_url).netloc
        minutes_url = f"https://{domain}/MinutesViewer.php?clip_id={clip_id}&view_id={view_id}&embedded=1"
        try:
            async with session.get(
                minutes_url,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "Granicus minutes fetch got HTTP %s for %s",
                        response.status,
                        minutes_url,
                    )
                    return None
                html = await response.text()
        except Exception:
            logger.warning(
                "Granicus minutes fetch failed for %s", minutes_url, exc_info=True
            )
            return None

        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)[:1000]
        text = _PREVIOUS_MEETING_DATE_RE.sub("", text)
        return GranicusAssetFinder._parse_date_string(text)

    @staticmethod
    async def _date_from_known_views(
        session: aiohttp.ClientSession, url: str, clip_id: Optional[str]
    ) -> Optional[str]:
        """The clip's date from the host's stored views (`granicus_views.csv`)
        when the link itself names no view_id (WO-2066). On 2026-12-28, 151 of
        444 Archive links without a view_id had no date, against 85 of 1,958
        with one.

        Only the date is used, never the feed's jurisdiction or body: a clip
        number is unique on its host, so a matched item is this meeting, but
        its view may belong to several bodies. One request per stored view,
        at most `_MAX_KNOWN_VIEWS_FOR_DATE`, stopping at the first match.
        """
        parsed = urlparse(url)
        if not clip_id or parse_qs(parsed.query).get("view_id"):
            return None
        views = known_granicus_views_for(parsed.netloc)
        for view_id, _title in views[:_MAX_KNOWN_VIEWS_FOR_DATE]:
            _, _, item_date = await GranicusAssetFinder._fetch_channel_info(
                session,
                f"https://{parsed.netloc}/player/clip/{clip_id}?view_id={view_id}",
                clip_id,
            )
            if item_date:
                return item_date
        return None

    @staticmethod
    async def _fetch_channel_info(
        session: aiohttp.ClientSession, url: str, clip_id: Optional[str]
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Fetch the Granicus RSS feed for this page's view_id and pull:
        (1) the channel-level title, which reliably follows "{Jurisdiction}:
        {Body} (Videos Feed)" -- e.g. "City of San Diego: City Council
        Meetings (Videos Feed)". Confirmed across 6 real cities (2026-08-06).
        Unlike each meeting's own item-level title (which can be as
        unhelpful as "Tuesday Agenda Revised Added S500-S511" -- the literal
        title San Diego staff gave one real meeting), the channel title is
        constant per view_id and doesn't depend on how well that specific
        meeting was labeled.
        (2) this specific meeting's date, by matching clip_id against the
        feed's <item> entries and reading <gran:pubDateParts yr= mo= day=>
        -- confirmed via a real San Francisco Board of Supervisors meeting
        (clip_id=52945) where the page itself has no parseable date
        anywhere (title "Board of Supervisors - Regular Meeting", no
        article:published_time meta) but the RSS item has an exact
        structured date. Falls back to parsing the item's free-text
        <pubDate> if pubDateParts is missing.
        Returns (None, None, None) if there's no view_id, the feed is
        unreachable, or nothing matches -- callers must treat every part of
        this as a best-effort enhancement, not a guaranteed source.
        """
        query = parse_qs(urlparse(url).query)
        view_id = query.get("view_id", [None])[0]
        if not view_id:
            return None, None, None

        domain = urlparse(url).netloc
        rss_url = f"https://{domain}/ViewPublisherRSS.php?view_id={view_id}&mode=video"
        try:
            async with session.get(
                rss_url, timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "Granicus RSS fetch got HTTP %s for %s",
                        response.status,
                        rss_url,
                    )
                    return None, None, None
                xml = await response.text()
        except Exception:
            logger.warning("Granicus RSS fetch failed for %s", rss_url, exc_info=True)
            return None, None, None

        jurisdiction = body = None
        title_match = re.search(r"<title>([^<]+)</title>", xml)
        if title_match:
            parts = title_match.group(1).strip().split(":", 1)
            if len(parts) == 2:
                jurisdiction = parts[0].strip() or None
                # Real bug found 2026-08-29 auditing archived pages missing
                # a jurisdiction: this override trusts the RSS channel
                # title's own text with no validation at all, unlike every
                # other tier above it -- confirmed live on
                # lcd.granicus.com's own real feed, whose <title> is
                # literally "lcd.granicus.com: Oregon LCD View (Videos
                # Feed)" (a misconfigured customer echoing their own
                # hostname instead of a real jurisdiction name), which
                # flowed straight through as the stored jurisdiction. A
                # domain-shaped string (has a dot, no spaces -- a real
                # "City of X"/"X County" name always has a space) is never
                # a real jurisdiction, so this declines rather than
                # trusting it -- same "decline instead of guessing"
                # posture used everywhere else in this module, just
                # applied to this one tier that never had it.
                if jurisdiction and "." in jurisdiction and " " not in jurisdiction:
                    jurisdiction = None
                body = re.sub(r"\s*\(.*?Feed\)\s*$", "", parts[1]).strip() or None

        item_date = None
        if clip_id:
            # The RSS <link> HTML-entity-encodes its query string ("&amp;
            # clip_id=..."), so match on "clip_id=" directly rather than
            # requiring a raw "?"/"&" separator before it.
            item_match = re.search(
                rf"<item>(?:(?!</item>).)*?clip_id={re.escape(clip_id)}\b(?:(?!</item>).)*?</item>",
                xml,
                re.DOTALL,
            )
            if item_match:
                item_xml = item_match.group(0)
                parts_tag = re.search(r"<gran:pubDateParts\b[^>]*/?>", item_xml)
                if parts_tag:
                    tag = parts_tag.group(0)
                    yr = re.search(r"yr=['\"](\d{4})['\"]", tag)
                    mo = re.search(r"mo=['\"](\d{1,2})['\"]", tag)
                    day = re.search(r"day=['\"](\d{1,2})['\"]", tag)
                    if yr and mo and day:
                        item_date = f"{int(yr.group(1)):04d}-{int(mo.group(1)):02d}-{int(day.group(1)):02d}"
                if not item_date:
                    pubdate_match = re.search(r"<pubDate>([^<]+)</pubDate>", item_xml)
                    if pubdate_match:
                        item_date = GranicusAssetFinder._parse_date_string(
                            pubdate_match.group(1)
                        )
                # WO-2066: the date the government typed in the item's own
                # title beats the feed's publish date, which can be days off
                # (seen on Suisun City CA's feed, 2026-12-28).
                item_title = _RSS_ITEM_TITLE_RE.search(item_xml)
                if item_title:
                    item_date = (
                        title_date(
                            _html.unescape(
                                item_title.group(1) or item_title.group(2) or ""
                            ),
                            near=item_date,
                        )
                        or item_date
                    )

        return jurisdiction, body, item_date


_RSS_ITEM_RE = re.compile(r"<item>(?:(?!</item>).)*?</item>", re.DOTALL)
_RSS_ITEM_TITLE_RE = re.compile(
    r"<title>\s*(?:<!\[CDATA\[(.*?)\]\]>|([^<]*))\s*</title>", re.DOTALL
)
_RSS_ITEM_CLIP_ID_RE = re.compile(r"clip_id=(\d+)")


async def list_recent_video_meetings(
    url: str, *, limit: int = 15
) -> List[Dict[str, Optional[str]]]:
    """WO-333: the minimal "list what's on this tenant" step for Granicus,
    same idea as WO-306/308's TelVue/ChampDS listing helpers. Confirmed
    live 2026-09-13 on Prince William County, VA (`pwcgov.granicus.com`,
    view_id=23): `find_platform_link()` on a government's own page
    sometimes surfaces the AGENDA-mode RSS feed
    (`ViewPublisherRSS.php?view_id=X&mode=agendas`), whose `<link>`
    entries are `AgendaViewer.php?...` pages -- these carry no video at
    all even when a clip_id is present, because the agenda feed lists
    every meeting an agenda was posted for, video or not. The VIDEO-mode
    feed (`mode=video`, already used by `_fetch_channel_info()` above for
    single-clip metadata, see `tests/fixtures/granicus/
    pwcva_view23_rss_video.xml`) only lists meetings that actually have a
    video attached, with `<link>` already in the real `MediaPlayer.php?
    view_id=X&clip_id=Y` shape `GranicusAssetFinder.resolve()` expects --
    so this function always uses `mode=video` regardless of what mode the
    input URL's own feed (if it was one) carried, and accepts ANY
    granicus.com URL that carries a `view_id` query param (an
    AgendaViewer/MediaPlayer/ViewPublisher/ViewPublisherRSS link all do).

    Returns up to `limit` items, newest first (the feed's own order --
    confirmed live, not re-sorted here), as
    `{"title", "date", "url"}` dicts ready to feed straight into
    `GranicusAssetFinder.resolve()` via `url`. Returns `[]` if the input
    URL has no `view_id`, or the feed is unreachable/empty -- a
    best-effort listing step, not a guaranteed one, same posture as
    `_fetch_channel_info()` above.
    """
    query = parse_qs(urlparse(url).query)
    view_id = query.get("view_id", [None])[0]
    if not view_id:
        return []
    domain = urlparse(url).netloc
    return await _fetch_rss_items(domain, view_id, "video", limit)


async def _fetch_rss_items(
    domain: str, view_id: str, mode: str, limit: int
) -> List[Dict[str, Optional[str]]]:
    rss_url = f"https://{domain}/ViewPublisherRSS.php?view_id={view_id}&mode={mode}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                rss_url, timeout=aiohttp.ClientTimeout(total=15)
            ) as response:
                if response.status != 200:
                    return []
                xml = await read_capped_text(response)
    except Exception:
        logger.warning(
            "Granicus %s-RSS fetch failed for %s", mode, rss_url, exc_info=True
        )
        return []
    return _parse_rss_items(xml, domain, view_id, limit)


def _parse_rss_items(
    xml: str, domain: str, view_id: str, limit: int
) -> List[Dict[str, Optional[str]]]:
    items: List[Dict[str, Optional[str]]] = []
    for item_xml in _RSS_ITEM_RE.findall(xml)[:limit]:
        clip_match = _RSS_ITEM_CLIP_ID_RE.search(item_xml)
        if not clip_match:
            # An item with no clip_id in its <link> has no video attached
            # (same "video feed only lists real video" property the module
            # docstring above describes) -- not a real video candidate.
            continue
        clip_id = clip_match.group(1)
        title_match = _RSS_ITEM_TITLE_RE.search(item_xml)
        title = ""
        if title_match:
            raw_title = title_match.group(1)
            if raw_title is None:
                raw_title = _html.unescape(title_match.group(2) or "")
            title = raw_title.strip()
        date = None
        parts_tag = re.search(r"<gran:pubDateParts\b[^>]*/?>", item_xml)
        if parts_tag:
            tag = parts_tag.group(0)
            yr = re.search(r"yr=['\"](\d{4})['\"]", tag)
            mo = re.search(r"mo=['\"](\d{1,2})['\"]", tag)
            day = re.search(r"day=['\"](\d{1,2})['\"]", tag)
            if yr and mo and day:
                date = f"{int(yr.group(1)):04d}-{int(mo.group(1)):02d}-{int(day.group(1)):02d}"
        items.append(
            {
                "title": title,
                "date": date,
                "url": f"https://{domain}/MediaPlayer.php?view_id={view_id}&clip_id={clip_id}",
            }
        )
    return items


_HUB_PATH_RE = re.compile(r"/ViewPublisher(?:RSS)?\.php$", re.IGNORECASE)
_HUB_LISTING_MAX = 15
_HUB_CACHE_TTL_SECONDS = 5 * 60
# rss_url-keyed (monotonic expiry, items). Only successful non-empty
# listings are stored, so a transient failure is never remembered.
_hub_cache: Dict[str, Tuple[float, List[Dict[str, Optional[str]]]]] = {}


def _is_view_publisher_hub(url: str) -> bool:
    """True for a Granicus hub address: ViewPublisher.php or
    ViewPublisherRSS.php with a view_id and no clip_id/event_id/meta_id
    (any `mode=` allowed)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if not _HUB_PATH_RE.search(parsed.path or ""):
        return False
    query = {k.lower() for k in parse_qs(parsed.query)}
    if "view_id" not in query:
        return False
    return not (query & {"clip_id", "event_id", "meta_id"})


async def list_hub_meetings(
    url: str, *, limit: int = _HUB_LISTING_MAX
) -> List[Dict[str, Optional[str]]]:
    """Newest meetings with a clip for a hub address: tries mode=video, then
    mode=podcast if video yielded nothing (at most 2 requests). Cached
    in-process for a few minutes. Returns [] when nothing is listed."""
    query = parse_qs(urlparse(url).query)
    view_id = next((v[0] for k, v in query.items() if k.lower() == "view_id"), None)
    if not view_id:
        return []
    domain = urlparse(url).netloc
    key = f"https://{domain}/ViewPublisherRSS.php?view_id={view_id}"
    now = time.monotonic()
    hit = _hub_cache.get(key)
    if hit and hit[0] > now:
        return list(hit[1][:limit])
    for mode in ("video", "podcast"):
        items = await _fetch_rss_items(domain, view_id, mode, limit)
        if items:
            _hub_cache[key] = (now + _HUB_CACHE_TTL_SECONDS, items)
            return list(items)
    return []


def stored_view_urls_for_bare_host(url: str) -> List[str]:
    """WO-1965: for a bare tenant address (`https://host/`, or
    `ViewPublisher(RSS).php` with no `view_id`), the stored
    `ViewPublisher.php?view_id=N` hub for each of that host's rows in
    `granicus_views.csv`. [] for any other address or an unknown host."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return []
    path = parsed.path or "/"
    if path != "/" and not _HUB_PATH_RE.search(path):
        return []
    query = {k.lower() for k in parse_qs(parsed.query)}
    if query & {"view_id", "clip_id", "event_id", "meta_id"}:
        return []
    host = _normalize_granicus_host(parsed.netloc)
    return [
        f"https://{host}/ViewPublisher.php?view_id={view_id}"
        for view_id, _ in known_granicus_views_for(host)
    ]


async def list_stored_view_meetings(
    hub_urls: List[str], *, limit: int = _HUB_LISTING_MAX
) -> List[Dict[str, Optional[str]]]:
    """Newest meetings across a host's stored views: newest first, one row
    per meeting address, at most `limit`."""
    seen = set()
    merged: List[Dict[str, Optional[str]]] = []
    for hub_url in hub_urls:
        for item in await list_hub_meetings(hub_url, limit=limit):
            if item["url"] not in seen:
                seen.add(item["url"])
                merged.append(item)
    if len(hub_urls) > 1:
        merged.sort(key=lambda item: item.get("date") or "", reverse=True)
    return merged[:limit]

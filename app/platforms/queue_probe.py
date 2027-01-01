"""Learn a queued video's duration/date/size cheaply, without downloading
it, and refuse a dead link -- so a tier-3 queue can be filtered *before*
a URL becomes a real Archive page (see BACKLOG_DONE.md's WO-143
investigation for the full per-platform measurement this was built from,
and BACKLOG.md's matching entry for the decision to build it).

Lives beside media_probe.py (not inside it -- WO-144 is deliberately not
a refactor of that module) so both the feed scripts
(scripts/feed_tier3_auto_transcription.py,
scripts/feed_granicus_auto_transcription.py) and
scripts/probe_tier3_queue.py can import one shared definition, the same
"one definition, not one per caller" reasoning CLAUDE.md already gives
for media_probe.probe_duration_and_chunk_plan().

Five real recipes, one per platform shape (WO-143's own measurements):

* **YouTube** -- `yt_dlp.YoutubeDL(skip_download=True).extract_info(...)`,
  with yt-dlp's default clients (WO-1991). Metadata only -- this never calls `_pick_caption_track()`, so no
  caption track is ever fetched here. A "live event will begin" error and
  a removed/private/terminated video both come back as the same yt-dlp
  exception and both still count as `reject-dead` here -- a queue probe
  just needs to know "not usable right now" either way, unlike
  youtube.py's own resolve_video_id(), which must raise a different,
  classified error to decide whether a caller should ever retry. WO-167
  (2026-09-10) does tag the `reason` column with that same classification
  (`youtube.py`'s `classify_unavailability()`) so a human reading the
  sidecar CSV can still tell them apart without changing the verdict.
* **HLS** (`.m3u8` -- Granicus, Swagit, Cablecast) -- one GET on the
  master playlist, one GET on the variant it names, `#EXTINF` summed.
  Confirmed live (WO-143): the master alone always reports zero segments.
  A playlist that lists segments itself (some Castus videos) is summed
  directly, with no second GET.
* **Direct file** (`.mp4`/`.mov` -- CivicClerk) -- one HEAD for
  `Content-Length`/`Last-Modified`, plus the existing
  `media_probe.probe_duration()` (ffprobe).
* **Vimeo** -- the adapter's own public oEmbed call
  (`vimeo.com/api/oembed.json`), reused via `VimeoAssetFinder._fetch_oembed()`
  rather than a second implementation of the same request. No size signal
  exists on Vimeo at all (the real media file 403s to a non-browser
  client -- see vimeo.py's own module docstring), so `size_bytes` stays
  None here, not a guess.
* **TelVue** -- the page's own embedded `Player.setupData` JSON, read via
  `TelvueAssetFinder._extract_playlist_entry()` (same reasoning as Vimeo
  above: reuse the real parser rather than a second regex that could
  silently drift from it, the exact failure CLAUDE.md's WO-34 roll-up-
  caption note warns about for a *different* per-platform parsing task).
  `duration == 0`, or a `livestream.telvue.com` stream host, means a live
  placeholder rather than an archived recording (WO-143 hit this on both
  real TelVue samples probed) -- `reject-dead`, not a real zero-length
  meeting.

Duration is the primary signal on every platform above; size is filled in
only where a platform hands it over for free (CivicClerk's real
Content-Length, YouTube's occasional `filesize`) and is never used as a
parallel accept/reject check of its own -- WO-143 found no case where it
needed to be.
"""

import asyncio
import csv
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import NamedTuple, Optional
from urllib.parse import urljoin, urlparse

import aiohttp
import yt_dlp

from ..utils.gov_registry.registry import match_shape_problem
from ..utils.gov_registry.resolver import (
    _matched_multi_gov_pin_row,
    _tenant_host,
    is_customer_fallback_pin,
    trusts_shared_tenant_name,
)
from . import media_probe
from .base import (
    CalendarPageError,
    UnsupportedPlatformError,
    detect_platform,
    get_finder,
    is_multi_gov_host,
)
from .champds import vod2_stream_for_download_url
from .direct_file import (
    DRIVE_NOT_FOUND_WARNING,
    drive_download_form_url,
    drive_page_title,
    follow_with_cookies,
    is_asf_direct_media_url,
    is_civicplus_file_library_url,
    is_drive_file_url,
    is_dropbox_url,
    is_laserfiche_url,
    is_sharepoint_share_url,
)
from .lanes import BARE_VIDEO_LINK_PLATFORMS  # noqa: F401 -- re-exported
from .suiteone import SuiteOneAssetFinder
from .telvue import TelvueAssetFinder
from .viebit import ViebitAssetFinder
from .vimeo import VimeoAssetFinder, parse_vimeo_video
from .wistia import (
    WistiaAssetFinder,
    _date_from_title as _wistia_date_from_title,
    _date_from_unix as _wistia_date_from_unix,
    parse_wistia_account_url,
)
from .youtube import YouTubeAssetFinder, classify_unavailability

logger = logging.getLogger("rtr_deeplink.queue_probe")

# Same real desktop UA media_probe.py already uses for ffmpeg/ffprobe's
# `-headers` (see that module's own docstring on why a bare request to a
# CDN like archive-stream.granicus.com can 403 a naive client) -- reused
# here, not duplicated as a second literal, so the two stay in sync.
_POLITE_UA = media_probe._DESKTOP_USER_AGENT

# Direct-file extensions probed via `_probe_direct_file()` (one HEAD +
# ffprobe) -- `.m4v`/`.mp3` added WO-166 (2026-09-10) alongside the
# `video_format` fallback in `probe_queue_entry()` below: a real Zoom-style
# recording or a bare `.mp3` is probed the exact same way as CivicClerk's
# `.mp4`/`.mov`. `.mp3` is audio-only, still a real queueable tier-3
# candidate -- the worker transcribes audio whether or not a video stream
# exists, same reasoning utah_pmn.py's own module docstring gives for its
# bare-file case. `.m4a` added WO-205 (2026-09-11): Utah PMN's own
# uploaded recordings are `https://www.utah.gov/pmn/files/<id>.m4a`, and
# 277 real queue lines were being rejected "no probe recipe" for that
# extension alone. `.wav` added WO-2083 (2026-12-29): two Drive recordings
# (Howard Lake-Waverly-Winsted, MN) and three more school boards' files
# were refused for want of it.
_DIRECT_FILE_EXTENSIONS = (
    ".mp4",
    ".mov",
    ".m4v",
    ".mp3",
    ".m4a",
    ".wav",
    ".wmv",
    ".asf",
)

# An ASF/WMV file (a Granicus feed's own enclosure, `DownloadFile.php`) is
# measured from its header alone: one Range request for the first 256 KB,
# then the ASF File Properties Object's Play Duration. The whole file is
# never downloaded to probe it.
_ASF_HEADER_BYTES = 256 * 1024
_ASF_PROBE_TIMEOUT_SECONDS = 30
_ASF_PROBE_USER_AGENT = "Mozilla/5.0 (compatible; civic-research-bot)"
_ASF_HEADER_GUID = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")
_ASF_FILE_PROPERTIES_GUID = bytes.fromhex("a1dcab8c47a9cf118ee400c00c205365")


def parse_asf_duration(header: bytes) -> Optional[float]:
    """Seconds of playable media from the start of an ASF/WMV file, or None
    when `header` is not ASF or has no complete File Properties Object.

    ASF Header Object: GUID(16) size(8) object-count(4) reserved(2), then
    sub-objects of GUID(16) size(8) body. File Properties body: File ID(16)
    File Size(8) Creation Date(8) Data Packets(8) Play Duration(8, 100 ns
    units) Send Duration(8) Preroll(8, ms). Duration is Play Duration minus
    Preroll."""
    if len(header) < 30 or header[:16] != _ASF_HEADER_GUID:
        return None
    pos = 30
    while pos + 24 <= len(header):
        guid = header[pos : pos + 16]
        size = int.from_bytes(header[pos + 16 : pos + 24], "little")
        if size < 24:
            return None
        if guid == _ASF_FILE_PROPERTIES_GUID:
            if pos + 24 + 64 > len(header):
                return None
            body = pos + 24
            play = int.from_bytes(header[body + 40 : body + 48], "little")
            preroll = int.from_bytes(header[body + 56 : body + 64], "little")
            seconds = play / 10_000_000 - preroll / 1000
            return seconds if seconds > 0 else None
        pos += size
    return None


# WO-937: two real, confirmed delegated media shapes this dispatch had no
# recipe for at all, even though the underlying file is real and playable
# -- both route to `_probe_direct_file()` below, the same recipe an
# ordinary CivicClerk `.mp4` already uses.
#
# ChampDS's own `DOWNLOAD-MEDIA/.../eventmainmedia/{id}` redirect --
# champds.py's resolve() already sets `video_format="mp4"` for this shape,
# so a caller that passes `video_url=` straight through WITHOUT also
# passing `video_format=` (feed_tier3_auto_transcription.py before this
# WO -- see that script's own fix) silently loses the one signal this
# dispatch needs. Recognizing the URL shape directly here doesn't depend
# on every caller threading video_format through correctly. Confirmed
# live 2026-09-21 against a real ChampDS URL (play.champds.com/DOWNLOAD-
# MEDIA/oakhilltn/eventmainmedia/50): a plain HEAD answers 200 with a real
# Content-Length/Content-Disposition, so no further fallback is needed --
# `_probe_direct_file()`'s existing HEAD path already handles it once
# dispatched here.
_CHAMPDS_DIRECT_MEDIA_MARKER = "/eventmainmedia/"

# A CivicPlus DocumentCenter link with no recognized extension --
# confirmed real via CivicClerk's own `externalVideoUrl` delegation
# (West Lake Hills city TX, `westlakehills.gov/DocumentCenter/View/4765/
# 07152026-ZAPCO-Audio`): civicclerk.py's own video_format check is
# extension-only and never fires for this shape (no `.` in the filename
# at all), so `video_format` stays None and this never reached a probe
# recipe before. Confirmed live 2026-09-21: a HEAD 404s (the same generic
# CivicPlus error page WO-166's own docstring already documents), but the
# existing HEAD-404-then-ranged-GET fallback in `_probe_direct_file()`
# already reads the real file correctly (200, real Content-Length,
# Content-Disposition naming the real filename) -- no new fallback rung
# needed here either, only the dispatch rule.
_CIVICPLUS_DOCUMENT_CENTER_MARKER = "/documentcenter/view/"

# "Prefer meetings over nine minutes" (docs/BREADTH_SWEEP_BRIEF.md) --
# exposed as a field so a caller can rank candidates, never as a
# rejection on its own.
_OVER_NINE_MINUTES_SECONDS = 9 * 60

# Anaheim's real 8.45-hour Granicus meeting (WO-143) is the confirmed
# counterexample to a hard multi-hour ceiling -- so this flags, and still
# accepts, rather than rejecting. Matches media_probe.py's own comment
# against raising MIN_PLAUSIBLE_MEETING_SECONDS's sibling ceiling for the
# same reason.
_FLAG_LONG_SECONDS = 6 * 3600

# WO-170 (2026-09-10): Ryan's rule for picking among several tier-3
# candidates from the same government, once a probe rejects the first
# one -- "check the size of that video file or its duration to ensure
# that it was at least 9 minutes long but not longer than 40 minutes...
# if all the videos were over 40 minutes, then select the shortest
# available video in the list." The lower bound reuses the existing
# "prefer meetings over nine minutes" constant above rather than a
# second literal that could drift from it.
IN_WINDOW_MIN_SECONDS = _OVER_NINE_MINUTES_SECONDS  # 540 (9 minutes)
IN_WINDOW_MAX_SECONDS = 40 * 60  # 2400 (40 minutes)


# The append-only sidecar CSV both scripts/probe_tier3_queue.py (the
# standalone CLI) and scripts/feed_tier3_auto_transcription.py's
# _push_if_has_video() write rows to -- shared here, not defined in
# either script, specifically so neither script has to import the other
# (which would be a real circular import: probe_tier3_queue.py already
# needs feed_tier3_auto_transcription.py's QUEUE_FILE/_parse_queue_line).
DEFAULT_SIDECAR_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "scripts"
    / "tier3_auto_transcription_queue_probe.csv"
)
SIDECAR_CSV_HEADER = [
    "url",
    "platform",
    "probe_method",
    "duration_seconds",
    "date",
    "size_bytes",
    "over_nine_minutes",
    "verdict",
    "reason",
    "probe_seconds",
    "probed_at",
    # WO-156: which code path ran this probe -- "bulk_ingest" for the
    # shared _ingest() gate (scripts/bulk_ingest.py), or the tier-3
    # feed/sweep script names that already wrote rows here before WO-156
    # existed (those keep passing no caller, which lands here as "" --
    # appended at the end, and every existing reader uses csv.DictReader
    # keyed by column name (wo150_finish_tier3.py's _load_probed_urls()),
    # so an old row with no "caller" value just reads back as an empty
    # string, not a missing column).
    "caller",
    # WO-170: see ProbeResult.chosen's own comment. Appended last so
    # WO-156's "caller" column above keeps its position for any reader
    # already keyed on it by name.
    "chosen",
]


@dataclass
class ProbeResult:
    url: str
    platform: Optional[str]
    probe_method: Optional[str]
    duration_seconds: Optional[float]
    date: Optional[str]
    size_bytes: Optional[int]
    verdict: str  # "accept" | "reject-dead" | "reject-short" | "flag-long"
    reason: Optional[str]
    probe_seconds: float
    over_nine_minutes: bool = False
    # WO-170: set by a caller AFTER select_best_probe_result() has picked
    # among several probed candidates for the same government -- True on
    # the one it picked, False (the default) on every rejected sibling
    # and on an ordinary single-candidate probe with nothing to choose
    # among. Recorded in the sidecar CSV so the funnel can show "chose
    # shorter alternative" without a second file.
    chosen: bool = False


def _dead(
    url: str, platform: Optional[str], method: Optional[str], start: float, reason: str
) -> ProbeResult:
    return ProbeResult(
        url=url,
        platform=platform,
        probe_method=method,
        duration_seconds=None,
        date=None,
        size_bytes=None,
        verdict="reject-dead",
        reason=reason,
        probe_seconds=time.monotonic() - start,
        over_nine_minutes=False,
    )


def _finish(
    url: str,
    platform: Optional[str],
    method: Optional[str],
    duration: float,
    date: Optional[str],
    size_bytes: Optional[int],
    start: float,
) -> ProbeResult:
    probe_seconds = time.monotonic() - start
    over_nine = duration > _OVER_NINE_MINUTES_SECONDS
    if duration < media_probe.MIN_PLAUSIBLE_MEETING_SECONDS:
        return ProbeResult(
            url=url,
            platform=platform,
            probe_method=method,
            duration_seconds=duration,
            date=date,
            size_bytes=size_bytes,
            verdict="reject-short",
            reason=(
                f"duration {duration:.1f}s is below the "
                f"{media_probe.MIN_PLAUSIBLE_MEETING_SECONDS}s meeting-plausibility floor"
            ),
            probe_seconds=probe_seconds,
            over_nine_minutes=over_nine,
        )
    if duration > _FLAG_LONG_SECONDS:
        return ProbeResult(
            url=url,
            platform=platform,
            probe_method=method,
            duration_seconds=duration,
            date=date,
            size_bytes=size_bytes,
            verdict="flag-long",
            reason=(
                f"duration {duration / 3600:.2f}h is over the "
                f"{_FLAG_LONG_SECONDS / 3600:.0f}h flag threshold -- still accepted, "
                "a long meeting can be real (Anaheim, BACKLOG_DONE.md's WO-143 entry)"
            ),
            probe_seconds=probe_seconds,
            over_nine_minutes=over_nine,
        )
    return ProbeResult(
        url=url,
        platform=platform,
        probe_method=method,
        duration_seconds=duration,
        date=date,
        size_bytes=size_bytes,
        verdict="accept",
        reason=None,
        probe_seconds=probe_seconds,
        over_nine_minutes=over_nine,
    )


def probe_from_known_duration(
    url: str, platform: Optional[str], duration_seconds: float, date: Optional[str]
) -> ProbeResult:
    """The same length verdict as probe_queue_entry(), for a duration the
    caller's own resolve already read, so the host is not asked twice."""
    return _finish(
        url,
        platform,
        "resolve-metadata",
        float(duration_seconds),
        date,
        None,
        time.monotonic(),
    )


def _aiohttp_headers(
    source_page_url: Optional[str], media_url: Optional[str] = None
) -> dict:
    """User-Agent plus a Referer: the source page's origin, or Drive's own
    address when `media_url` is a Google Drive file (WO-2043, see
    media_probe.DRIVE_REFERER)."""
    headers = {"User-Agent": _POLITE_UA}
    referer = media_probe.referer_for(source_page_url, media_url)
    if referer:
        headers["Referer"] = referer
    return headers


def _date_from_http_date(value: str) -> Optional[str]:
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    return dt.date().isoformat()


# --- YouTube ---------------------------------------------------------------


def _yt_dlp_probe(video_id: str) -> Optional[dict]:
    """Runs in a thread -- yt-dlp is synchronous. Metadata only: this
    never calls youtube.py's `_pick_caption_track()`, so no caption track
    is fetched here, matching this module's own "never the caption
    tracks" rule."""
    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(
            f"https://www.youtube.com/watch?v={video_id}", download=False
        )
        if not info:
            return None
        return {
            "duration": info.get("duration"),
            "upload_date": info.get("upload_date"),
            "release_date": info.get("release_date"),
            # Populated only for the specific low-quality progressive
            # format the android/ios/tv clients return, and only
            # sometimes -- see BACKLOG_DONE.md's WO-143 entry. A real
            # bonus when present, never something to depend on.
            "filesize": info.get("filesize"),
            "filesize_approx": info.get("filesize_approx"),
        }


def _yt_date(info: dict) -> Optional[str]:
    for key in ("upload_date", "release_date"):
        raw = info.get(key)
        if raw and len(raw) == 8 and raw.isdigit():
            return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    return None


async def _probe_youtube(
    url: str, video_url: Optional[str], start: float
) -> ProbeResult:
    video_id = YouTubeAssetFinder.extract_video_id(
        video_url or ""
    ) or YouTubeAssetFinder.extract_video_id(url)
    if not video_id:
        return _dead(
            url,
            "youtube",
            "yt-dlp-metadata",
            start,
            "could not find a YouTube video id in this URL",
        )
    try:
        info = await asyncio.to_thread(_yt_dlp_probe, video_id)
    except yt_dlp.utils.YoutubeDLError as e:
        # A scheduled-but-not-yet-live event ("This live event will begin
        # in...") and a genuinely removed/private/terminated video raise
        # the same exception family here -- both are "not usable right
        # now" for a queue probe, so both still become reject-dead. WO-167
        # (2026-09-10) added the classified-reason prefix below (reusing
        # youtube.py's own classify_unavailability(), the same one
        # resolve_video_id()/check_permanent_failure() use, so this can
        # never drift into a second, silently-different signature list)
        # purely so a human or script reading this sidecar CSV's `reason`
        # column can tell "not yet started" apart from "gone" at a glance,
        # without parsing yt-dlp's own free-text message -- the verdict
        # itself is unchanged, still reject-dead either way. See this
        # module's own docstring.
        reason_kind = classify_unavailability(str(e))
        prefix = f"{reason_kind}: " if reason_kind else ""
        return _dead(
            url,
            "youtube",
            "yt-dlp-metadata",
            start,
            f"yt-dlp: {prefix}{str(e)[:200]}",
        )

    if not info or info.get("duration") is None:
        return _dead(
            url,
            "youtube",
            "yt-dlp-metadata",
            start,
            "yt-dlp returned no usable metadata (no duration)",
        )

    size = info.get("filesize") or info.get("filesize_approx")
    return _finish(
        url,
        "youtube",
        "yt-dlp-metadata",
        float(info["duration"]),
        _yt_date(info),
        int(size) if size else None,
        start,
    )


# --- Vimeo -------------------------------------------------------------


async def _probe_vimeo(url: str, video_url: Optional[str], start: float) -> ProbeResult:
    parsed = parse_vimeo_video(video_url or "") or parse_vimeo_video(url)
    if not parsed:
        return _dead(
            url, "vimeo", "vimeo-oembed", start, "could not parse a Vimeo video id"
        )
    video_id, privacy_hash = parsed

    oembed = await VimeoAssetFinder._fetch_oembed(video_id, privacy_hash)
    if not oembed:
        return _dead(
            url,
            "vimeo",
            "vimeo-oembed",
            start,
            "Vimeo oEmbed returned nothing -- likely a dead, private, or removed video",
        )

    duration = oembed.get("duration")
    if duration is None:
        return _dead(
            url, "vimeo", "vimeo-oembed", start, "Vimeo oEmbed carried no duration"
        )

    # Vimeo's own "2026-07-22 10:01:23" -- same shape vimeo.py's own
    # _upload_date() reads, reused here as a regex rather than a second
    # implementation to drift from.
    raw_upload = oembed.get("upload_date") or ""
    date = raw_upload[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", raw_upload) else None

    # No size signal exists on Vimeo at all -- see this module's own
    # docstring and vimeo.py's -- so size_bytes is left blank, not guessed.
    return _finish(url, "vimeo", "vimeo-oembed", float(duration), date, None, start)


# --- TelVue --------------------------------------------------------------


async def _probe_telvue(
    url: str, video_url: Optional[str], source_page_url: Optional[str], start: float
) -> ProbeResult:
    page_url = source_page_url or url
    method = "telvue-page-json"
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": _POLITE_UA}) as session:
            async with session.get(
                page_url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=30)
            ) as response:
                if response.status >= 400:
                    return _dead(
                        url,
                        "telvue",
                        method,
                        start,
                        f"TelVue page returned HTTP {response.status}",
                    )
                html = await response.text(errors="replace")
    except asyncio.TimeoutError:
        return _dead(url, "telvue", method, start, "TelVue page fetch timed out")
    except aiohttp.ClientError as e:
        return _dead(url, "telvue", method, start, f"TelVue page fetch failed: {e}")

    entry = TelvueAssetFinder._extract_playlist_entry(html)
    if not entry:
        return _dead(
            url,
            "telvue",
            method,
            start,
            "no Player.setupData playlist found on the TelVue page",
        )

    duration = entry.get("duration")
    file_url = entry.get("file") or video_url or ""
    host = urlparse(file_url).netloc.lower()

    if not duration or float(duration) <= 0:
        return _dead(
            url,
            "telvue",
            method,
            start,
            "TelVue duration is 0 -- a live placeholder, not an archived recording",
        )
    if "livestream.telvue.com" in host:
        return _dead(
            url,
            "telvue",
            method,
            start,
            "TelVue stream host is livestream.telvue.com -- a live placeholder, "
            "not an archived recording",
        )

    return _finish(url, "telvue", method, float(duration), None, None, start)


# --- SuiteOne Media ----------------------------------------------------


async def _probe_suiteone(
    url: str, page_url: str, source_page_url: Optional[str], start: float
) -> ProbeResult:
    """WO-285, 2026-09-12: `queue_probe.py` had no SuiteOne recipe at
    all, so every CivicClerk-delegated SuiteOne line (`.../web/
    Player.aspx?id=...`) was `no probe recipe for this media shape` --
    confirmed live, all 16 of Vineyard, UT's real CivicClerk lines
    (BACKLOG.md's matching entry). `SuiteOneAssetFinder` already knows
    how to turn this page into the real direct-file S3 mp4 URL (and
    duration is unknown from the page itself); reuse its `resolve()` for
    that, then hand the result to the same direct-file/ffprobe recipe
    the CivicClerk `.mp4` case already uses.

    `suiteone.py`'s `resolve()` can still raise a raw `ValueError` for a
    URL shape it can't parse at all (a separate, narrower BACKLOG.md
    entry than the one this function closes) -- caught here as
    `reject-dead` with the reason, exactly per that entry's own
    constraint, rather than letting it abort the whole probe run."""
    method = "suiteone-resolve"
    try:
        result = await SuiteOneAssetFinder().resolve(page_url)
    except Exception as e:
        return _dead(url, "suiteone", method, start, f"SuiteOne resolve raised: {e}")

    if not result.video_url:
        return _dead(
            url,
            "suiteone",
            method,
            start,
            "SuiteOne resolve found no playable video (likely a "
            "not-yet-recorded event -- var src='' on the page)",
        )

    return await _probe_direct_file(
        url, "suiteone", result.video_url, source_page_url or page_url, start
    )


# --- Wistia ----------------------------------------------------------


async def _probe_wistia(
    url: str, external_id: Optional[str], start: float
) -> ProbeResult:
    """Reads Wistia's own media JSON directly (`fast.wistia.com/embed/
    medias/{id}.json`) rather than HEAD+ffprobe-ing the real public MP4 --
    the JSON already carries a real `duration` for free (see wistia.py's
    own docstring), and it's the same request that also catches a dead/
    pruned id (`{"error": true}`, a real HTTP 200 -- confirmed live on
    several 2019/2021 RegionalWebTV archive links) before anything more
    expensive runs.

    `external_id` (`"wistia:{hashedId}"`, `ResolvedMeeting.external_id`)
    is how the hashedId reaches here when a fresh resolve just ran --
    `wistia.py`'s own `video_url` is a direct asset-delivery URL (an
    opaque content hash, `embed-ssl.wistia.com/deliveries/{hash}.bin`,
    confirmed live to carry no hashedId of its own), so unlike Vimeo's
    `video_url` (which IS the id-bearing embed URL, see `_probe_vimeo`
    above), Wistia can't recover the hashedId from `video_url` alone.
    When no fresh resolve ran (a caller passing a pre-known `video_url`
    directly), fall back to parsing `url` itself as a direct Wistia
    media URL."""
    method = "wistia-media-json"
    hashed_id = None
    if external_id and external_id.startswith("wistia:"):
        hashed_id = external_id.split(":", 1)[1]
    if not hashed_id:
        parsed = parse_wistia_account_url(url)
        if parsed and parsed[0] == "media":
            hashed_id = parsed[1]
    if not hashed_id:
        return _dead(
            url, "wistia", method, start, "could not find a Wistia media id to probe"
        )

    payload = await WistiaAssetFinder._fetch_media_json(hashed_id)
    if not payload or payload.get("error"):
        return _dead(
            url,
            "wistia",
            method,
            start,
            "Wistia media JSON reported this id as dead/pruned",
        )

    media = payload.get("media") or {}
    duration = media.get("duration")
    if not duration:
        return _dead(
            url, "wistia", method, start, "Wistia media JSON carried no duration"
        )

    date = _wistia_date_from_title(media.get("name")) or _wistia_date_from_unix(
        media.get("createdAt")
    )

    size_bytes = None
    for asset in media.get("assets") or []:
        if asset.get("public") and asset.get("size"):
            size_bytes = max(size_bytes or 0, int(asset["size"]))

    return _finish(url, "wistia", method, float(duration), date, size_bytes, start)


# --- Viebit --------------------------------------------------------------


async def _probe_viebit(
    url: str, source_page_url: Optional[str], start: float
) -> ProbeResult:
    """WO-306 (2026-09-12): the one real, confirmed gap this platform has
    had since it was built (2026-08-08) -- `viebit.py`'s own `resolve()`
    always rebuilds `video_url` as the safe-to-iframe `/embed/vod?v={id}`
    page (see that module's docstring), never the raw HLS
    `master.m3u8` its pageConfig JSON also carries, so this function's
    dispatch never sees anything HLS-shaped to hand to `_probe_hls()`
    above -- every Viebit candidate died here as "no probe recipe" even
    when the video is real and playable.

    **No duration recipe exists, and none is being added.** The reason
    is the host's own rule: `vbfast-vod.viebit.com/robots.txt` says
    `User-Agent: *` / `Disallow: /` (checked WO-2009, 2026-12-14), so no
    automated client may fetch the media, headless browser included.
    That is the polite-querying line in CLAUDE.md, not a technical wall
    to work around. (Earlier runs also saw the raw `master.m3u8` 403
    even with a matching Referer/Origin/User-Agent; WO-2009 also found
    the caption track list empty on all 3 pages it tested.) Viebit's own
    `pageConfig` JSON carries no duration field of its own either
    (confirmed against a real sample, Delano, MN). So this probe accepts
    with `duration_seconds=None` (unknown) rather than reject-dead --
    `finish_candidate()`'s `duration = result.duration_seconds or 0.0`
    already treats an unknown duration as "never defer", which is the
    honest answer here: we genuinely don't know, not that it's short.
    The real, available signal instead is `pageConfig.hasAccess` --
    Viebit's own gate for whether this viewer can actually play the
    video -- and a JSON parse failure or an empty `video.src` catches a
    genuinely dead/removed video the same way `_probe_telvue()`'s
    "no playlist found" does.
    """
    method = "viebit-page-config"
    page_url = source_page_url or url
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": _POLITE_UA}) as session:
            async with session.get(
                page_url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=30)
            ) as response:
                if response.status >= 400:
                    return _dead(
                        url,
                        "viebit",
                        method,
                        start,
                        f"Viebit page returned HTTP {response.status}",
                    )
                html = await response.text(errors="replace")
    except asyncio.TimeoutError:
        return _dead(url, "viebit", method, start, "Viebit page fetch timed out")
    except aiohttp.ClientError as e:
        return _dead(url, "viebit", method, start, f"Viebit page fetch failed: {e}")

    config = ViebitAssetFinder._extract_page_config(html)
    if not config:
        return _dead(
            url,
            "viebit",
            method,
            start,
            "no Viebit pageConfig found on this page",
        )
    if config.get("hasAccess") is False:
        return _dead(
            url,
            "viebit",
            method,
            start,
            "Viebit pageConfig reports hasAccess=false -- not publicly playable",
        )
    video = config.get("video") or {}
    if not video.get("src"):
        return _dead(
            url,
            "viebit",
            method,
            start,
            "Viebit pageConfig has no video.src -- nothing to play",
        )

    return ProbeResult(
        url=url,
        platform="viebit",
        probe_method=method,
        duration_seconds=None,
        date=None,
        size_bytes=None,
        verdict="accept",
        reason="duration unknown -- Viebit's raw stream is CDN-gated, no duration recipe exists",
        probe_seconds=time.monotonic() - start,
        over_nine_minutes=False,
    )


# --- HLS (Granicus, Swagit, Cablecast) --------------------------------


async def _get_text(
    session: aiohttp.ClientSession, url: str
) -> tuple[Optional[str], int, str]:
    """(text, status, final_url) -- `final_url` is the address after any
    redirect, which is what a playlist's relative links are relative to.
    status 0 means the request never got an HTTP
    response at all (timeout/connection error), distinct from a real
    4xx/5xx, so callers can report which one happened."""
    try:
        async with session.get(
            url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=20)
        ) as response:
            if response.status >= 400:
                return None, response.status, url
            text = await response.text(errors="replace")
            return text, response.status, str(response.url or url)
    except asyncio.TimeoutError:
        return None, 0, url
    except aiohttp.ClientError:
        return None, 0, url


def _http_dead_reason(what: str, status: int) -> str:
    if status:
        return f"{what} returned HTTP {status}"
    return f"{what} was unreachable (timeout or connection error)"


def _first_variant_url(master_text: str, master_url: str) -> Optional[str]:
    """The first rendition an `#EXT-X-STREAM-INF` master playlist names --
    confirmed live (WO-143) that a master carries zero `#EXTINF` entries;
    the real segment list lives one level down, in the variant playlist
    this points at. None when the playlist names no rendition, which
    includes a playlist that lists its segments itself (some Castus
    videos, WO-2073)."""
    lines = [line.strip() for line in master_text.splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            for candidate in lines[i + 1 :]:
                if candidate and not candidate.startswith("#"):
                    return urljoin(master_url, candidate)
    return None


_EXTINF_PREFIX = "#EXTINF:"


def _sum_extinf(variant_text: str) -> float:
    total = 0.0
    for line in variant_text.splitlines():
        line = line.strip()
        if not line.startswith(_EXTINF_PREFIX):
            continue
        value = line[len(_EXTINF_PREFIX) :].split(",", 1)[0].strip()
        try:
            total += float(value)
        except ValueError:
            continue
    return total


async def _probe_hls(
    url: str,
    platform: Optional[str],
    video_url: str,
    source_page_url: Optional[str],
    start: float,
) -> ProbeResult:
    method = "hls-master+variant"
    headers = _aiohttp_headers(source_page_url)
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            master_text, master_status, master_url = await _get_text(session, video_url)
            if master_text is None:
                return _dead(
                    url,
                    platform,
                    method,
                    start,
                    _http_dead_reason("HLS master playlist", master_status),
                )
            # WO-2077: ChampDS redirects `<token>/master.m3u8` to
            # `<token>/none/master.m3u8`, and the variant is only there.
            variant_url = _first_variant_url(master_text, master_url)
            if variant_url:
                variant_text, variant_status, _ = await _get_text(session, variant_url)
                if variant_text is None:
                    return _dead(
                        url,
                        platform,
                        method,
                        start,
                        _http_dead_reason("HLS variant playlist", variant_status),
                    )
            elif _EXTINF_PREFIX in master_text:
                # Some Castus videos have no master: `out.m3u8` lists the
                # segments itself (WO-2073). `method` stays the same because
                # feed_tier3_auto_transcription.py matches on it.
                variant_text = master_text
            else:
                return _dead(
                    url,
                    platform,
                    method,
                    start,
                    "HLS master playlist named no variant rendition",
                )
    except aiohttp.ClientError as e:
        return _dead(url, platform, method, start, f"HLS fetch failed: {e}")

    duration = _sum_extinf(variant_text)
    if duration <= 0:
        return _dead(
            url,
            platform,
            method,
            start,
            "HLS variant playlist carried zero segments",
        )
    return _finish(url, platform, method, duration, None, None, start)


# --- Direct file (CivicClerk mp4/mov) -----------------------------------


def _size_from_headers(headers) -> Optional[int]:
    """Prefers the real total size out of `Content-Range` (a 206 partial
    response's own `Content-Length` is just the range's size, e.g. "2" for
    a 1-byte range, not the file's real size) -- falls back to
    `Content-Length` directly for a plain 200 (a HEAD response, or a GET
    whose server ignored the Range header entirely and served the whole
    file's real headers -- see `_probe_direct_file()`'s own docstring)."""
    content_range = headers.get("Content-Range")
    if content_range and "/" in content_range:
        total = content_range.rsplit("/", 1)[-1].strip()
        if total.isdigit():
            return int(total)
    content_length = headers.get("Content-Length")
    if content_length and str(content_length).isdigit():
        return int(content_length)
    return None


async def _probe_direct_file(
    url: str,
    platform: Optional[str],
    video_url: str,
    source_page_url: Optional[str],
    start: float,
) -> ProbeResult:
    """One HEAD, falling back to one ranged GET (headers read only --
    `.read()`/`.text()` never called, so no body bytes transfer even when
    the fallback fires) when HEAD fails. Confirmed live 2026-09-10
    (WO-166): a real CivicPlus DocumentCenter link (e.g. Hudson, CO's own
    `/DocumentCenter/View/6698/PC-Recording-09092026`) answers a plain
    HEAD with a genuine 404 (a real `text/html` ASP.NET error page,
    confirmed via a direct `curl -I`) while the SAME URL answers a GET --
    with or without a `Range` header, this server ignores Range entirely
    and always serves the real file's full headers (`Content-Type:
    application/octet-stream`, the real `Content-Length`, `Content-
    Disposition`) with status 200, never 206. Without this fallback, 6 of
    this WO's own 7 confirmed direct-media governments would misprobe as
    `reject-dead` even though `resolve()` correctly found real, playable
    video on every one of them.

    A Laserfiche WebLink URL (WO-937) skips the HEAD step entirely rather
    than falling back to a ranged GET only on a 4xx -- confirmed live on
    three independent real governments (Jefferson County WA/WO-304,
    Deschutes County OR and Ramsey city MN/WO-317) that a HEAD here always
    "succeeds" (302s to a generic `Error.aspx` page that itself answers
    200) while reporting that error page's own tiny `Content-Length`
    (e.g. 1993/845 bytes), never the real file's (22.6M/39.4M/1.7G bytes,
    each confirmed via a real ranged GET) -- so trusting a "successful"
    HEAD here is exactly backwards. See `direct_file.py`'s own
    `is_laserfiche_url()` docstring. `Accept-Encoding: identity` avoids a
    separately-confirmed real server bug on Ramsey's older WebLink 9
    install: it gzip-encodes a small ranged response on its own (aiohttp
    sends `Accept-Encoding: gzip` by default), producing a truncated
    stream -- the same fix `direct_file.py`'s own
    `_laserfiche_classify_media()` already applies.

    A Dropbox link (WO-1051, 2026-09-24) skips HEAD for a different
    reason: it never answers one usably. The `dl=1` link 302s to a
    `*.dl.dropboxusercontent.com` host whose HEAD sends a gzip body after
    the headers, and aiohttp raises "Bad status line" -- which this probe
    used to report as a dead file. Confirmed live on Ingham County, MI's
    `9.22.26-BOC.mp4`: the same ranged GET answers 206 with a real
    `Content-Range: bytes 0-1023/259815205`, and ffprobe reads a real
    3,424-second duration. See `direct_file.py`'s "HEAD refused, or
    unusable" section, which fixed the resolver half of this (WO-1048)."""
    method = "head+ffprobe"
    size_bytes = None
    date = None
    headers = _aiohttp_headers(source_page_url, video_url)
    laserfiche = is_laserfiche_url(video_url)
    skip_head = laserfiche or is_dropbox_url(video_url)
    sharepoint = is_sharepoint_share_url(video_url)
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            if sharepoint:
                # A SharePoint share link needs its guest cookie sent back
                # by hand across the redirects -- see direct_file.py's
                # "SharePoint anonymous share links" section.
                method = "head-with-cookies+ffprobe"
                status, _ct, size_bytes = await follow_with_cookies(video_url)
                response_headers = {}
            elif skip_head:
                method = "ranged-get+ffprobe"
                async with session.get(
                    video_url,
                    allow_redirects=True,
                    headers={"Range": "bytes=0-63", "Accept-Encoding": "identity"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    status = response.status
                    response_headers = response.headers
            else:
                async with session.head(
                    video_url,
                    allow_redirects=True,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    status = response.status
                    response_headers = response.headers

                if status >= 400:
                    method = "ranged-get+ffprobe"
                    async with session.get(
                        video_url,
                        allow_redirects=True,
                        headers={"Range": "bytes=0-0"},
                        timeout=aiohttp.ClientTimeout(total=20),
                    ) as response:
                        status = response.status
                        response_headers = response.headers

            if status >= 400:
                return _dead(
                    url,
                    platform,
                    method,
                    start,
                    f"HEAD/ranged-GET on the media file returned HTTP {status}",
                )
            if not sharepoint:
                size_bytes = _size_from_headers(response_headers)
            last_modified = response_headers.get("Last-Modified")
            if last_modified:
                date = _date_from_http_date(last_modified)
    except asyncio.TimeoutError:
        return _dead(
            url, platform, method, start, "HEAD/ranged-GET on the media file timed out"
        )
    except aiohttp.ClientError as e:
        return _dead(
            url,
            platform,
            method,
            start,
            f"HEAD/ranged-GET on the media file failed: {e}",
        )

    # WO-1052: a ChampDS DOWNLOAD-MEDIA MP4 often keeps its index at the
    # END of the file, and ChampDS's server takes about 1 s per 5 MB of
    # offset to reach it -- 206 s on a real 1 GB file, past ffprobe's
    # 120 s timeout. The same event's VOD2 stream gives the duration in
    # about 2 s, so read it there first; the HEAD above still supplies
    # size and date. Falls through to ffprobe on the MP4 if the stream
    # can't be found or read. See champds.py's WO-1052 note.
    if _CHAMPDS_DIRECT_MEDIA_MARKER in urlparse(video_url).path.lower():
        stream_url = await vod2_stream_for_download_url(video_url)
        if stream_url:
            # The stream checks for ChampDS's own Referer; the MP4's own
            # origin (play.champds.com) gives exactly that, whatever
            # source page the caller passed.
            stream = await _probe_hls(url, platform, stream_url, video_url, start)
            if stream.duration_seconds:
                return _finish(
                    url,
                    platform,
                    "head+champds-vod2",
                    stream.duration_seconds,
                    date,
                    size_bytes,
                    start,
                )
            logger.warning(
                "ChampDS VOD2 stream unreadable for %s (%s); trying the MP4",
                video_url,
                stream.reason,
            )

    drive = is_drive_file_url(video_url)
    drive_first_bytes = ""
    if drive:
        # WO-1993: see _check_drive_media().
        check = await _check_drive_media(video_url, headers)
        if check.not_found:
            return _dead(url, platform, method, start, DRIVE_NOT_FOUND_WARNING)
        if check.probe_url is None:
            return _dead(
                url, platform, method, start, f"{DRIVE_RETRY_MARKER}: {check.refusal}"
            )
        video_url = check.probe_url
        drive_first_bytes = check.first_bytes

    duration = await media_probe.probe_duration(
        video_url, source_page_url=source_page_url or url
    )
    if duration is None or duration <= 0:
        return _dead(
            url,
            platform,
            method,
            start,
            f"{DRIVE_RETRY_MARKER}: {drive_first_bytes} but "
            "ffprobe could not read a duration"
            if drive
            else "ffprobe could not read a duration from the media file"
            + (
                f" ({probe_error})"
                if (probe_error := media_probe.last_probe_error(video_url))
                else ""
            ),
        )

    return _finish(url, platform, method, duration, date, size_bytes, start)


# WO-1993 (2026-12-11): the start of a probe reason meaning "Google Drive
# did not hand over a file it normally serves, try again later" -- never
# "this meeting is dead". feed_tier3_auto_transcription.retry_later_reason()
# keys off it. Measured: on 2026-12-11 the direct drip logged 53 Drive files
# as dead between 06:38 and 11:42 (ffprobe: "Invalid data found"), yet all
# 53 served real media to a ranged GET that afternoon and two re-probed with
# real durations. A missing or deleted file is a real HTTP 404, which the
# HEAD/ranged-GET step above already reports as dead.
DRIVE_RETRY_MARKER = "Google Drive did not serve the file"

_DRIVE_CHECK_BYTES = 4096


class _DriveCheck(NamedTuple):
    """What one look at a Drive file's first bytes found.

    `probe_url`: the URL ffprobe should read, or None when Drive refused
    (then `refusal` says how, in plain words). `first_bytes`: what the
    first request got, for the ffprobe-failure message (WO-2043: it used
    to say "served the file's first bytes" even when that request had
    failed). `not_found`: Drive answered 404, so the file is gone."""

    probe_url: Optional[str]
    refusal: Optional[str] = None
    first_bytes: str = ""
    not_found: bool = False


async def _check_drive_media(video_url: str, headers: dict) -> _DriveCheck:
    """One ranged GET of the first 4 KB, the check BACKLOG.md's WO-352
    entry asked for.

    Drive's virus-scan warning page (a large file without `confirm=t`, or
    one Drive still wants confirmed) carries a "Download anyway" form; its
    URL -- with the per-request `uuid` the form adds -- is probed instead.
    Any other page (a quota or sign-in page) is reported by title and not
    bypassed. An HTTP error or timeout on the first request is not a
    refusal: ffprobe still runs, and its message says what this request
    got. A 404 means the file is gone (WO-2043)."""
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            status, content_type, body = await _drive_first_bytes(session, video_url)
            if status == 404:
                return _DriveCheck(None, not_found=True)
            if body is None:
                return _DriveCheck(
                    video_url,
                    first_bytes=(
                        f"its request for the file's first bytes returned HTTP {status}"
                    ),
                )
            if not _looks_like_html(content_type, body):
                return _DriveCheck(
                    video_url, first_bytes="it served the file's first bytes"
                )
            html = body.decode("utf-8", errors="replace")
            form_url = drive_download_form_url(html)
            if form_url:
                status, content_type, body = await _drive_first_bytes(session, form_url)
                if body is None:
                    return _DriveCheck(
                        None,
                        refusal=(
                            "the 'Download anyway' link on its virus-scan page "
                            f"returned HTTP {status}"
                        ),
                    )
                if not _looks_like_html(content_type, body):
                    return _DriveCheck(
                        form_url, first_bytes="it served the file's first bytes"
                    )
                html = body.decode("utf-8", errors="replace")
            title = drive_page_title(html)
            return _DriveCheck(
                None,
                refusal=f"it served a page ({title or 'no title'!r}) instead of the file",
            )
    except (asyncio.TimeoutError, aiohttp.ClientError):
        return _DriveCheck(
            video_url,
            first_bytes="its request for the file's first bytes got no answer",
        )


async def _drive_first_bytes(
    session: aiohttp.ClientSession, url: str
) -> tuple[int, str, Optional[bytes]]:
    """`(status, content_type, first_bytes)`; `first_bytes` is None for an
    HTTP error status."""
    async with session.get(
        url,
        allow_redirects=True,
        headers={
            "Range": f"bytes=0-{_DRIVE_CHECK_BYTES - 1}",
            "Accept-Encoding": "identity",
        },
        timeout=aiohttp.ClientTimeout(total=20),
    ) as response:
        content_type = response.headers.get("Content-Type", "")
        if response.status >= 400:
            return response.status, content_type, None
        return (
            response.status,
            content_type,
            await response.content.read(_DRIVE_CHECK_BYTES),
        )


def _looks_like_html(content_type: str, body: bytes) -> bool:
    if content_type.lower().startswith("text/html"):
        return True
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


def parse_mp4_duration(header: bytes) -> tuple[bool, Optional[float]]:
    """`(is_mp4, seconds)` from the first bytes of an MP4/MOV file.
    `is_mp4` is True when the data starts with an ftyp box. `seconds` is
    the movie header (moov/mvhd) duration, or None when the moov box is
    not inside `header` (it sits at the end of the file) -- the caller then
    reports the length as unknown instead of reading more."""
    if len(header) < 12 or header[4:8] != b"ftyp":
        return False, None
    pos = 0
    while pos + 8 <= len(header):
        size = int.from_bytes(header[pos : pos + 4], "big")
        kind = header[pos + 4 : pos + 8]
        body = pos + 8
        if size == 1:
            if pos + 16 > len(header):
                break
            size = int.from_bytes(header[pos + 8 : pos + 16], "big")
            body = pos + 16
        elif size == 0:
            size = len(header) - pos
        if size < body - pos:
            break
        if kind == b"moov":
            end = min(pos + size, len(header))
            return True, _mvhd_seconds(header, body, end)
        pos += size
    return True, None


def _mvhd_seconds(data: bytes, pos: int, end: int) -> Optional[float]:
    while pos + 8 <= end:
        size = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        if size < 8:
            return None
        if kind == b"mvhd":
            body = pos + 8
            if body >= end:
                return None
            version = data[body]
            if version == 1 and body + 32 <= end:
                timescale = int.from_bytes(data[body + 20 : body + 24], "big")
                duration = int.from_bytes(data[body + 24 : body + 32], "big")
            elif version == 0 and body + 20 <= end:
                timescale = int.from_bytes(data[body + 12 : body + 16], "big")
                duration = int.from_bytes(data[body + 16 : body + 20], "big")
            else:
                return None
            return duration / timescale if timescale else None
        pos += size
    return None


async def _probe_asf_header(
    url: str,
    platform: Optional[str],
    video_url: str,
    start: float,
) -> ProbeResult:
    """(Also reads an MP4 from archive-video.granicus.com the same way.)
    Length of an ASF/WMV file from one Range request for its first
    256 KB (never the whole file), parsed with `parse_asf_duration()`.
    Generic User-Agent, no Referer, hard timeout. If the header does not
    parse, ffprobe is tried on that same partial file."""
    method = "range-asf-header"
    size_bytes = None
    date = None
    data = bytearray()
    try:
        timeout = aiohttp.ClientTimeout(total=_ASF_PROBE_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(
            headers={"User-Agent": _ASF_PROBE_USER_AGENT}
        ) as session:
            async with session.get(
                video_url,
                allow_redirects=True,
                headers={
                    "Range": f"bytes=0-{_ASF_HEADER_BYTES - 1}",
                    "Accept-Encoding": "identity",
                },
                timeout=timeout,
            ) as response:
                if response.status >= 400:
                    return _dead(
                        url,
                        platform,
                        method,
                        start,
                        f"ranged GET on the media file returned HTTP {response.status}",
                    )
                size_bytes = _size_from_headers(response.headers)
                last_modified = response.headers.get("Last-Modified")
                if last_modified:
                    date = _date_from_http_date(last_modified)
                # A server that ignores Range sends the whole file: stop at
                # 256 KB and let the closed connection end the transfer.
                while len(data) < _ASF_HEADER_BYTES:
                    chunk = await response.content.read(_ASF_HEADER_BYTES - len(data))
                    if not chunk:
                        break
                    data.extend(chunk)
    except asyncio.TimeoutError:
        return _dead(
            url, platform, method, start, "ranged GET on the media file timed out"
        )
    except aiohttp.ClientError as e:
        return _dead(
            url, platform, method, start, f"ranged GET on the media file failed: {e}"
        )

    is_mp4, mp4_seconds = parse_mp4_duration(bytes(data))
    if is_mp4:
        # MP4 (archive-video.granicus.com): moov/mvhd in the first 256 KB,
        # else the length is unknown. Nothing more is downloaded.
        method = "range-mp4-header"
        if mp4_seconds and mp4_seconds > 0:
            return _finish(url, platform, method, mp4_seconds, date, size_bytes, start)
        return ProbeResult(
            url=url,
            platform=platform,
            probe_method=method,
            duration_seconds=None,
            date=date,
            size_bytes=size_bytes,
            verdict="accept",
            reason="length unknown, accepted: MP4 index not in the first 256 KB",
            probe_seconds=time.monotonic() - start,
            over_nine_minutes=False,
        )
    duration = parse_asf_duration(bytes(data))
    if duration is None:
        duration = await _ffprobe_partial_file(bytes(data))
        method = "range-header+ffprobe"
    if duration is None or duration <= 0:
        return _dead(
            url,
            platform,
            method,
            start,
            "could not read a duration from the ASF header",
        )
    return _finish(url, platform, method, duration, date, size_bytes, start)


async def _ffprobe_partial_file(data: bytes) -> Optional[float]:
    """ffprobe duration of header bytes saved to a temp file, or None."""
    if not data:
        return None
    import tempfile

    with tempfile.TemporaryDirectory(prefix="rtr_asf_probe_") as tmpdir:
        path = Path(tmpdir) / "header.asf"
        path.write_bytes(data)
        try:
            returncode, stdout, _stderr = await media_probe._run(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                "-i",
                str(path),
                timeout=30,
            )
            if returncode != 0:
                return None
            return float(json.loads(stdout)["format"]["duration"])
        except (
            FileNotFoundError,
            asyncio.TimeoutError,
            KeyError,
            ValueError,
            TypeError,
        ):
            return None


# --- Entry point ---------------------------------------------------------


# --- Cablecast length from the station's own API ----------------------------
#
# Ryan, 2026-10-03: the tier-3 queue is a list of specific, hand-approved
# meetings, not crawling, so robots.txt does not apply to this probe (it was
# briefly enforced here, 2026-10-02, PR #1692/#1693; Meeting Finder IS
# crawling and still honors it, see meeting_finder/pacing.py). What stays:
# a Cablecast station's own API carries `totalRunTime` (seconds) on the show
# record, so a Cablecast entry takes its length from there and reads no
# media file at all (cheaper, and every station tested publishes it).

_CABLECAST_SHOW_ID_RE = re.compile(r"/(?:show|vod)/(\d+)")


def _unknown_accepted(
    url: str, platform: Optional[str], start: float, why: str
) -> ProbeResult:
    """Ryan's rule (2026-10-05): a Cablecast meeting is accepted when the
    length LOOKUP fails or is unknown (API 404/unreachable, no host, no show
    id). Only a measured too-short length, or the platform positively saying
    the show is gone (HTTP 410, empty show record), still refuses. Length is
    recorded as unknown (None); bulk_ingest swaps in the last caption end
    time when captions exist."""
    return ProbeResult(
        url=url,
        platform=platform,
        probe_method="unknown-accepted",
        duration_seconds=None,
        date=None,
        size_bytes=None,
        verdict="accept",
        reason=f"length unknown, accepted (Cablecast): {why}",
        probe_seconds=time.monotonic() - start,
        over_nine_minutes=False,
    )


async def _probe_cablecast_api(
    url: str,
    platform: Optional[str],
    video_url: str,
    source_page_url: Optional[str],
    start: float,
) -> ProbeResult:
    """Length from the station's own API (`/cablecastapi/v1/shows/{id}`,
    field `totalRunTime`, seconds), for a host whose robots.txt disallows
    the media files. Reads no media."""
    method = "cablecast-api"
    show_id = None
    for candidate in (source_page_url, video_url, url):
        m = _CABLECAST_SHOW_ID_RE.search(urlparse(candidate or "").path)
        if m:
            show_id = m.group(1)
            break
    if not show_id:
        return _unknown_accepted(
            url, platform, start, "no Cablecast show id in the address"
        )
    # The station's API answers on its web host (`reflect-x.cablecast.tv`),
    # not on the media host (`x-cablecast.cablecast.tv`, a 404 for the API).
    # Try each Cablecast host the entry names, then the web-host twin of a
    # media host.
    netlocs = []
    for candidate in (source_page_url, url, video_url):
        netloc = urlparse(candidate or "").netloc.lower()
        if netloc.endswith(".cablecast.tv") and netloc not in netlocs:
            netlocs.append(netloc)
        elif (
            platform == "cablecast"
            and netloc
            and candidate != video_url
            and netloc not in netlocs
        ):
            # A station on its own domain (e.g. vod.maplewoodmn.gov), already
            # known to be Cablecast (adapter/pin). Same API path; the media
            # host (video_url) is never tried and no media is fetched.
            netlocs.append(netloc)
        twin = re.match(r"^(.+)-cablecast\.cablecast\.tv$", netloc)
        if twin and f"reflect-{twin.group(1)}.cablecast.tv" not in netlocs:
            netlocs.append(f"reflect-{twin.group(1)}.cablecast.tv")
    if not netlocs:
        return _unknown_accepted(
            url, platform, start, "no Cablecast host in the address"
        )
    data = None
    gone = False
    last_error = ""
    try:
        async with aiohttp.ClientSession(
            headers=_aiohttp_headers(source_page_url)
        ) as session:
            for netloc in netlocs:
                api_url = f"https://{netloc}/cablecastapi/v1/shows/{show_id}"
                try:
                    async with session.get(
                        api_url, timeout=aiohttp.ClientTimeout(total=15)
                    ) as response:
                        if response.status == 410:
                            # The platform positively says it was removed.
                            gone = True
                            last_error = _http_dead_reason(
                                "Cablecast API show record", 410
                            )
                            break
                        if response.status != 200:
                            last_error = _http_dead_reason(
                                "Cablecast API show record", response.status
                            )
                            continue
                        data = await response.json(content_type=None)
                        break
                except (asyncio.TimeoutError, ValueError) as e:
                    last_error = f"Cablecast API fetch failed: {e}"
    except aiohttp.ClientError as e:
        return _unknown_accepted(
            url, platform, start, f"Cablecast API fetch failed: {e}"
        )
    if gone:
        return _dead(url, platform, method, start, last_error)
    if data is None:
        return _unknown_accepted(
            url, platform, start, last_error or "Cablecast API gave no record"
        )
    show = (data or {}).get("show") or {}
    if not show:
        # 200 but an empty show record: the platform says there is no such show.
        return _dead(
            url, platform, method, start, "Cablecast API says the show does not exist"
        )
    runtime = show.get("totalRunTime")
    if not isinstance(runtime, (int, float)) or runtime <= 0:
        return _unknown_accepted(
            url, platform, start, "Cablecast API show record carried no runtime"
        )
    date = (show.get("eventDate") or "")[:10] or None
    return _finish(url, platform, method, float(runtime), date, None, start)


async def probe_queue_entry(
    url: str,
    *,
    video_url: Optional[str] = None,
    source_page_url: Optional[str] = None,
    platform: Optional[str] = None,
    video_format: Optional[str] = None,
) -> ProbeResult:
    """Learn `url`'s duration/date/size without downloading media, and
    return a verdict on whether it's worth queuing.

    `video_format`, when a caller already has a resolved ResolvedMeeting
    (and so also passes `video_url=` explicitly, skipping the resolve
    step below), is the same WO-166 fallback signal the internal-resolve
    path already fills in from `result.video_format` -- needed because a
    direct-media URL (e.g. a CivicPlus DocumentCenter link whose real
    filename only ever showed up in the response's Content-Disposition
    header) commonly carries no extension in the URL itself. Without this,
    a caller like `scripts/wo169_probe_rejected_rerun.py`'s
    `_real_probe_hook()` -- which already has `result.video_url` and calls
    this with it, skipping the internal resolve -- would never learn the
    format and this WO's own real, confirmed cases would misprobe as
    `reject-dead` ("no probe recipe for this media shape") even though
    `resolve()` correctly found them.

    If `video_url` isn't given, resolves `url` through the real adapter
    first -- the same detect_platform()+get_finder()+finder.resolve()
    path scripts/feed_tier3_auto_transcription.py's `_push_if_has_video()`
    already takes -- and probes whatever `video_url` comes back. A
    resolve with no `video_url` is `reject-dead`, same as a probe that
    finds nothing to play.

    `probe_seconds` covers the whole call, including a resolve step when
    one runs -- so a resolve timeout (a real WO-143 case, Bainbridge
    Island WA) shows up honestly as this field, not hidden inside a
    separate, unrecorded step.
    """
    start = time.monotonic()
    resolved_platform = platform
    external_id = None
    # A bare direct-media URL (WO-166, 2026-09-10) commonly carries no
    # extension of its own at all -- e.g. a CivicPlus DocumentCenter link
    # whose real filename only ever showed up in the response's
    # Content-Disposition header, not the URL path (see generic_fallback.
    # py's own `_classify_direct_media()` for where this is first
    # detected). `video_format`, when the adapter set one, is the fallback
    # signal the URL-suffix check below can't provide on its own -- a
    # caller-supplied value (see this function's own docstring) always
    # wins over the resolve step's, though in practice no caller passes
    # both `video_url=` and `video_format=` together today.

    if video_url is None:
        try:
            resolved_platform = resolved_platform or detect_platform(url)
            finder = get_finder(resolved_platform)
        except UnsupportedPlatformError as e:
            return _dead(
                url, resolved_platform, "resolve", start, f"unsupported platform: {e}"
            )
        try:
            result = await finder.resolve(url)
        except CalendarPageError as e:
            return _dead(
                url,
                resolved_platform,
                "resolve",
                start,
                f"calendar page, not a single meeting: {e}",
            )
        except Exception as e:
            return _dead(
                url, resolved_platform, "resolve", start, f"resolve raised: {e}"
            )

        # WO-1045: falls back to a server-only stream (ChampDS VOD2), which
        # _probe_hls() below reads with the source page's Referer.
        video_url = media_probe.transcription_media_url(result)
        external_id = getattr(result, "external_id", None)
        video_format = video_format or getattr(result, "video_format", None)
        if not source_page_url:
            source_page_url = getattr(result, "source_url", None) or url
        if not video_url:
            return _dead(
                url,
                resolved_platform,
                "resolve",
                start,
                "resolve returned no video_url",
            )

    resolved_platform = resolved_platform or detect_platform(url)
    source_page_url = source_page_url or url

    # WO-205 (2026-09-11): dispatch on what the video IS, not only on the
    # page's platform -- a CivicWeb or PrimeGov page resolves to a YouTube
    # embed, and 41 real CivicWeb queue lines were rejected "no probe
    # recipe" for exactly that shape.
    if (
        resolved_platform == "youtube"
        or video_format == "youtube"
        or YouTubeAssetFinder.extract_video_id(video_url or "")
    ):
        return await _probe_youtube(url, video_url, start)
    # Same reasoning for Vimeo (backlog triage 2026-10-16, WO-349's
    # Western Springs IL / Edgewood WA): a CivicPlus page resolves to a
    # `vimeo.com/<id>?share=copy&fl=sv&fe=ci` URL, and with
    # `resolved_platform == "civicplus"` it fell to "no probe recipe".
    if (
        resolved_platform == "vimeo"
        or video_format == "vimeo"
        or parse_vimeo_video(video_url or "")
    ):
        return await _probe_vimeo(url, video_url, start)
    if resolved_platform == "telvue":
        return await _probe_telvue(url, video_url, source_page_url, start)
    if resolved_platform == "wistia":
        return await _probe_wistia(url, external_id, start)
    if resolved_platform == "viebit" or video_format == "viebit":
        return await _probe_viebit(url, source_page_url, start)
    # WO-205's own "dispatch on what the video IS" reasoning above
    # applies here too -- a CivicClerk event delegates to a SuiteOne
    # player page (`.../web/Player.aspx?id=...`), so `video_url` carries
    # a suiteonemedia.com host even though `resolved_platform` is
    # "civicclerk", not "suiteone".
    #
    # WO-1013 (2026-09-22): dispatch used to also trigger on
    # `resolved_platform == "suiteone"` alone -- right for the delegation
    # case above, wrong for a NATIVE suiteone.py resolve, whose own
    # `video_url` is already the final direct-file S3 URL (see
    # suiteone.py's own resolve() / module docstring), not a
    # suiteonemedia.com page needing a second hop. Routing that S3 URL
    # back into `_probe_suiteone()` called `SuiteOneAssetFinder().resolve()`
    # a SECOND time on it, which can't parse a tenant/event id out of an
    # S3 host and always raised -- misprobing every real native SuiteOne
    # meeting as reject-dead. Confirmed live 2026-09-22 (Tuscaloosa, AL).
    # The second hop is only needed when `video_url` itself still IS a
    # suiteonemedia.com page, so dispatch on that shape directly instead:
    # a suiteonemedia.com host that isn't already a resolved direct-file
    # URL.
    suiteone_video = urlparse(video_url or "")
    if "suiteonemedia.com" in suiteone_video.netloc.lower() and not (
        suiteone_video.path.lower().endswith(_DIRECT_FILE_EXTENSIONS)
    ):
        return await _probe_suiteone(url, video_url, source_page_url, start)

    # Cablecast publishes the length in its own API (see the section comment
    # above), so no media file is read for it.
    if ".cablecast.tv" in urlparse(video_url).netloc.lower() or (
        resolved_platform == "cablecast"
    ):
        return await _probe_cablecast_api(
            url, resolved_platform, video_url, source_page_url, start
        )

    media_path = urlparse(video_url).path.lower()
    if is_asf_direct_media_url(video_url) or (
        video_format and video_format.lower() in ("wmv", "asf")
    ):
        return await _probe_asf_header(url, resolved_platform, video_url, start)
    if media_probe.is_hls(video_url):
        return await _probe_hls(
            url, resolved_platform, video_url, source_page_url, start
        )
    if (
        media_path.endswith(_DIRECT_FILE_EXTENSIONS)
        or (video_format and f".{video_format.lower()}" in _DIRECT_FILE_EXTENSIONS)
        or _CHAMPDS_DIRECT_MEDIA_MARKER in media_path
        or _CIVICPLUS_DOCUMENT_CENTER_MARKER in media_path
        or is_civicplus_file_library_url(video_url)
    ):
        return await _probe_direct_file(
            url, resolved_platform, video_url, source_page_url, start
        )

    return _dead(
        url,
        resolved_platform,
        None,
        start,
        f"no probe recipe for this media shape: {video_url}",
    )


def append_probe_row(
    sidecar_path: Path, result: ProbeResult, *, caller: str = ""
) -> None:
    """Append one ProbeResult to the append-only sidecar CSV, writing the
    header first if the file doesn't exist yet. Shared by
    scripts/probe_tier3_queue.py and scripts/feed_tier3_auto_transcription.py
    (see DEFAULT_SIDECAR_PATH's own comment on why this lives here rather
    than in either script).

    `caller` (WO-156) names which code path ran this probe -- e.g.
    "bulk_ingest" for the shared _ingest() gate in scripts/bulk_ingest.py.
    Optional and defaults to "" so every pre-WO-156 call site (which
    passes only `sidecar_path`/`result`) keeps working unchanged."""
    is_new = not sidecar_path.exists()
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    with sidecar_path.open("a", newline="") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(SIDECAR_CSV_HEADER)
        writer.writerow(
            [
                result.url,
                result.platform or "",
                result.probe_method or "",
                f"{result.duration_seconds:.2f}"
                if result.duration_seconds is not None
                else "",
                result.date or "",
                result.size_bytes if result.size_bytes is not None else "",
                "1" if result.over_nine_minutes else "0",
                result.verdict,
                result.reason or "",
                f"{result.probe_seconds:.2f}",
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                caller,
                "1" if result.chosen else "0",
            ]
        )


# --- WO-170 selection among several probed candidates ---------------------


def is_plausible(result: ProbeResult) -> bool:
    """True for a verdict that WO-170's selection can choose from at all.
    `reject-dead`/`reject-short` are never selectable -- the standing
    dead-link rule and the 60-second meeting-plausibility floor both stay
    absolute. `flag-long` (WO-143's real 8.45-hour Anaheim meeting) stays
    selectable, same as it's always been accepted outright."""
    return result.verdict in ("accept", "flag-long")


def select_best_probe_result(
    candidates: list[ProbeResult],
) -> Optional[ProbeResult]:
    """Ryan's 2026-09-10 rule (BACKLOG_DONE.md's WO-170 entry): given
    several tier-3 candidates already probed for one government, in the
    same newest-first order every resolve_seed() candidate loop already
    searches in (`candidates[i].url` is that candidate's own address --
    every probe_queue_entry() call already sets `.url` to the url it was
    asked to probe), prefer the newest one whose duration falls in
    [IN_WINDOW_MIN_SECONDS, IN_WINDOW_MAX_SECONDS] (9 to 40 minutes). If
    none does -- every plausible candidate is either under that window or
    over 40 minutes -- fall back to the single shortest plausible
    candidate ("if all the videos were over 40 minutes, then select the
    shortest available video in the list," Ryan's own words, applied to
    the whole plausible set rather than only the over-40-minutes case, so
    a mix of too-short and too-long candidates still resolves to one
    answer instead of none).

    Returns None when nothing here is selectable at all (every candidate
    dead or below the floor) -- the caller reports rejected_by_probe.
    `candidates` may be empty (no tier-3 candidate needed probing, e.g.
    every one had real captions) -- also returns None then.
    """
    plausible = [
        r for r in candidates if is_plausible(r) and r.duration_seconds is not None
    ]
    if not plausible:
        return None
    for r in plausible:
        if IN_WINDOW_MIN_SECONDS <= r.duration_seconds <= IN_WINDOW_MAX_SECONDS:
            return r
    return min(plausible, key=lambda r: r.duration_seconds)


# --- WO-224 shared finish step ---------------------------------------------
#
# Every wo1XX_finish_tier3*.py script (WO-147, WO-149, WO-150, WO-152,
# WO-183, WO-191, WO-216) takes an already-probed-or-probeable tier-3
# candidate and decides: queue it, pin it, defer it, or drop it. Four of
# those seven (WO-150/183/191/216) share one real bug (WO-216's own
# BACKLOG.md entry, "Ship next", moved to BACKLOG_DONE.md by WO-224): when
# a candidate's URL was already sitting in the shared probe sidecar
# (DEFAULT_SIDECAR_PATH), the per-script "already probed, skipping fetch"
# branch skipped the row entirely -- it never looked at what the cached
# verdict actually WAS, so a real accept sitting in the sidecar from an
# earlier/parallel run was silently dropped: never queued, never pinned.
# Confirmed live on WO-216's own run: 38 of 63 candidates hit this branch,
# 4 real accept-verdict videos and 5 pins were lost and had to be added by
# hand afterward.
#
# The fix is this module, not seven per-script patches: cached_verdict()
# reads what the sidecar already knows (and logs it, so a caller can see
# WHY a candidate skipped the network), and finish_candidate() is the one
# place a probe verdict (fresh or cached) turns into a queue line, a pin,
# or a deferred-file line. Every finish script should route its per-row
# decision through this, not reimplement it -- see docs/COVERAGE_HANDOVER.
# md §4's sweep-pattern paragraph.

TIER3_QUEUE_FILE = (
    Path(__file__).resolve().parent.parent.parent
    / "scripts"
    / "tier3_auto_transcription_queue.txt"
)
TENANT_OVERRIDES_CSV = (
    Path(__file__).resolve().parent.parent.parent
    / "app"
    / "utils"
    / "jurisdiction_data"
    / "tenant_overrides.csv"
)
TIER3_LONG_MEETINGS_DEFERRED_FILE = (
    Path(__file__).resolve().parent.parent.parent
    / "scripts"
    / "tier3_long_meetings_deferred.txt"
)
DEFERRED_FILE_HEADER = (
    "# Long tier-3 meetings (>90 min) swapped out of the queue for a "
    "shorter meeting from the same government; re-queue later for depth.\n"
    "# url<TAB>source_url<TAB>gov_id<TAB>jurisdiction<TAB>duration<TAB>title "
    "-- gov_id blank when the identity ladder declined; probe rows stay in "
    "tier3_auto_transcription_queue_probe.csv.\n"
)

# WO-205/WO-212's rule, as `finish_candidate()` still applies it by
# default: a tier-3 candidate whose duration is over 90 minutes goes
# straight to the deferred file instead of being queued (the original
# WO-205 pass had to do exactly that swap-back-out after the fact; this
# constant lets a finish step skip the round trip). Distinct from
# `_FLAG_LONG_SECONDS` (6 hours) above, which is `probe_queue_entry`'s
# own "still accept, but flag it" ceiling -- a `flag-long` verdict is
# always also over this lower, 90-minute threshold.
#
# Ryan's standing rule since 2026-09-12 ("long-only videos") narrows
# when a long candidate should actually STAY deferred: only when a
# shorter, on-mission alternative exists on the same tenant and was
# queued in its place, or for WO-266-style parking of a government that
# already has a transcript elsewhere -- never for length alone once no
# shorter alternative exists. `finish_candidate()` itself doesn't know
# whether a shorter alternative was already checked, so a caller that
# has already looked deeper and found none queues the long candidate
# directly (`append_queue_line()` + `write_pin_row()`) rather than
# calling `finish_candidate()` and accepting an automatic defer -- see
# `scripts/wo356_item4_move_long.py` for the one-time cleanup this
# caused (two lines parked here for length alone, moved to the queue).
DEFER_OVER_SECONDS = 90 * 60

_ACCEPT_VERDICTS = ("accept", "flag-long")

PIN_CSV_FIELDS = ["tenant_host", "match", "gov_id", "strength", "source", "evidence"]


def _format_hms(seconds: float) -> str:
    """`3:36:14` / `9:07` -- the exact shape
    `tier3_long_meetings_deferred.txt` already carries (confirmed against
    the real file's own rows), reusing
    `find_tier3_short_meeting_substitutes.py`'s own `hms()` logic rather
    than a second implementation that could drift from it."""
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _first_field_urls(path: Path) -> set[str]:
    """The set of URLs already present as the first TAB-field of every
    non-blank, non-comment line in a plain queue/deferred text file --
    the same key `tests/test_transcription_queue_files.py`'s own `_rows()`
    and `wo134_confirmed_hits_ingest.py`'s `_existing_tier3_queue_urls()`
    read."""
    urls: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.add(line.split("\t", 1)[0])
    return urls


# WO-1016: one place that knows the tier-3 queue line SHAPE, so every
# reader tolerates a 3rd field identically instead of each caller
# reimplementing its own tab-split (the exact drift CLAUDE.md's WO-34
# roll-up-caption note warns about for a different per-platform parsing
# task -- same lesson, different file).
#
# `scripts/tier3_auto_transcription_queue.txt` has carried `URL` or
# `URL<TAB>SOURCE_URL` since the 2026-09 sweeps
# (`scripts/feed_tier3_auto_transcription.py`'s own `_parse_queue_line()`
# docstring). This adds an optional 3rd `GOV_ID` field, in the same
# column position `tier3_long_meetings_deferred.txt` already uses for its
# own `url<TAB>source_url<TAB>gov_id<TAB>jurisdiction<TAB>duration<TAB>
# title` layout -- so a line moved between the two files (as
# `wo356_item4_move_long.py` already does by hand) keeps its first three
# columns meaning the same thing in both places (WO-1176 added queue columns
# 4-6: title, date, meeting body -- see `parse_queue_entry()`; the deferred
# file uses 4-6 for jurisdiction/duration/title, so only the first three
# columns line up between the two files now). Why gov_id belongs on
# the QUEUE LINE at all, not just derived at feed time from
# `has_owner()`'s `tenant_overrides.csv` pin: a research sweep often
# already knows the government (it found this meeting BECAUSE it was
# looking at that government's site) even when the video sits on a
# single-tenant vendor host `has_owner()` can't hand a gov_id back for
# without running the Archive's own full resolver ladder (see
# `has_owner()`'s own docstring, the `(True, None, "")` case) --
# CLAUDE.md's "send the government's id in every ingest payload" rule
# otherwise silently doesn't apply to that whole class of line.
#
# Every field is TAB-separated; a line is a bare URL, `URL\tSOURCE_URL`,
# or `URL\tSOURCE_URL\tGOV_ID`. SOURCE_URL may be blank when only GOV_ID
# is known (`URL\t\tGOV_ID`) -- the deferred file already allows the same
# blank-middle-field shape. A line with more than 3 tab fields (a
# deferred-file line, which also carries jurisdiction/duration/title) is
# still parsed correctly by this function -- it only reads the first
# three columns and ignores the rest, so this is also safe to call on a
# deferred-file line, though `append_deferred_line()`'s own writer stays
# the source of truth for that file's full shape.
# WO-1073: the platforms a queue line's second (source_url override)
# column was designed for -- a QUEUED url that is itself a bare video link
# with no meeting-page structure of its own, found via a different real
# page. Applied to a real meeting-page platform it would discard the one
# URL that platform's own adapter can re-resolve. Shared (WO-1176) by the
# feed and the local Whisper script.
# Lives in lanes.py (WO-2095) so the Archive, which has no yt_dlp, can read it.


class QueueLine(NamedTuple):
    """One parsed tier-3 queue line (WO-1176 added the last three fields).
    A blank or missing column is `None`, never `""`."""

    url: str
    source_url: Optional[str] = None
    gov_id: Optional[str] = None
    title: Optional[str] = None
    date: Optional[str] = None  # always YYYY-MM-DD when present
    meeting_body: Optional[str] = None


_QUEUE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def clean_queue_field(value: Optional[str]) -> str:
    """A value fit to write into one tab-separated column: tabs and
    newlines become single spaces, ends trimmed."""
    return re.sub(r"\s+", " ", (value or "").replace("\t", " ")).strip()


def valid_queue_date(value: Optional[str]) -> Optional[str]:
    """`value` when it is a real YYYY-MM-DD calendar date, else None."""
    text = (value or "").strip()
    if not _QUEUE_DATE_RE.match(text):
        return None
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    return text


def parse_queue_entry(line: str) -> QueueLine:
    """The one parser for a tier-3 queue line (WO-1176; WO-1016 added the
    3rd column):

        url<TAB>source_url<TAB>gov_id<TAB>title<TAB>date<TAB>meeting_body

    Only `url` is required; trailing empty columns may be omitted, so a
    bare URL, a 2-column and a 3-column line parse exactly as before.
    `date` must be YYYY-MM-DD; an unparseable one is treated as blank (a
    warning is logged, the line is not failed). Does not strip a `#`
    comment or skip a blank line -- every call site filters those first.
    Note `tier3_long_meetings_deferred.txt` uses columns 4-6 for
    jurisdiction/duration/title instead (see `append_deferred_line()`);
    read that file with its own parser, not this one."""
    parts = [p.strip() for p in line.split("\t")]
    parts += [""] * (6 - len(parts))
    url, source_url, gov_id, title, raw_date, body = parts[:6]
    date = valid_queue_date(raw_date)
    if raw_date and not date:
        logger.warning(
            "queue line has an unparseable date %r; treating as blank", raw_date
        )
    return QueueLine(
        url,
        source_url or None,
        gov_id or None,
        title or None,
        date,
        body or None,
    )


def web_source_url(value: Optional[str]) -> Optional[str]:
    """WO-1963: a queue line's column 2 as a usable source address, or
    `None`. Column 2 is a web address or nothing; a job label such as
    `meeting_finder_group4` there made the Archive create one page with
    that text as its source and then refuse (409) every other line that
    carried it (page 12994, 2026-10-11 to 14). Every reader that turns
    column 2 into a page's source address calls this first."""
    v = (value or "").strip()
    if v and not re.match(r"https?://", v, re.I):
        logger.warning("queue line has a non-URL source %r; ignoring it", v)
        return None
    return v or None


def parse_queue_line(line: str) -> tuple[str, Optional[str], Optional[str]]:
    """(url, source_url, gov_id) -- the first three columns of
    `parse_queue_entry()`, for callers that only need those (WO-1016;
    kept as a 3-tuple so every existing unpack keeps working). `source_url`
    and `gov_id` come back as `None`, never `""`, when absent or blank."""
    entry = parse_queue_entry(line)
    return entry.url, entry.source_url, entry.gov_id


def format_queue_line(entry: QueueLine) -> str:
    """The inverse of `parse_queue_entry()` (WO-1176): tab-joined columns,
    trailing empty ones omitted. Used when a tool rewrites an existing
    line and must keep every column it is not changing."""
    cols = [
        entry.url,
        clean_queue_field(entry.source_url),
        clean_queue_field(entry.gov_id),
        clean_queue_field(entry.title),
        valid_queue_date(entry.date) or "",
        clean_queue_field(entry.meeting_body),
    ]
    while len(cols) > 1 and not cols[-1]:
        cols.pop()
    return "\t".join(cols)


def swap_queue_line_url(line: str, new_url: str) -> str:
    """`line` with its video URL replaced by `new_url` (WO-1176). Keeps
    source_url, gov_id and meeting_body (the government and body do not
    change when a shorter meeting from the same government is swapped in).
    Drops title and date when the URL really changes, since they describe
    the old video; keeps them when the URL is unchanged."""
    entry = parse_queue_entry(line)
    if new_url == entry.url:
        return format_queue_line(entry)
    return format_queue_line(entry._replace(url=new_url, title=None, date=None))


_TITLE_ENDINGS = ("meeting", "meetings", "session", "hearing")


def built_title(
    title: Optional[str], resolver_title: Optional[str], meeting_body: Optional[str]
) -> Optional[str]:
    """Title for an ingest payload (WO-1176). The resolver's own title wins
    when non-blank, then the queue line's `title`. When still untitled but
    a meeting body is known, the title is the body, with " meeting" added
    unless it already ends in meeting/meetings/session/hearing (Ryan:
    building one is fine when it is untitled). No body either: None, and
    the page template shows "<government> meeting" instead."""
    for candidate in (resolver_title, title):
        if candidate and candidate.strip():
            return candidate.strip()
    body = (meeting_body or "").strip()
    if not body:
        return None
    if body.lower().endswith(_TITLE_ENDINGS):
        return body
    return f"{body} meeting"


def apply_queue_metadata(
    payload: dict,
    *,
    title: Optional[str] = None,
    date: Optional[str] = None,
    meeting_body: Optional[str] = None,
) -> dict:
    """Fill an ingest payload's blank title/date/meeting_body from a queue
    line (WO-1176). The resolver's own non-blank value always wins; the
    queue line only fills a blank. A still-blank title is then built from
    the meeting body (`built_title()`). Mutates and returns `payload`."""
    if not (payload.get("date") or "").strip() and date:
        payload["date"] = date
    if not (payload.get("meeting_body") or "").strip() and meeting_body:
        payload["meeting_body"] = meeting_body
    built = built_title(title, payload.get("title"), payload.get("meeting_body"))
    if built:
        payload["title"] = built
    return payload


# WO-1016: `append_queue_line()`/`finish_candidate()` below can write a
# 3rd `gov_id` field once every LIVE reader tolerates it -- this
# module's own `parse_queue_line()`, `scripts/feed_tier3_auto_
# transcription.py`'s feeder, `scripts/find_tier3_short_meeting_
# substitutes.py`, `scripts/probe_tier3_queue.py`, and, on its OWN
# separate checkout, the drip Mac's `scripts/youtube_drip.py`
# (CLAUDE.md's "YouTube is fetched only by the drip Mac" -- that
# script's copy of `_parse_queue_line()`'s call sites lives on a
# different machine and only updates on its own `git pull`). Recommended
# rollout (see BACKLOG.md's WO-1016 entry / docs/YOUTUBE_DRIP_RUNBOOK.md):
# (1) merge this PR's readers, (2) confirm the drip Mac has pulled it,
# (3) flip this to True. Done 2026-09-23: the drip Mac (Ol McClaude)
# confirmed its drip worktree (~/rtr-deeplink-drip-worktree, branch
# drip-local) was brought to a main commit that includes WO-1016's
# readers, and the drip restarted cleanly on it.
EMIT_GOV_ID_IN_QUEUE_LINES = True


def canonical_video_key(url: str) -> Optional[str]:
    """A platform-qualified stable video id for `url` (e.g.
    "youtube:dQw4w9WgXcQ"), so two differently-formatted URLs for the SAME
    video collide on the same dedup key instead of only ever matching by
    exact string -- WO-937. Closes the entry filed when WO-149's county
    sweep queued a YouTube embed URL carrying extra player-widget query
    parameters (`.../embed/AscWHEa0ay4?enablejsapi=1&...`) as "new" even
    though the same video, by id, was already queued under a plain
    `watch?v=` URL (Lake County, OH -- see BACKLOG_DONE.md's WO-149 entry).

    Reuses the same per-platform id extraction already trusted elsewhere
    in this module (`_probe_youtube`'s `YouTubeAssetFinder.extract_video_id`,
    `_probe_vimeo`'s `parse_vimeo_video`) and the shape
    `scripts/wo134_confirmed_hits_ingest.py`'s own `_tenant_override_match()`
    already uses for TelVue/Cablecast (a bare tenant path -- confirmed
    real shape, not a guess).

    Returns None when `url` carries no video-id shape this function
    recognizes -- deliberately narrow (YouTube/Vimeo/TelVue/Cablecast
    only, per that entry's own "don't over-generalize from one confirmed
    case yet" constraint) rather than a blanket URL-normalization. Every
    caller below falls back to the raw URL string as its own dedup key in
    that case, unchanged from pre-WO-937 behavior for every other
    platform shape."""
    if not url:
        return None
    yt_id = YouTubeAssetFinder.extract_video_id(url)
    if yt_id:
        return f"youtube:{yt_id}"
    vimeo = parse_vimeo_video(url)
    if vimeo:
        return f"vimeo:{vimeo[0]}"
    try:
        platform = detect_platform(url)
    except UnsupportedPlatformError:
        return None
    if platform in ("telvue", "cablecast"):
        path = urlparse(url).path.strip("/")
        if path:
            return f"{platform}:{path}"
    return None


def _dedupe_key(url: str) -> str:
    return canonical_video_key(url) or url


def _existing_keys(path: Path) -> set[str]:
    """Same set `_first_field_urls()` reads, but keyed by
    `canonical_video_key()` (falling back to the raw URL when no known
    video-id shape matches) -- WO-937, used by `is_queued()`/`is_deferred()`/
    `append_queue_line()`/`append_deferred_line()` below so a same-video
    duplicate under a differently-formatted URL is recognized, not just an
    exact string match."""
    return {_dedupe_key(u) for u in _first_field_urls(path)}


def has_owner(source_url: str) -> tuple[bool, Optional[str], str]:
    """WO-346: the same owner check `archive/db/crud.py`'s
    `_resolve_page_government()` makes at ingest time (rung 1b of
    `app/utils/gov_registry/resolver.py`'s `_resolve_government_ladder()`)
    -- reused here, not reimplemented, so a queue-advance guard can never
    silently drift from what ingest itself will actually do.

    `source_url` is the URL identity will key off: the meeting's own
    `ResolvedMeeting.source_url` (a queue line's second tab-field, when
    present, overrides what gets recorded there -- see
    `scripts/feed_tier3_auto_transcription.py::_parse_queue_line()`'s own
    docstring), never the raw queue URL when the two differ.

    Returns `(owned, gov_id, reason)`:

    * `(True, None, "")` -- this host resolves to exactly one government
      on its own (not a `MULTI_GOV_HOSTS` host, e.g. a Granicus/
      CivicClerk/eScribe tenant subdomain -- ownership comes from the
      tenant structure itself, no pin needed, and no cheap gov_id to hand
      back without running the full ladder server-side has ingest does).
    * `(True, gov_id, "")` -- a `tenant_overrides.csv` per-video/channel/
      external-id pin matches, and its gov_id is handed back so the
      caller can put it straight into the ingest payload (CLAUDE.md's
      "send the government's id in every ingest payload" rule) instead
      of depending on the Archive service's OWN deployed copy of
      `tenant_overrides.csv` being up to date. Except (WO-1100) a TelVue
      pin naming the whole customer: that returns `(True, None, "")`,
      since ingest tries the meeting's own name before that pin and an id
      in the payload would skip it.
    * `(False, None, reason)` -- the host is a `MULTI_GOV_HOSTS` host
      with no matching pin -- ingest would land this page on
      `rtr:unknown:{host}` (TIER_BLANK), exactly the gap WO-345/WO-346
      found sitting unrecorded in the tier-3 queue and the deferred file.
    """
    parsed = urlparse(source_url)
    host = _tenant_host(parsed.netloc)
    if not host:
        return False, None, f"unparseable host in {source_url!r}"
    if not is_multi_gov_host(host):
        return True, None, ""
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    matched = _matched_multi_gov_pin_row(host, path, {})
    if matched:
        gov, _evidence, row = matched
        if is_customer_fallback_pin(host, row):
            # WO-1100: a TelVue pin naming the whole customer is only the
            # fallback; ingest tries the meeting's own name first. Owned,
            # but no id handed back, so the Archive's ladder decides.
            return True, None, ""
        return True, gov.gov_id, ""
    if trusts_shared_tenant_name(host, path):
        # WO-1057: one government's tenant on a keyed shared host
        # (tenant_key.py) -- ingest resolves it from its adapter's own
        # name, the same decision rung 1b makes.
        return True, None, ""
    return (
        False,
        None,
        f"{host} is a shared, multi-government host with no tenant_overrides.csv "
        f"pin matching {source_url!r} -- would ingest as rtr:unknown:{host}",
    )


def is_queued(meeting_url: str, *, queue_path: Path = TIER3_QUEUE_FILE) -> bool:
    return _dedupe_key(meeting_url) in _existing_keys(queue_path)


def is_deferred(
    meeting_url: str, *, deferred_path: Path = TIER3_LONG_MEETINGS_DEFERRED_FILE
) -> bool:
    return _dedupe_key(meeting_url) in _existing_keys(deferred_path)


def append_queue_line(
    meeting_url: str,
    source_url: Optional[str] = None,
    *,
    gov_id: str = "",
    title: str = "",
    date: str = "",
    meeting_body: str = "",
    queue_path: Path = TIER3_QUEUE_FILE,
) -> bool:
    """Appends `meeting_url[\\tsource_url[\\tgov_id[\\ttitle\\tdate\\tmeeting_body]]]`
    to the tier-3 queue file (format: `parse_queue_entry()`). A bare `url`
    when nothing else is known; `url<TAB>source_url` when the source page
    differs from the video URL; the 3rd `gov_id` field only once
    `EMIT_GOV_ID_IN_QUEUE_LINES` says every live reader is ready (WO-1016);
    and, as of WO-1176, optional `title`, `date` (YYYY-MM-DD; an invalid
    one is dropped) and `meeting_body` columns for a meeting whose own
    link (a bare file) carries none -- tabs/newlines in them become
    spaces and trailing empty columns are omitted. Dedupe-checked against
    the file's current contents first, by `canonical_video_key()` (WO-937)
    so a same-video duplicate under a differently-formatted URL is caught
    too -- same rule `wo134_confirmed_hits_ingest.py`'s
    `_existing_tier3_queue_urls()` enforces. Returns True only when a new
    line was actually written -- never rewrites or reorders an existing
    line, append-only throughout."""
    if _dedupe_key(meeting_url) in _existing_keys(queue_path):
        return False
    title = clean_queue_field(title)
    body = clean_queue_field(meeting_body)
    date = valid_queue_date(date) or ""
    if title or date or body:
        cols = [
            meeting_url,
            clean_queue_field(source_url),
            clean_queue_field(gov_id) if EMIT_GOV_ID_IN_QUEUE_LINES else "",
            title,
            date,
            body,
        ]
        while len(cols) > 1 and not cols[-1]:
            cols.pop()
        line = "\t".join(cols)
    elif gov_id and EMIT_GOV_ID_IN_QUEUE_LINES:
        line = f"{meeting_url}\t{source_url or ''}\t{gov_id}"
    elif source_url and source_url != meeting_url:
        line = f"{meeting_url}\t{source_url}"
    else:
        line = meeting_url
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    with queue_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return True


def append_deferred_line(
    meeting_url: str,
    *,
    source_url: str = "",
    gov_id: str = "",
    jurisdiction: str = "",
    duration_seconds: Optional[float] = None,
    title: str = "",
    deferred_path: Path = TIER3_LONG_MEETINGS_DEFERRED_FILE,
) -> bool:
    """Parks a long (over DEFER_OVER_SECONDS) tier-3 candidate in
    `tier3_long_meetings_deferred.txt` instead of the real queue, in the
    file's own real column order (confirmed against its current rows):
    `url\\tsource_url\\tgov_id\\tjurisdiction\\tduration\\ttitle`, blanks
    allowed for any column but the url and duration. Dedupe-checked
    against the file's current URLs (by `canonical_video_key()`, WO-937 --
    same reasoning as `append_queue_line()`), append-only, writes the
    file's own header comment only when the file doesn't exist yet.
    Returns True only when a new line was actually written."""
    if _dedupe_key(meeting_url) in _existing_keys(deferred_path):
        return False
    duration = _format_hms(duration_seconds) if duration_seconds is not None else ""
    line = "\t".join(
        [
            meeting_url,
            source_url or "",
            gov_id or "",
            jurisdiction or "",
            duration,
            (title or "").replace("\t", " "),
        ]
    )
    is_new = not deferred_path.exists()
    deferred_path.parent.mkdir(parents=True, exist_ok=True)
    with deferred_path.open("a", encoding="utf-8") as f:
        if is_new:
            f.write(DEFERRED_FILE_HEADER)
        f.write(line + "\n")
    return True


def _read_pin_keys(pins_path: Path) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    if pins_path.exists():
        with pins_path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                keys.add((r.get("tenant_host", ""), r.get("match", "")))
    return keys


def write_pin_row(
    *,
    host: str,
    match: str,
    gov_id: str,
    strength: str = "fallback",
    source: str = "",
    evidence: str = "",
    pins_path: Path = TENANT_OVERRIDES_CSV,
) -> bool:
    """Appends one `tenant_overrides.csv` pin, deduped against the file's
    current (tenant_host, match) pairs -- the same key every existing
    finish script's own `_apply_pin_row()`/`_write_pin()` already checks.
    Returns True only when a new row was actually written. A blank
    `host`/`gov_id` is refused outright. A blank `match` is refused only
    on a `MULTI_GOV_HOSTS` host (WO-210's rule -- a blank match there
    keys every unidentified video on the whole host to one government);
    on an ordinary single-tenant host (a Viebit/Cablecast/TelVue
    subdomain, one government per tenant) a blank match is exactly what
    the loader (`registry._load_tenant_overrides()`) already accepts and
    every existing single-tenant pin in the committed file already uses
    (`delano.viebit.com,,us:place:2715454,...`) -- found live 2026-09-12
    (WO-307) when this function silently refused to pin a real
    already-queued single-tenant Viebit government (buffalo.viebit.com)
    for exactly this reason."""
    if not host or not gov_id:
        return False
    if not match and is_multi_gov_host(host):
        return False
    if match and match_shape_problem(host, match):
        # WO-924: a dead-shape pin (`vimeo:<id>`) can never match a real URL.
        return False
    existing = _read_pin_keys(pins_path)
    if (host, match) in existing:
        return False
    is_new = not pins_path.exists()
    pins_path.parent.mkdir(parents=True, exist_ok=True)
    with pins_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=PIN_CSV_FIELDS, lineterminator="\n")
        if is_new:
            writer.writeheader()
        writer.writerow(
            {
                "tenant_host": host,
                "match": match,
                "gov_id": gov_id,
                "strength": strength or "fallback",
                "source": source or "",
                "evidence": evidence or f"tier-3 probe accept, gov_id={gov_id}",
            }
        )
    return True


def parse_pin_row(pin_row: Optional[str]) -> Optional[dict]:
    """Parses the pipe-delimited `host|match|gov_id|strength|source|
    evidence` shape the newer access-ladder sweeps write (WO-183/WO-191/
    WO-216's own `pin_row` CSV column) into the field names
    `write_pin_row()` takes. Returns None for a blank/malformed row (fewer
    than 6 fields, or a blank host/gov_id) rather than raising -- same
    tolerance every existing `_apply_pin_row()`/`_write_pin()` copy
    already has for a malformed row.

    A blank `match` is NOT rejected here (WO-321, 2026-09-12): it is
    exactly the shape a single-tenant host's pin_row legitimately has
    (`bedfordoh.primegov.com||us:county:39035|...` -- one government per
    tenant, no discriminator needed), and `write_pin_row()` already
    accepts a blank match for anything that isn't a `MULTI_GOV_HOSTS`
    host (fixed WO-307 after `buffalo.viebit.com` hit the same gap this
    function still had). Before this fix, a caller going through
    `parse_pin_row()` (unlike one calling `write_pin_row()` directly)
    silently dropped every single-tenant pin with a blank match instead
    of writing it -- `write_pin_row()`'s own multi-gov-host check still
    applies downstream, so a blank match on an actual shared host is
    still refused, just one level down from here.

    WO-150's own pending rows use a different, older
    `key=value;key=value` shape -- not handled here; a caller still
    producing that shape parses it itself and calls `write_pin_row()`
    directly with the parsed fields (see `wo150_finish_tier3.py`)."""
    if not pin_row:
        return None
    parts = pin_row.split("|", 5)
    if len(parts) < 6:
        return None
    host, match, gov_id, strength, source, evidence = parts
    if not host or not gov_id:
        return None
    return {
        "host": host,
        "match": match,
        "gov_id": gov_id,
        "strength": strength,
        "source": source,
        "evidence": evidence,
    }


def cached_verdict(
    meeting_url: str, *, sidecar_path: Path = DEFAULT_SIDECAR_PATH
) -> Optional[ProbeResult]:
    """The most recently-written sidecar row for `meeting_url`, as a
    `ProbeResult`, or None if this URL has never been probed.

    "Most recent" matters because a URL can legitimately appear more than
    once in the append-only sidecar (a re-probe after a platform fix --
    WO-166/WO-205's own extension additions are two real examples) -- the
    last row written is the current understanding, the same way a human
    skimming the CSV from the bottom would read it.

    This is the fix for the bug WO-224 exists to close: every
    `wo1XX_finish_tier3*.py` copy's own "already probed, skipping fetch"
    branch checked only THAT a row existed for this URL, never what its
    verdict WAS -- so a real `accept` sitting in the sidecar from an
    earlier run got treated exactly like a `reject-dead`, silently. Logs
    the cached verdict/reason/duration/probed_at at INFO so a caller (or
    a human reading its output) can see why a candidate skipped the
    network, instead of a bare "skipping fetch"."""
    if not sidecar_path.exists():
        return None
    match = None
    with sidecar_path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("url") == meeting_url:
                match = row
    if match is None:
        return None

    duration_raw = match.get("duration_seconds")
    size_raw = match.get("size_bytes")
    result = ProbeResult(
        url=match["url"],
        platform=match.get("platform") or None,
        probe_method=match.get("probe_method") or None,
        duration_seconds=float(duration_raw)
        if duration_raw not in (None, "")
        else None,
        date=match.get("date") or None,
        size_bytes=int(size_raw) if size_raw not in (None, "") else None,
        verdict=match.get("verdict", ""),
        reason=match.get("reason") or None,
        probe_seconds=float(match.get("probe_seconds") or 0.0),
        over_nine_minutes=match.get("over_nine_minutes") == "1",
        chosen=match.get("chosen") == "1",
    )
    logger.info(
        "cached_verdict: %s -- verdict=%s reason=%r duration=%ss probed_at=%s (sidecar=%s)",
        meeting_url,
        result.verdict,
        result.reason,
        result.duration_seconds,
        match.get("probed_at", ""),
        sidecar_path.name,
    )
    return result


@dataclass
class FinishOutcome:
    """What `finish_candidate()` actually did with one tier-3 candidate."""

    probe: ProbeResult
    used_cache: bool
    # "queued" | "already-queued" | "deferred" | "already-deferred" |
    # "skipped-deferred" (an accept verdict, but the URL is a deliberate
    # deferred-file removal -- never re-added) | "rejected"
    action: str
    queued: bool = False
    deferred: bool = False
    pinned: bool = False


async def finish_candidate(
    meeting_url: str,
    *,
    video_url: Optional[str] = None,
    source_url: Optional[str] = None,
    platform: Optional[str] = None,
    video_format: Optional[str] = None,
    gov_id: str = "",
    jurisdiction: str = "",
    title: str = "",
    pin: Optional[dict] = None,
    sidecar_path: Path = DEFAULT_SIDECAR_PATH,
    queue_path: Path = TIER3_QUEUE_FILE,
    deferred_path: Path = TIER3_LONG_MEETINGS_DEFERRED_FILE,
    pins_path: Path = TENANT_OVERRIDES_CSV,
    caller: str = "",
) -> FinishOutcome:
    """The one place a tier-3 finish step should turn a probe verdict --
    fresh or cached -- into a queue line, a deferred-file line, or
    nothing. See this module's "WO-224 shared finish step" section
    docstring above for the bug this replaces.

    1. Uses `cached_verdict()` when the sidecar already has a row for
       `meeting_url`, instead of re-probing (and re-spending a real
       network request against a host we've already learned the answer
       for -- the same "politely" reasoning CLAUDE.md gives for host
       delays). Otherwise probes fresh via `probe_queue_entry()` and
       appends the result to the sidecar, exactly like every existing
       finish script already does on a cache miss.
    2. `reject-dead`/`reject-short`: nothing queued, pinned, or deferred.
       `probe.reason` already carries why.
    3. `accept`/`flag-long`:
       - `meeting_url` already sits in the real queue file (by
         `is_queued()`, WO-937) -> `action="already-queued"` immediately,
         before either check below. Without this, a meeting already
         queued by an earlier sweep, re-probed by a later one and found
         to run over 90 minutes, fell straight into the duration check
         below and was deferred instead of recognized as already-queued
         -- a real duplicate (one line in the queue, a second in the
         deferred file, for the same meeting; Yachats city, OR,
         confirmed live WO-290, see BACKLOG_DONE.md's WO-290 entry).
       - `meeting_url` already sits in the deferred file -> stays out of
         the queue entirely (`action="skipped-deferred"`) -- a line
         removed there on purpose stays removed (WO-212's rule), even if
         a fresh/cached verdict would otherwise queue it.
       - `probe.duration_seconds` is over `DEFER_OVER_SECONDS` (90
         minutes) -> parked in the deferred file instead of the queue
         (WO-205/WO-212's rule) rather than queued now and swapped out
         later.
       - otherwise -> queued (`append_queue_line()`, no-op if already
         queued) and, if `pin` was given, pinned (`write_pin_row()`,
         no-op if that (host, match) is already pinned).
    """
    cached = cached_verdict(meeting_url, sidecar_path=sidecar_path)
    used_cache = cached is not None
    if cached is not None:
        result = cached
    else:
        result = await probe_queue_entry(
            meeting_url,
            video_url=video_url,
            source_page_url=source_url,
            platform=platform,
            video_format=video_format,
        )
        append_probe_row(sidecar_path, result, caller=caller)

    if result.verdict not in _ACCEPT_VERDICTS:
        return FinishOutcome(probe=result, used_cache=used_cache, action="rejected")

    if is_queued(meeting_url, queue_path=queue_path):
        return FinishOutcome(
            probe=result, used_cache=used_cache, action="already-queued"
        )

    if is_deferred(meeting_url, deferred_path=deferred_path):
        return FinishOutcome(
            probe=result, used_cache=used_cache, action="skipped-deferred"
        )

    duration = result.duration_seconds or 0.0
    if duration > DEFER_OVER_SECONDS:
        deferred = append_deferred_line(
            meeting_url,
            source_url=source_url or "",
            gov_id=gov_id,
            jurisdiction=jurisdiction,
            duration_seconds=result.duration_seconds,
            title=title,
            deferred_path=deferred_path,
        )
        return FinishOutcome(
            probe=result,
            used_cache=used_cache,
            action="deferred" if deferred else "already-deferred",
            deferred=deferred,
        )

    queued = append_queue_line(
        meeting_url, source_url, gov_id=gov_id, queue_path=queue_path
    )
    pinned = False
    if pin:
        pinned = write_pin_row(
            host=pin.get("host", ""),
            match=pin.get("match", ""),
            gov_id=pin.get("gov_id") or gov_id,
            strength=pin.get("strength") or "fallback",
            source=pin.get("source") or caller,
            evidence=pin.get("evidence") or "",
            pins_path=pins_path,
        )
    return FinishOutcome(
        probe=result,
        used_cache=used_cache,
        action="queued" if queued else "already-queued",
        queued=queued,
        pinned=pinned,
    )

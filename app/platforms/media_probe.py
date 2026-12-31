"""ffmpeg/ffprobe wrappers for on-demand transcription: probing a source
media URL's real duration, and extracting one chunk's audio at a time.

Lives under app/platforms/ (not worker/) even though only the transcription
feature uses it today, specifically so BOTH app/main.py's synchronous
feasibility check (probe_duration only -- needs to run inline in a normal
request/response) and worker/main.py's chunk processing (both functions)
can import it without app/ ever depending on worker/ -- the dependency
direction stays one-way (worker -> app/platforms), matching every other
adapter here. Real, concrete deploy implication: the resolver service now
needs ffmpeg/ffprobe available too, not just the worker (see render.yaml).

Real, confirmed risk this works around: a bare `curl` to Granicus's own
media CDN (archive-stream.granicus.com) returned a 403 this session (see
BACKLOG_DONE.md's Fountain Valley entry) while a real browser succeeded --
almost certainly bot/hotlink protection, not a broken stream. `_realistic_
headers()` sends a real desktop User-Agent plus a Referer pointing at the
source page's own origin, which ffmpeg/ffprobe support natively via
`-headers`. Verify this actually clears that specific known-403 URL before
trusting it against any other platform's CDN -- unconfirmed whether
CivicClerk/eScribe/CA Legislature enforce anything similar.
"""

import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urljoin, urlparse

import aiohttp

from .models import VideoSegment

logger = logging.getLogger("rtr_deeplink.media_probe")

_SUBPROCESS_TIMEOUT_SECONDS = 120

# ffmpeg prints its version banner -- version line, `built with`,
# `configuration:`, and one line per lib -- to *stderr* before it does
# anything, and none of it says a word about why a run failed. Real,
# confirmed cost (BACKLOG.md): a chunk failure on a real 55-chunk
# escribemeetings.com meeting was reported as
# `ffmpeg exited 196: ibavformat 62.12.102 / 62.12.102` -- a truncated
# version-banner line surfacing *as* the error, with the actual cause
# pushed out of the window. Reproduced here 2026-08-22 with the real
# ffmpeg on this machine (8.1.2, whose `libavformat 62. 12.102 / 62.
# 12.102` line matches that string exactly): a failing extraction wrote
# 1,101 bytes of stderr, of which ~630 were banner, so a `[-500:]` tail
# spent nearly half its budget on it and started mid-word.
#
# So: drop banner lines before taking the tail. The tail (not the head) is
# still the right end to keep -- ffmpeg's real diagnosis is its last few
# lines ("HTTP error 404 ...", "Error opening input: Server returned 404
# Not Found") -- there just shouldn't be a version listing competing for
# the space.
#
# Worth recording alongside it, since it makes these reports readable:
# **ffmpeg exit 196 is a network timeout on macOS.** ffmpeg returns
# `-errno` for a failed input, truncated to a byte -- 256 - 196 = 60, and
# errno 60 on Darwin is ETIMEDOUT ("Operation timed out"). Same class of
# transient failure as the explicit 120s subprocess timeout below, just
# reported by ffmpeg itself instead of by asyncio.
_FFMPEG_BANNER_LINE = re.compile(
    r"^\s*(?:ffmpeg|ffprobe) version |^\s*built with |^\s*configuration: |"
    r"^\s*lib(?:avutil|avcodec|avformat|avdevice|avfilter|swscale|swresample|postproc)\s+\d"
)


def _stderr_tail(stderr: bytes, limit: int) -> str:
    """The last `limit` characters of ffmpeg/ffprobe stderr that actually
    carry information -- see _FFMPEG_BANNER_LINE's comment above for why
    the banner is stripped first."""
    lines = [
        line
        for line in stderr.decode(errors="replace").splitlines()
        if line.strip() and not _FFMPEG_BANNER_LINE.match(line)
    ]
    return "\n".join(lines)[-limit:].strip()


# WO-936: a real HTTP 5xx from the remote server is a genuinely different
# failure than our own _SUBPROCESS_TIMEOUT_SECONDS firing -- one means
# the origin actually answered (if only to say "I'm broken"), the other
# means nothing ever came back at all. Confirmed real and not just a
# hypothetical distinction: BACKLOG.md's Granicus chunklist.m3u8 entry
# (ffprobe -v verbose, 2026-08-21, Fountain Valley CA clip 607) found
# Granicus's own CloudFront edge hangs 4-6 minutes before returning a
# real 504 -- well past this module's own 120s timeout, so in production
# that specific case always looks like an ordinary timeout first, and the
# 504 that would eventually have arrived is never actually seen (see the
# Standing Decision against raising _SUBPROCESS_TIMEOUT_SECONDS to chase
# it). Classifying this still earns its keep for two narrower reasons:
# (1) a source that fails FASTER than our timeout (a fast-failing 5xx)
# gets the real code recorded in failure_history instead of a generic
# "ffmpeg exited N", and (2) if the timeout is ever revisited, stored
# failures already carry the distinction instead of it being
# re-discovered from scratch, which is exactly what BACKLOG.md's own
# history for this entry already was once.
#
# Two message shapes seen in real, live-captured ffmpeg output (see
# tests/test_media_probe.py's _REAL_BANNER_HEAVY_STDERR, captured against
# a real 404 on cpmedia.azureedge.net): "HTTP error NNN ..." and
# "... Server returned NNN ...". Only 5xx is classified -- a 4xx (bad
# URL, auth, a hotlink block) is already its own clear signal and doesn't
# share this timeout-vs-real-error ambiguity.
_HTTP_5XX_RE = re.compile(r"(?:HTTP error|Server returned)\s+(5\d\d)\b")


def _remote_5xx_status(stderr_tail: str) -> Optional[str]:
    """The real HTTP 5xx status code ffmpeg/ffprobe reported, if its
    stderr actually names one -- None otherwise (including for a 4xx,
    deliberately, see the module comment above)."""
    match = _HTTP_5XX_RE.search(stderr_tail)
    return match.group(1) if match else None


def _classify_nonzero_exit(
    returncode: int, stderr: bytes, *, prefix: str = "ffmpeg"
) -> str:
    """The failure reason string for an ffmpeg/ffprobe run that exited
    non-zero -- shared by every caller below so "did the remote server
    really answer with a 5xx" is classified the same way everywhere,
    rather than reimplemented (and drifting) per call site."""
    stderr_tail = _stderr_tail(stderr, 500)
    remote_status = _remote_5xx_status(stderr_tail)
    if remote_status:
        logger.warning(
            "%s got a real HTTP %s from the remote server (not a timeout, exit %s): %s",
            prefix,
            remote_status,
            returncode,
            stderr_tail,
        )
        detail = f": {stderr_tail}" if stderr_tail else ""
        return (
            f"remote server returned HTTP {remote_status} (a real error "
            f"reply, not a timeout) -- {prefix} exited {returncode}{detail}"
        )
    return (
        f"{prefix} exited {returncode}: {stderr_tail}"
        if stderr_tail
        else f"{prefix} exited {returncode}"
    )


# Below this, a "meeting" is more likely the wrong asset (a preview clip,
# a trailer, an ad) than a real government meeting.
#
# **Lowered 300s -> 60s on 2026-08-23 (WO-46), and now derived from real
# data** -- the previous value was explicitly flagged in this comment as
# arbitrary, and Ryan's review of a day's skipped pages showed it was
# rejecting real meetings wholesale. Every duration below is measured, and
# the real/not-real judgement on each is his, not inferred:
#
#   REAL meetings this gate was rejecting at 300s:
#     265s  blufftonin.portal.civicclerk.com/event/81   Board of Public Works
#     177s  woodstockga.iqm2.com  MeetingID=1622        Mayor and Council
#      86s  buttecoca.portal.civicclerk.com/event/140   Cemetery District
#      53s  berkeleycountysc.iqm2.com MeetingID=4203    County Council special
#   NOT meetings, correctly rejected:
#      50s  gnat.cablecast.tv/.../13707                 an ad
#      39s  cityofsantee.cablecast.tv/.../2096          a community event
#
# The old 300s floor rejected **all four** real meetings. 60s recovers
# three of them and still rejects both confirmed non-meetings.
#
# **Honest limit, and the reason this isn't lowered further:** the two
# classes genuinely overlap at the bottom -- a real 53s council meeting and
# a 50s ad are three seconds apart, so no duration threshold can separate
# them. Berkeley County stays skipped and that is a known, accepted miss,
# not an oversight. Separating those would need a different signal
# (meeting_body, agenda presence, the page's own framing), not a smaller
# number here.
MIN_PLAUSIBLE_MEETING_SECONDS = 60
# Sanity ceiling against a garbage/looping stream reporting a nonsense
# duration -- also arbitrary/tunable.
MAX_PLAUSIBLE_MEETING_SECONDS = 14 * 3600


def is_plausible_meeting_duration(seconds: float) -> bool:
    return MIN_PLAUSIBLE_MEETING_SECONDS <= seconds <= MAX_PLAUSIBLE_MEETING_SECONDS


# A current desktop Chrome. This used to claim Chrome 91 (2021), and
# Cloudflare answered 403 to it on at least one real government recording
# (simpsonville.com, checked 2026-09-25) while a current Chrome got 206. That
# is a "look like a normal browser" request, not a "Verify you are human"
# challenge (CLAUDE.md). The tier-3 queue probe and ffmpeg share this string.
_DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)


# WO-2043 (Ryan approved, 2026-12-18): the Referer every request to Google
# Drive sends. WO-2033 measured it on 2026-12-17, same 1.18 GB file, minutes
# apart: with the government's page as Referer, Drive answered with its
# "Virus scan warning" page (and answered that page's "Download anyway" link
# the same way); with no Referer, or this one, it served the file (206
# video/mp4). Only files over 100 MiB are affected. The warning page is a
# plain confirmation form, not a human check, so this is the request shape
# Drive itself asks for (CLAUDE.md's "politely" rule). Every other host keeps
# the source page's origin.
DRIVE_REFERER = "https://drive.google.com/"
DRIVE_HOSTS = frozenset({"drive.google.com", "drive.usercontent.google.com"})


def is_drive_host(url: str) -> bool:
    """True when `url` is on one of Google Drive's two file hosts."""
    return (urlparse(url).hostname or "").lower() in DRIVE_HOSTS


def referer_for(
    source_page_url: Optional[str], media_url: Optional[str]
) -> Optional[str]:
    """The Referer a request for `media_url` sends: DRIVE_REFERER for a
    Drive host, else the source page's origin with a trailing slash, else
    None (no source page)."""
    if media_url and is_drive_host(media_url):
        return DRIVE_REFERER
    if not source_page_url:
        return None
    page = urlparse(source_page_url)
    if not page.netloc:
        return None
    return f"{page.scheme}://{page.netloc}/"


def realistic_headers(source_page_url: str, media_url: Optional[str] = None) -> str:
    """ffmpeg/ffprobe's -headers value: a single CRLF-joined string, not a
    dict -- their own format, not an HTTP library's. `media_url` only
    changes the Referer for a Google Drive file (WO-2043)."""
    if media_url and is_drive_host(media_url):
        referer = DRIVE_REFERER
    else:
        origin = (
            f"{urlparse(source_page_url).scheme}://{urlparse(source_page_url).netloc}"
        )
        referer = f"{origin}/"
    return f"User-Agent: {_DESKTOP_USER_AGENT}\r\nReferer: {referer}\r\n"


def _ffmpeg_input_header_args(source_page_url: str, media_url: str) -> list[str]:
    """The `-headers ...` pair every ffmpeg/ffprobe call below passes
    before `-i media_url` -- except when `media_url` is a local file path,
    not a real network request, in which case that pair is not merely
    unnecessary but a hard failure: ffmpeg's demuxer for a local file
    doesn't recognize `-headers` as an option at all and exits with
    "Option headers not found. Error opening input file", rather than
    silently ignoring it as harmless the way an HTTP client library might.

    Confirmed live 2026-09-09 (WO-136) the first time a caller
    (scripts/transcribe_backlog_locally.py's YouTube-audio path, which
    downloads via yt-dlp to a local file and then runs that file through
    extract_full_audio() the same way every other platform's whole-audio-
    cache path uses a remote URL) ever passed something other than an
    http(s) URL here -- every existing caller only ever passed a real
    URL, so this gap was invisible until then.
    """
    if media_url.startswith("http://") or media_url.startswith("https://"):
        headers = realistic_headers(source_page_url, media_url)
        # A7: a Zoom recording's MP4 answers only with the session cookies
        # its resolve got (zoom.py's module docstring); sent to that MP4 only.
        if (urlparse(media_url).hostname or "").endswith(".zoom.us"):
            from .zoom import media_cookie_header

            cookie = media_cookie_header(media_url)
            if cookie:
                headers += f"Cookie: {cookie}\r\n"
        return ["-headers", headers]
    return []


async def _run(*args: str, timeout: Optional[float] = None) -> tuple[int, bytes, bytes]:
    """`timeout` defaults to _SUBPROCESS_TIMEOUT_SECONDS (120s, sized for
    pulling a real multi-minute audio chunk off a slow government CDN).
    Callers doing something much smaller can pass their own -- see
    extract_frame(), which grabs a single JPEG and has no business
    holding a subprocess for two minutes."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=timeout or _SUBPROCESS_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, stdout, stderr


async def binary_versions() -> dict[str, Optional[str]]:
    """`{"ffmpeg": "<first line of -version>" | None, "ffprobe": ...}` --
    None meaning "not on PATH here".

    Exists because "is ffmpeg actually installed on service X?" was a real
    open question this repo could only answer for one of its three
    services: render.yaml records a confirmed-live 2026-08-08 ffprobe
    check on the *resolver*, and worker/Dockerfile installs ffmpeg
    explicitly, but the Archive is a plain `runtime: python` service that
    shelled out to no binary at all until the meeting-card frames landed.
    Wired into the Archive's GET /api/health (archive/main.py) so one
    curl against the deployed service settles it, rather than needing a
    Render shell or an inference from "same buildpack, probably".
    """
    out: dict[str, Optional[str]] = {}
    for binary in ("ffmpeg", "ffprobe"):
        try:
            returncode, stdout, _stderr = await _run(binary, "-version", timeout=10)
        except (FileNotFoundError, asyncio.TimeoutError, OSError):
            out[binary] = None
            continue
        if returncode != 0:
            out[binary] = None
            continue
        first_line = stdout.decode(errors="replace").splitlines()[:1]
        out[binary] = first_line[0].strip() if first_line else "present"
    return out


# WO-2091: why the last probe of a URL failed, so a caller that got None can
# record the site's real answer instead of "couldn't read it". In memory
# only, newest 200 kept. Links are cut out: a media URL can carry a token.
_PROBE_ERRORS: dict[str, str] = {}
_URL_RE = re.compile(r"https?://\S+")


def _note_probe_error(media_url: str, reason: str) -> None:
    _PROBE_ERRORS.pop(media_url, None)
    _PROBE_ERRORS[media_url] = _URL_RE.sub("(link)", reason).strip()[:300]
    while len(_PROBE_ERRORS) > 200:
        _PROBE_ERRORS.pop(next(iter(_PROBE_ERRORS)))


def last_probe_error(media_url: str) -> Optional[str]:
    """Why probe_duration() last returned None for `media_url`, or None."""
    return _PROBE_ERRORS.get(media_url)


async def probe_duration(media_url: str, *, source_page_url: str) -> Optional[float]:
    """Real duration of the source media in seconds, or None on any
    failure (unreachable, not real media, ffprobe not installed, etc) --
    callers treat None as "feasibility check failed," never raise past
    this function into a user-facing request."""
    _PROBE_ERRORS.pop(media_url, None)
    try:
        returncode, stdout, stderr = await _run(
            "ffprobe",
            "-v",
            "error",
            *_ffmpeg_input_header_args(source_page_url, media_url),
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            "-i",
            media_url,
        )
    except (FileNotFoundError, asyncio.TimeoutError) as e:
        logger.exception("ffprobe unavailable or timed out for %s", media_url)
        _note_probe_error(
            media_url,
            f"ffprobe timed out after {_SUBPROCESS_TIMEOUT_SECONDS}s"
            if isinstance(e, asyncio.TimeoutError)
            else "ffprobe is not installed",
        )
        return None

    if returncode != 0:
        logger.warning(
            "ffprobe failed (%s) for %s: %s",
            returncode,
            media_url,
            stderr.decode(errors="replace")[:500],
        )
        _note_probe_error(
            media_url, _classify_nonzero_exit(returncode, stderr, prefix="ffprobe")
        )
        return None

    try:
        duration = json.loads(stdout)["format"]["duration"]
        return float(duration)
    except (KeyError, ValueError, json.JSONDecodeError):
        _note_probe_error(media_url, "ffprobe opened the file but found no length")
        return None


async def probe_has_video_stream(
    media_url: str, *, source_page_url: str
) -> Optional[bool]:
    """Whether `media_url` has at least one real video stream ffmpeg could
    pull a frame from -- True, False, or None when the probe itself
    couldn't tell (unreachable, ffprobe not installed, malformed output).
    None is deliberately distinct from False: a probe *failure* says
    nothing about whether a video stream exists, so a caller must not
    treat it as "confirmed audio-only" the way it treats False.

    Built for archive/utils/video_thumbnail.py's extract_and_store(),
    which calls this once a plain `-frames:v 1` extraction has already
    failed, to tell apart two very different reasons: a source that is
    genuinely audio-only (BACKLOG_DONE.md's 2026-08-30 "19 audio-only
    meetings" entry -- real examples include audio hiding inside an
    mp4/m3u8 container on Granicus/IQM2, indistinguishable from a real
    video file by URL or `video_format` alone) versus a transient failure
    (timeout, HTTP error, a genuinely broken stream) that's worth retrying
    later. Only the first case should ever be treated as permanent.

    A second, separate ffprobe call rather than folding this into
    probe_duration()'s existing one: probe_duration() is a much
    higher-traffic function (every transcription feasibility check, not
    just thumbnails) and changing its return shape would ripple through
    every one of those callers for a question only the thumbnail path
    ever needs to ask.
    """
    try:
        returncode, stdout, stderr = await _run(
            "ffprobe",
            "-v",
            "error",
            *_ffmpeg_input_header_args(source_page_url, media_url),
            "-select_streams",
            "v",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            "-i",
            media_url,
        )
    except (FileNotFoundError, asyncio.TimeoutError):
        logger.exception(
            "ffprobe unavailable or timed out probing for a video stream in %s",
            media_url,
        )
        return None

    if returncode != 0:
        logger.warning(
            "ffprobe failed (%s) probing for a video stream in %s: %s",
            returncode,
            media_url,
            stderr.decode(errors="replace")[:500],
        )
        return None

    try:
        streams = json.loads(stdout)["streams"]
    except (KeyError, ValueError, json.JSONDecodeError):
        return None
    return len(streams) > 0


def _clip_pieces(
    duration: float, max_chunk_seconds: Optional[int]
) -> list[tuple[float, float]]:
    """[(offset_within_clip, piece_duration), ...] for one clip.

    One whole-clip piece when the clip already fits (or when no cap is
    given, which is the pre-WO-95 behavior); otherwise fixed
    max_chunk_seconds windows with the last clamped to the remainder --
    deliberately the same shape chunk_start()/chunk_duration() produce
    for the ordinary single-video path, so a sub-split clip and an
    ordinary meeting end up chunked identically.
    """
    if not max_chunk_seconds or duration <= max_chunk_seconds:
        return [(0.0, duration)]
    pieces: list[tuple[float, float]] = []
    offset = 0.0
    while offset < duration:
        pieces.append((offset, min(float(max_chunk_seconds), duration - offset)))
        offset += max_chunk_seconds
    return pieces


async def probe_multi_clip_chunk_plan(
    video_segments: Sequence[VideoSegment],
    *,
    source_page_url: str,
    max_chunk_seconds: Optional[int] = None,
) -> Optional[list[dict]]:
    """Real per-clip durations and meeting-relative cumulative offsets for
    a meeting whose adapter found more than one real video file that
    together make up the whole thing, with no single combined recording
    available (WO-79; `ResolvedMeeting.video_segments`, confirmed so far
    for some Swagit tenants -- see swagit.py). Ordered by each clip's own
    `seq` field (the source's real ordering), not array order.

    Returns a "chunk plan" -- one dict per clip, `{"media_url", "start",
    "duration", "title", "seq"}`, `start` being that clip's cumulative
    offset from the start of the meeting -- for the transcription
    pipeline to use INSTEAD OF the usual fixed chunk_size_seconds windows
    (see worker/main.py's `process_next_chunk()`): each clip becomes
    exactly one chunk, its own real duration as the natural chunk
    boundary, per Ryan's explicit fix direction (BACKLOG.md). Whatever a
    chunk's transcription produces gets shifted by that same `start` via
    `worker/segment_utils.shift_segments()` -- the identical mechanism
    already used to stitch ordinary 900s-window chunks into one
    meeting-relative transcript, just keyed off per-clip boundaries here
    instead.

    All-or-nothing: returns None the moment ANY clip fails to probe
    (unreachable, ffprobe error, non-positive duration) -- a partial plan
    would silently understate the meeting's real duration with no way to
    tell which clip went missing, so a caller falls back to the ordinary
    single-first-clip probe/transcribe path (the pre-WO-79 behavior,
    still honest about the gap via `video_warnings`) rather than risking
    a wrong total. Also returns None for 0 or 1 segments -- callers
    should only reach for this when len(video_segments) > 1, but this is
    defensive rather than assuming that's always checked first.

    **max_chunk_seconds caps an individual clip (WO-95, 2026-09-02).**
    The limitation this replaces was real, was predicted right here, and
    then happened. A clip longer than the cap used to become one single
    chunk of whatever length that clip was, because this path bypasses
    the ordinary chunk_size_seconds windowing entirely. Alamo Area MPO
    (alamoareampo.new.swagit.com/videos/149390, job 1419) produced a
    **2,519-second (42-minute) chunk**, which OOM-killed the 2GB Render
    worker every single time it was claimed -- ~3.6GB projected peak RSS
    against the measured duration/RSS curve in
    _WORKER_DEFAULT_CHUNK_SIZE_SECONDS' own comment below. Because an
    OOM-killed process reports no failure, the claim merely went stale
    after STALE_CLAIM_AFTER and the same chunk was re-claimed -- ~40
    times over 3.5 hours, and it would not have stopped on its own.

    The predicted symptom was a subprocess timeout; the real one was an
    OOM. WO-94's chunk-size reduction could not help, because this path
    never reads chunk_size_seconds at all. Pass the same value
    chunk_size_seconds_for_platform() gives the fixed-window path, and a
    long clip is sub-split into that many windows, each carrying its own
    media_start offset into the clip's file.

    Defaults to None (no cap -- the pre-WO-95 behavior) rather than being
    required, so a caller written against the old shape cannot silently
    get a different plan than it expects. Every real caller passes it.
    """
    if len(video_segments) < 2:
        return None
    ordered = sorted(video_segments, key=lambda s: (s.seq is None, s.seq))
    plan: list[dict] = []
    cursor = 0.0
    for seg in ordered:
        duration = await probe_duration(seg.url, source_page_url=source_page_url)
        if duration is None or duration <= 0:
            logger.warning(
                "Multi-clip chunk-plan probing failed for %s (clip %s, seq %s) "
                "-- abandoning the whole plan, caller falls back to single-clip",
                source_page_url,
                seg.url,
                seg.seq,
            )
            return None
        for media_start, piece in _clip_pieces(duration, max_chunk_seconds):
            plan.append(
                {
                    "media_url": seg.url,
                    # Meeting-relative offset, for shift_segments().
                    "start": cursor,
                    # Offset within THIS clip's own file, for ffmpeg's
                    # -ss. Always 0.0 for a clip that fits the cap, which
                    # is every entry any pre-WO-95 plan contains -- so
                    # consumers read it with .get(..., 0.0) and a plan
                    # already frozen onto a job keeps working unchanged.
                    "media_start": media_start,
                    "duration": piece,
                    "title": seg.title,
                    "seq": seg.seq,
                }
            )
            cursor += piece
    return plan


# The final progress line ffmpeg prints, e.g.
#   size=N/A time=00:01:00.01 bitrate=N/A speed=2.53e+03x
# `time=` there is how much audio was actually DECODED. Verified 2026-09-21
# against real ffmpeg 8.1.2: a decoded 60 s slice reports time=00:01:00.01.
# The sign-less pattern skips ffmpeg's occasional `time=-00:00:00.02`
# warm-up lines and a `time=N/A`, both of which mean "no reading".
_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def _decoded_seconds_from_stderr(stderr_text: str) -> Optional[float]:
    """Seconds of audio ffmpeg says it decoded, from its last `time=`
    progress field. None when there is no such field -- unmeasurable, which
    every caller must treat as "cannot tell", never as "short"."""
    matches = _FFMPEG_TIME_RE.findall(stderr_text)
    if not matches:
        return None
    hours, minutes, seconds = matches[-1]
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


async def _decode_stats(path: Path) -> tuple[bool, Optional[float], Optional[float]]:
    """Runs ffmpeg's own `volumedetect` filter against an already-local
    file (no network involved, just decoding a small mp3 already on
    disk). Returns `(decodable, mean_volume_db, decoded_seconds)`.

    Two genuinely different outcomes, which this deliberately keeps
    apart (they were conflated into a single `None` until 2026-08-21 --
    see extract_chunk_audio()'s docstring for the real Sentry occurrence
    that cost):

    * `(False, None, None)` -- ffmpeg exited non-zero, i.e. it could not
      decode the file *at all*. Since this filter graph fully decodes the
      file and writes nothing (`-f null -`), a non-zero exit here means
      the bytes on disk aren't playable media, full stop.
    * `(True, x, y)` -- ffmpeg decoded the file fine. The volume and/or
      the decoded length were parsed, or one/both weren't (an ffmpeg
      version that words the line differently, an unexpected stderr
      shape): each is None when unparseable. "Decoded but unparseable"
      must not be mistaken for corruption, hence True.

    `decoded_seconds` (WO-935) is the real length of what decoded, read
    from the same run at no extra cost. It is what lets a caller notice a
    chunk that is valid but SHORT -- see `_chunk_is_materially_short()`.

    ffmpeg missing from PATH or timing out also yields `(True, None,
    None)`, on purpose: neither says anything about *the file*, and
    reporting a broken environment as a corrupt chunk would send the
    caller's retry/failure budget after the wrong thing.
    """
    try:
        returncode, _stdout, stderr = await _run(
            "ffmpeg",
            "-i",
            str(path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        )
    except (FileNotFoundError, asyncio.TimeoutError):
        return True, None, None

    if returncode != 0:
        logger.warning(
            "ffmpeg could not decode %s (exit %s): %s",
            path,
            returncode,
            _stderr_tail(stderr, 500),
        )
        return False, None, None

    stderr_text = stderr.decode(errors="replace")
    decoded_seconds = _decoded_seconds_from_stderr(stderr_text)
    for line in stderr_text.splitlines():
        if "mean_volume:" in line:
            try:
                return (
                    True,
                    float(line.split("mean_volume:")[1].strip().split(" ")[0]),
                    decoded_seconds,
                )
            except (IndexError, ValueError):
                return True, None, decoded_seconds
    return True, None, decoded_seconds


async def _mean_volume_db(path: Path) -> tuple[bool, Optional[float]]:
    """`(decodable, mean_volume_db)` -- the original two-value shape of
    `_decode_stats()`, kept because callers and tests read it. See that
    function for the full contract."""
    decodable, mean_volume, _decoded_seconds = await _decode_stats(path)
    return decodable, mean_volume


# WO-935: how many seconds SHORT of the length asked for a chunk may decode
# before it counts as truncated. A chunk can be valid and still short -- the
# first 1000 bytes of a real 12.6 KB mp3 decode cleanly (confirmed with real
# ffmpeg 2026-08-21, see extract_chunk_audio()'s docstring) -- so
# _decode_stats()'s "does it decode at all" check passes it, and Whisper then
# silently transcribes only what survived.
#
# Measured, not guessed. 2026-09-21, real public government media: 14
# sources on 12 hosts (Utah PMN mp3 and mp4, Granicus HLS on 2 hosts and
# Granicus mp4, Sliq HLS, Cablecast HLS on 4 hosts, Invintus mp4, a county
# mp4, Telvue HLS; 0.2 to 6 hours long). For each, one 60-second chunk from
# 40% in and one from the very end, cut with this module's own
# extract_chunk_audio() and decoded with ffmpeg. "Shortfall" is asked-for
# length minus decoded length:
#
#   middle chunks   shortfall -0.05 to 0.00 s   (worst 0.05 s)
#   final chunks    shortfall  0.00 to 1.83 s   (worst 1.83 s; the other 13
#                   sources are all under 0.2 s)
#
# So input-side `-ss` on HLS does NOT make a real chunk's length drift (the
# worry recorded when WO-25 declined this guard), and a final chunk's
# asked-for length (the remaining probed duration) is close to what the audio
# really holds. Even so, a final chunk is not checked at all (see
# `is_final_chunk`): its length depends on the container's duration matching
# its audio, which 14 sources cannot promise for every host. 15 seconds is
# about 8x the worst deviation seen on any chunk and about 300x a middle
# chunk's, so it does not fire on a healthy one, while a chunk missing more
# than 15 s of speech is a real loss.
_SHORT_CHUNK_TOLERANCE_SECONDS = 15.0


# WO-1986: fill holes in the source audio with silence. Some recordings
# are simply missing stretches of audio packets. Without this filter,
# ffmpeg writes the audio it has back to back, so the hole closes up.
# Two things then go wrong:
#
#   1. The chunk comes out shorter than asked, and the WO-935 check above
#      fails it on every try, so the job dies.
#   2. A chunk that passes still has every word after the hole moved
#      earlier, so transcript timestamps and deep links drift.
#
# `aresample=async=1` reads the packet timestamps and inserts silence
# where they jump. `first_pts=0` also pads a hole at the very start of
# the window. Measured 2026-11-26 on the real failing source, job 13281
# (Opa-locka FL, CivicMedia / TikiLive HLS, 3,867 s): 52.6 s of audio
# missing in 14 holes between 1,907 s and 2,029 s. With the old command,
# chunk 4 (1,800 s + 450 s) decoded to 395.9 s and chunk 5 to 435.6 s.
# With this filter, both decoded to 450.0 s, chunks 6-8 were unchanged
# (450.0, 450.0, 266.7 s), and each chunk took 3-5 s. A source with no
# holes gets no silence added, so a healthy chunk is unchanged.
# Limit: ffmpeg itself already closes up a timestamp jump of 10 s or more
# in MPEG-TS (it reads one as a stream discontinuity), so this fills the
# shorter holes only. Every hole on job 13281's source was 8.0 s or less.
_FILL_AUDIO_GAPS_FILTER = "aresample=async=1:first_pts=0"


def _chunk_is_materially_short(
    requested_seconds: float, decoded_seconds: Optional[float]
) -> bool:
    """True when a chunk decoded more than `_SHORT_CHUNK_TOLERANCE_SECONDS`
    shorter than the length that was asked for. An unmeasurable decoded
    length (None) is never "short" -- no reading is not a finding."""
    if decoded_seconds is None or requested_seconds <= 0:
        return False
    return requested_seconds - decoded_seconds > _SHORT_CHUNK_TOLERANCE_SECONDS


def _short_chunk_reason(requested_seconds: float, decoded_seconds: float) -> str:
    return (
        "ffmpeg reported success but the output is only "
        f"{decoded_seconds:.0f}s of the {requested_seconds:.0f}s asked for "
        "(likely truncated)"
    )


# Real, confirmed threshold, not guessed: a known-good real meeting
# (Boulder County, CO) measures ~-20dB mean_volume on its extracted mono
# audio; a real, confirmed-broken one (Port Coquitlam, BC, 2025-02-18
# Committee of Council Meeting -- see BACKLOG_DONE.md) measures ~-44 to
# -46dB after the same plain `-ac 1` mono downmix, because its source's
# left/right channels are near-exact phase-inverted copies of each other
# -- summing them (the standard stereo->mono average) destructively
# cancels the real signal into near-silence/noise, which is what fed
# faster-whisper the near-silent audio it then hallucinated wildly on
# (confirmed by transcribing that same real audio three ways: the
# standard mono downmix produced nonsense, while either individual
# channel alone -- both measuring ~-15.7dB, and their *difference*
# measuring ~-10.4dB, the signature of near-perfect phase inversion --
# produced a clean, coherent real transcript of the actual meeting).
# -38dB sits with real margin on both sides of that ~-20 vs. ~-45 gap --
# comfortably below genuinely-quiet-but-real speech (soft-spoken
# officials, a distant mic) while still well above the confirmed
# phase-cancellation case.
_SUSPICIOUSLY_QUIET_MEAN_VOLUME_DB = -38.0


# WO-2041: the audio choices a quiet result is retried with. The default
# is the plain mono downmix of the track ffmpeg picks by itself. The left
# channel alone undoes phase cancellation (Port Coquitlam above; New
# Berlin WI, cpmedia.azureedge.net/newberlinwi/983050c281.mp4, measured
# 2026-12-18 from the office Mac: averaged mix -91.0 dB, each channel
# -33.8 dB at 300 s). `-map 0:a:N` reads another audio track: Chabot-Las
# Positas CCD (reflect-chabot.cablecast.tv/store-5/18519-Clip0012-v2/
# vod.mp4) has two stereo tracks, and the first is digital silence
# (-91.0 dB at 1,500 s) while the second carries the meeting (-29.2 dB).
_MONO_DOWNMIX_ARGS = ("-af", _FILL_AUDIO_GAPS_FILTER, "-ac", "1")
_LEFT_CHANNEL_ARGS = ("-af", f"pan=mono|c0=c0,{_FILL_AUDIO_GAPS_FILTER}")

# A replacement must read this much louder than the quiet result, the
# same margin the per-chunk left-channel retry has always used: a
# genuinely quiet source is no louder on one channel or another track.
_LOUDER_BY_DB = 10.0

# The short loudness check for a whole-file pull: this many seconds, a
# third of the way in (a meeting's first minutes are often pre-roll).
_VARIANT_SAMPLE_SECONDS = 60.0


def _track_args(n: int, *, left: bool = False) -> tuple[str, ...]:
    return ("-map", f"0:a:{n}", *(_LEFT_CHANNEL_ARGS if left else _MONO_DOWNMIX_ARGS))


async def probe_audio_tracks(
    media_url: str, *, source_page_url: str
) -> tuple[list[int], Optional[float]]:
    """`(channel count of each audio track, duration in seconds)` from one
    ffprobe call. `([], None)` when ffprobe cannot read the file; the
    duration is None when ffprobe gives none, a channel count 0 when it
    gives none."""
    try:
        returncode, stdout, _stderr = await _run(
            "ffprobe",
            "-v",
            "error",
            *_ffmpeg_input_header_args(source_page_url, media_url),
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index,channels:format=duration",
            "-of",
            "json",
            "-i",
            media_url,
        )
    except (FileNotFoundError, asyncio.TimeoutError):
        return [], None
    if returncode != 0:
        return [], None
    try:
        data = json.loads(stdout)
    except (ValueError, json.JSONDecodeError):
        return [], None
    channels = [int(st.get("channels") or 0) for st in data.get("streams") or []]
    try:
        duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    return channels, duration


def _audio_variants(
    track_channels: Sequence[int], *, include_left: bool
) -> list[tuple[str, ...]]:
    """The choices to try after a quiet mono downmix, in order: the left
    channel of ffmpeg's own track pick (`include_left`), then -- only when
    the file has more than one audio track -- every OTHER track's mono
    downmix and left channel (a second track can be phase-cancelled too).
    ffmpeg's own pick is the track with the most channels, the first on a
    tie, so that one is skipped: it is what was already read."""
    variants = [_LEFT_CHANNEL_ARGS] if include_left else []
    if len(track_channels) > 1:
        default = max(range(len(track_channels)), key=lambda n: (track_channels[n], -n))
        for n in range(len(track_channels)):
            if n != default:
                variants += [_track_args(n), _track_args(n, left=True)]
    return variants


async def _first_louder_variant(
    media_url: str,
    variants: Sequence[tuple[str, ...]],
    *,
    start: float,
    duration: float,
    source_page_url: str,
    quiet_db: float,
    work_dir: Path,
) -> Optional[tuple[tuple[str, ...], float, Path]]:
    """Cut [start, start+duration) per variant, in order, and return
    `(args, mean_volume_db, path)` for the first one that reads more than
    _LOUDER_BY_DB above `quiet_db`, or None when none does. Each cut is an
    ordinary input-side-seek chunk extraction; a failed cut is skipped.
    First, not loudest, so a rescued chunk costs as few cuts as it can."""
    for i, args in enumerate(variants):
        path = work_dir / f"variant_{i}.mp3"
        ok, _reason, _ = await _extract_chunk_once(
            media_url,
            start=start,
            duration=duration,
            source_page_url=source_page_url,
            out_path=path,
            audio_args=args,
        )
        if not ok:
            continue
        decodable, volume, _seconds = await _decode_stats(path)
        if decodable and volume is not None and volume > quiet_db + _LOUDER_BY_DB:
            return args, volume, path
    return None


# Real, confirmed ffmpeg bug (WO-45, 2026-08-23): on an HLS master
# playlist whose audio is a SEPARATE fMP4 rendition addressed by
# `#EXT-X-MAP` + `#EXT-X-BYTERANGE` (Cablecast's newer "store-N"
# packaging -- `#EXT-X-MEDIA:TYPE=AUDIO,URI="1080p_audio.m3u8"`), an
# input-side `-ss` lands ffmpeg somewhere it then reads nothing from.
# It still exits 0 and writes a ~224-byte file with no decodable audio
# frame in it. Measured against a real failing production source
# (job 692, portagemi.cablecast.tv/internetchannel/show/304), running
# this module's own argv:
#
#   ffmpeg        -ss 0        -ss 900         -ss 1800
#   5.1.9  (Archive)  225B bad     225B bad        --
#   7.1.5  (workers)  3.6MB ok     224B bad        224B bad
#   8.1.2             3.6MB ok     3.6MB ok        --
#
# 7.1.5 is what the workers actually run today, and it matches
# production exactly: chunk 0 (which needs no seek) always succeeds and
# every later chunk fails, three times, until the job's consecutive-
# failure budget is spent. 33+ jobs died this way on 2026-08-23 alone.
#
# Only ffmpeg 8.x fixes it, and Debian trixie ships 7.1.5 with nothing
# newer in trixie-backports -- so this is not something a base-image
# bump can currently resolve (an earlier version of BACKLOG.md's
# thumbnail entry proposed exactly that; it would not have worked).
#
# What DOES work, measured on 7.1.5 against the same source: moving
# `-ss` to AFTER `-i` (output-side seek). It decodes and discards
# everything up to the target rather than seeking, so it costs real
# time -- ~22s to reach 3600s, i.e. roughly 164x realtime -- but it
# produces a correct, decodable chunk. At that rate the existing 120s
# _SUBPROCESS_TIMEOUT_SECONDS covers a skip of ~5 hours before the
# retry simply times out and we report the original failure, which
# makes this self-limiting rather than something needing its own budget
# (and BACKLOG.md has a standing decision against raising that timeout).
#
# Two cheaper alternatives were tested on the same source and rejected:
# pointing ffmpeg at the audio rendition playlist directly still yields
# 224 bytes, and `-noaccurate_seek` still yields 224 bytes. Pointing it
# at the underlying `1080p_audio.mp4` *does* work and is fast (4s at
# 900s), but requires walking master -> audio rendition -> EXT-X-MAP to
# discover that filename, which is specific to how Cablecast packages
# its VOD. The output-side retry is packaging-agnostic and costs
# nothing on the happy path, so it wins.
async def _extract_chunk_once(
    media_url: str,
    *,
    start: float,
    duration: float,
    source_page_url: str,
    out_path: Path,
    output_side_seek: bool = False,
    audio_args: Sequence[str] = (),
) -> tuple[bool, Optional[str], bool]:
    """One audio-chunk extraction attempt. Returns
    (ok, reason, worth_seek_retry).

    `audio_args` (WO-2041) replaces the default mono downmix with another
    track/channel choice -- see _audio_variants().

    `output_side_seek` moves `-ss` after `-i`; see the block comment
    above for why that is the fallback and what it costs.

    `worth_seek_retry` marks a failure whose shape is consistent with a
    broken seek -- a non-zero exit, an exit-0 file that's empty, or an
    input-side timeout (see that branch's own comment; it was excluded
    until WO-53 and that exclusion was the whole bug) -- as opposed to
    one where retrying differently really is pointless: a missing
    binary, or a timeout on the output-side attempt itself. The caller
    adds one more case that only it can see: an exit-0, non-empty file
    that turns out to be undecodable, which is the exact shape the seek
    bug produces.

    **Worst-case wall time matters here**, because two attempts can now
    each hit _SUBPROCESS_TIMEOUT_SECONDS. That caps one chunk's
    extraction at 2 x 120s, and archive/db/crud.py's STALE_CLAIM_AFTER
    (5 minutes) is what a chunk must finish inside before another worker
    may reclaim the job -- its own comment calls 5 minutes "comfortably
    longer than a single chunk should ever legitimately take". Two
    timeouts back to back mean no transcription happens at all (the
    chunk failed), so that path is 240s and fits. The path that does
    both -- timeout, then a *successful* retry, then Whisper -- is the
    one to watch: 120s + ~13s measured + transcription. If
    _SUBPROCESS_TIMEOUT_SECONDS is ever raised (BACKLOG.md has a
    standing decision against it), re-check this arithmetic first.
    """
    seek_before = () if output_side_seek else ("-ss", str(start))
    seek_after = ("-ss", str(start)) if output_side_seek else ()
    try:
        returncode, _stdout, stderr = await _run(
            "ffmpeg",
            "-y",
            *_ffmpeg_input_header_args(source_page_url, media_url),
            *seek_before,
            "-i",
            media_url,
            *seek_after,
            "-t",
            str(duration),
            "-vn",
            *(audio_args or _MONO_DOWNMIX_ARGS),
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
            str(out_path),
        )
    except FileNotFoundError:
        logger.exception("ffmpeg not found extracting %s @ %ss", media_url, start)
        return False, "ffmpeg not found on PATH", False
    except asyncio.TimeoutError:
        logger.exception("ffmpeg timed out extracting %s @ %ss", media_url, start)
        return (
            False,
            f"ffmpeg timed out after {_SUBPROCESS_TIMEOUT_SECONDS}s (source likely slow or rate-limited)",
            # An input-side timeout IS worth the output-side retry (WO-53,
            # 2026-08-25). WO-45 returned False here on the reasoning that
            # a timeout has already spent the whole budget, so trying
            # again is pointless. That is wrong whenever the fallback has
            # a different *cost structure* rather than being another roll
            # of the same dice -- and here it does. Measured on ffmpeg
            # 7.1.5 against a real failing production source (job 863,
            # cerritos.cablecast.tv/show/372, chunk 1 @ 900s):
            #
            #   master playlist, input-side  -ss   1084s  ->  224B, bad
            #   master playlist, output-side -ss     13s  ->  3.6MB, good
            #
            # Input-side seeking on this packaging degenerates into
            # pulling the whole 1080p stream and discarding it (`-vn`);
            # output-side decodes and discards, which is ~80x faster here.
            # So the timeout was not "we ran out of time", it was "this
            # approach cannot work on this source" -- exactly the case the
            # retry exists for, and it was the one shape excluded from it.
            #
            # Only on the input-side attempt. A timeout on the *output*-
            # side attempt means genuinely too slow, and re-running the
            # identical command would just burn another full budget.
            not output_side_seek,
        )

    if returncode != 0:
        logger.warning(
            "ffmpeg extraction failed (%s) for %s @ %ss: %s",
            returncode,
            media_url,
            start,
            _stderr_tail(stderr, 500),
        )
        return (
            False,
            _classify_nonzero_exit(returncode, stderr),
            True,
        )
    if not (out_path.exists() and out_path.stat().st_size > 0):
        return False, "ffmpeg reported success but produced no audio output", True
    return True, None, False


# --- Whole-file audio, for sources where seeking is the expensive part ---

# One sequential read of a whole meeting, so it cannot use the per-chunk
# budget. Deliberately NOT a bump of _SUBPROCESS_TIMEOUT_SECONDS
# (BACKLOG.md has a standing decision against that, and this is a
# different operation with a different cost model).
#
# Sized from an end-to-end measurement, and the first attempt at sizing it
# was wrong in an instructive way. Reasoning from transfer alone -- the
# largest ChampDS file seen is 672MB (wilkesconc/41) at a measured ~4MB/s,
# so ~168s -- gave 180s. The real run took **199s** for oakhilltn/50
# (502MB, 6733s), because the mp3 encode of nearly two hours of audio is
# not free either. A budget derived from the download alone would have
# killed the very file it was sized for.
#
# The ceiling used to be STALE_CLAIM_AFTER, not ffmpeg: this runs inside
# a claim that must also transcribe afterwards, so a long download risked
# the job being reclaimed mid-flight. **WO-57's claim heartbeat removed
# that ceiling** -- a working worker now refreshes its own claim -- so
# this is sized on the media instead. 360s covers the largest ChampDS
# file seen (672MB, wilkesconc/41) with real margin at the measured
# ~4MB/s, where 240s would have been marginal for it.
#
# Note this figure comes from Docker-on-a-Mac against a residential
# connection; Render's egress is very likely faster, so the margin in
# production should be wider than it looks here. Same measurement
# asymmetry CLAUDE.md already flags for yt-dlp.
_FULL_AUDIO_TIMEOUT_SECONDS = 360


# The non-Granicus default for any caller whose Whisper work runs under
# the cloud worker's 2GB Render plan. Measured 2026-09-01 (WO-94) with
# the same method and the same real source as the original 2026-08-08
# sizing curve in BACKLOG_DONE.md's "Render worker plan sizing" entry
# (Fountain Valley Granicus clip 607, "tiny"/int8, one model per
# process) -- but against the CURRENT engine settings, which that
# original curve predates:
#
#     chunk    peak RSS
#      300s      834MB
#      450s      977MB
#      900s     1588MB
#      900s     1274MB   (word_timestamps=False -- what 900s was sized against)
#
# word_timestamps=True (added 2026-08-18, PR #216, to fix vad_filter's
# own segment-merging bug) costs +314MB/+25% at 900s, and nobody
# re-measured after it landed. That ate the ~600MB margin `standard`
# (2GB) was chosen for: a fresh process leaves ~410MB at 900s, and the
# real long-lived worker's steady-state baseline runs 400-600MB rather
# than a fresh process's ~300MB, leaving effective headroom around
# 200MB. Two real OOM kills on rtr-transcription-worker-2 on 2026-09-01
# (Render: "Ran out of memory (used over 2GB)"), both while a 900s-chunk
# job was claimed. 450s restores >1GB of margin for free. Upgrading the
# plan instead was considered and declined -- 2 CPU/4GB is $85/mo
# against $25/mo (checked live 2026-09-01), and the CPU half of that is
# the expensive way to buy throughput next to another $25 worker.
_WORKER_DEFAULT_CHUNK_SIZE_SECONDS = 450

# What the non-Granicus default was before WO-94, and still is for a
# caller that does NOT run under that 2GB ceiling -- today only
# scripts/transcribe_backlog_locally.py, on a Mac with real RAM to spare
# (see its own module docstring). Kept as its own constant rather than
# deleted because the two values encode two genuinely different
# constraints, and only one of them is about memory: fewer, larger
# chunks means fewer ffmpeg calls per meeting, which is the better trade
# wherever RAM isn't the binding limit.
_UNCONSTRAINED_DEFAULT_CHUNK_SIZE_SECONDS = 900
# Granicus-specific: measured 2026-08-25 (see BACKLOG_DONE.md's "Granicus
# timeouts are a CDN cache-fill cost"). All Granicus tenants share one
# media host (archive-stream.granicus.com, Wowza on-demand repackaging
# behind CloudFront), and 24 of 24 real Granicus chunk failures over 3
# days were ffmpeg timeouts on cold CDN fill -- the only platform at
# 100%. Cost scales linearly with chunk duration (four fresh assets, one
# per data point: 900s->108s, 450s->61s, 300s->49s, 150s->31s); the
# worst cold rate measured anywhere was 0.29 s/s (jaxcityc), at which a
# 300s chunk costs ~87s and fits under _SUBPROCESS_TIMEOUT_SECONDS
# (120s) while a 450s chunk (~130s) does not. Chosen against that worst
# observed rate, not the median, since cold cost varies ~2.5x across
# assets/times for reasons still uncontrolled. Whisper time is
# unaffected: transcription (not the CDN fetch) dominates a chunk and is
# proportional to audio duration, so 3x the chunks is ~the same total
# work, just in smaller units that each fit the timeout budget.
_GRANICUS_CHUNK_SIZE_SECONDS = 300


def chunk_size_seconds_for_platform(
    platform: str, *, memory_constrained: bool = True
) -> int:
    """The chunk size (seconds) to use when creating a transcription job
    for this platform -- shared by app/main.py's on-demand request path
    and worker/main.py's auto-generation path so both stay in sync (see
    each call site's own "must match" comment, which now points here
    instead of duplicating the value).

    **Two independent constraints decide this, which is why there are two
    non-Granicus defaults rather than one (WO-94, 2026-09-01):**

    * Granicus's 300s is a *timeout* constraint -- the shared 120s
      `_SUBPROCESS_TIMEOUT_SECONDS` bounds the ffmpeg fetch, not the
      transcription -- so it binds every caller wherever the Whisper work
      actually runs. `memory_constrained` deliberately does not affect
      it.
    * The non-Granicus default is a *memory* constraint, and binds only
      where faster-whisper runs under the cloud worker's 2GB Render plan.
      `memory_constrained=False` opts out and keeps the original 900s.

    **"Creates the job" and "runs the transcription" are not the same
    caller, and it's the second one this parameter is about.**
    scripts/bulk_queue_transcription_backlog.py only ever writes queue
    rows -- the Whisper work happens on whichever cloud worker later
    claims the chunk -- so it is memory-constrained like any other job
    creator and must NOT pass False. The one real caller that legitimately
    does is scripts/transcribe_backlog_locally.py, which runs its own
    Whisper on a Mac and never touches the worker.

    Changing either value is safe against in-flight work and cannot move
    an existing timestamp: the chosen value is frozen onto the
    TranscriptionJob row at creation (see app/main.py's own comment above
    its create-job call), and worker/main.py reads it back from the claim
    rather than re-deriving it here, so every job stays internally
    consistent with the size it was created under.
    """
    if platform == "granicus":
        return _GRANICUS_CHUNK_SIZE_SECONDS
    if memory_constrained:
        return _WORKER_DEFAULT_CHUNK_SIZE_SECONDS
    return _UNCONSTRAINED_DEFAULT_CHUNK_SIZE_SECONDS


async def probe_duration_and_chunk_plan(
    result,
    *,
    source_page_url: str,
    max_chunk_seconds: Optional[int] = None,
) -> tuple[Optional[float], Optional[list[dict]]]:
    """(whole-meeting duration, chunk plan or None) for a resolved meeting.

    The one decision every job-creation path has to make and must not get
    wrong: a multi-clip meeting's real duration is the SUM of its clips,
    not the length of `result.video_url`, which is only the first one.
    Getting that wrong doesn't fail -- it silently creates a job covering
    a fraction of the meeting.

    Lives here rather than in any one caller because that is exactly what
    went wrong (WO-98, 2026-09-03): the logic was written inline in
    app/main.py, worker/main.py and scripts/transcribe_backlog_locally.py,
    and scripts/bulk_queue_transcription_backlog.py -- the script most
    likely to be pointed at a backlog in bulk -- never grew a copy at all.
    It probed `result.video_url` directly, so every multi-clip meeting it
    queued got a first-clip-only job. Same class of drift as WO-64's, and
    the same remedy: one definition, in the module both services already
    import.

    Falls back to the ordinary single-clip probe whenever a plan can't be
    built -- probe_multi_clip_chunk_plan() is all-or-nothing, and a probe
    failure on one clip must not turn an otherwise-transcribable meeting
    into a hard error. Returns (None, None) if there is nothing to probe.
    """
    if len(result.video_segments or []) > 1:
        plan = await probe_multi_clip_chunk_plan(
            result.video_segments,
            source_page_url=source_page_url,
            max_chunk_seconds=max_chunk_seconds,
        )
        if plan:
            return plan[-1]["start"] + plan[-1]["duration"], plan
    media_url = transcription_media_url(result)
    if not media_url:
        return None, None
    duration = await probe_duration(media_url, source_page_url=source_page_url)
    return duration, None


def transcription_media_url(result) -> Optional[str]:
    """The URL a transcription path should pull audio from:
    `server_media_url` when there is one -- media only a server-side
    request with the source page's Referer can read (WO-1045, ChampDS's
    VOD2 stream; see models.py) -- else the playable `video_url`.

    The stream wins even when a `video_url` exists (WO-1052): ChampDS is
    the only adapter that sets both, and its MP4 is often unreadable in
    our timeouts when the file's index sits at the end (see champds.py's
    WO-1052 note for the measurements). Every job-creation path (the
    resolver's submit route, the cloud worker, the local script, the
    queue probe) goes through this one function, for the same reason as
    `probe_duration_and_chunk_plan()` above: a second copy of the rule is
    how the two transcription paths drift apart."""
    return getattr(result, "server_media_url", None) or result.video_url


def is_hls(media_url: str) -> bool:
    """True for an HLS playlist. HLS is exactly the case the whole-file
    path must NOT be used for: ffmpeg fetches only the segments covering
    a chunk's window off a playlist, so per-chunk extraction is already
    minimal there, and pre-fetching everything would download the entire
    video stream to save nothing."""
    return urlparse(media_url).path.lower().endswith((".m3u8", ".m3u"))


def should_cache_whole_audio(media_url: str, total_chunks: int) -> bool:
    """Whether to pull this meeting's audio once instead of per chunk.

    Two conditions, and both are load-bearing:

    * **Not HLS.** ffmpeg fetches only the segments covering a chunk's
      window off a playlist, so per-chunk extraction is already minimal
      there; pre-fetching everything would download the whole video
      stream to save nothing.
    * **More than one chunk.** With a single chunk there is nothing to
      amortise -- the whole-file read and the chunk read are the same
      read.

    For a multi-chunk progressive file this is never worse on bytes (both
    approaches move the whole file in total) and strictly better on
    requests and on seek cost, which for ChampDS is nearly all of the
    cost -- see extract_full_audio()'s own docstring for the measurements.

    **The gate is deliberately broad, and the caller's fallback is what
    makes that safe (WO-58).** Not every progressive source has ChampDS's
    seek pathology -- IQM2 was measured on 2026-08-25 and does not, its
    time-to-first-byte being flat and non-monotonic with offset (0.05s at
    byte 0, 2.8s at 50MB, 1.4s at 150MB -- ordinary variance, not a scan).
    Detecting the pathology per source would cost its own probe on every
    job, so instead this takes the cheap structural test and the caller
    retries per-chunk if the whole-file pull does not work out. That
    turns "wrong guess" into "slower once" rather than "failed job",
    which matters: this gate covers 99 IQM2 pages in the current backlog.

    Lives here (not in worker/main.py, where it originated) so both the
    cloud worker and scripts/transcribe_backlog_locally.py share one
    definition -- see WO-64's BACKLOG_DONE.md entry for why keeping the
    cloud and local transcription paths from silently drifting apart
    matters enough to relocate a function for.
    """
    return total_chunks > 1 and not is_hls(media_url)


async def extract_full_audio(
    media_url: str,
    *,
    source_page_url: str,
    out_path: Path,
    audio_args: Sequence[str] = (),
) -> tuple[bool, Optional[str]]:
    """Pull a whole meeting's audio in ONE sequential read, for a
    progressive file where seeking -- not bandwidth -- is what costs.

    **Why this exists.** ChampDS serves a single progressive MP4 and
    charges for every seek: measured on two independent customers
    (oakhilltn/50 and largofl/240, 2026-08-25), a ranged GET's cost is
    almost entirely time-to-*first*-byte and it grows linearly with the
    offset, at ~0.199 s/MB -- the server scans the file at ~5MB/s
    internally before answering. Transfer itself is fine (~4MB/s).

        offset        TTFB (oakhilltn / largofl)
             0 MB     0.25s / 0.20s
            50 MB     9.82s / 10.14s
           250 MB    50.15s / 49.77s
           450 MB    89.43s / 89.47s

    So per-chunk seeking is O(N^2) across a job, and every chunk of a
    long meeting eventually exceeds any per-chunk budget. Reading start
    to finish once is O(N) and pays no scan at all. Measured on
    oakhilltn/50 (502MB, 6733s, 8 chunks) in the workers' own base image:
    the output-side path WO-53 falls back to still took 138s for chunk 1
    and 162s for chunk 3, both over the 120s budget, and climbing.

    This does NOT apply to HLS (see is_hls()), and the caller is expected
    to check. `-vn` genuinely saves nothing on the wire for a muxed
    progressive file -- the audio is interleaved with the video and both
    have to come down -- so the win here is purely in not seeking.

    **A quiet pull gets the same rescue a quiet chunk gets (WO-2041).**
    After the pull, the whole cached file's mean volume is read (local
    decode, no network). Under _SUSPICIOUSLY_QUIET_MEAN_VOLUME_DB, one
    ffprobe counts the audio tracks, a short sample a third of the way in
    is cut per choice in _audio_variants() (the left channel; every track
    when there is more than one), and when one reads _LOUDER_BY_DB louder
    the whole file is pulled again with that choice. A failed re-pull
    keeps the first (quiet) file: never worse than before. This costs a
    second full read, but only on a source that would otherwise give an
    empty transcript. `audio_args` is that re-pull's track/channel choice.
    """
    ok, reason = await _pull_full_audio(
        media_url,
        source_page_url=source_page_url,
        out_path=out_path,
        audio_args=audio_args,
    )
    if not ok or audio_args:
        return ok, reason
    _decodable, mean_volume, _seconds = await _decode_stats(out_path)
    if mean_volume is None or mean_volume >= _SUSPICIOUSLY_QUIET_MEAN_VOLUME_DB:
        return True, None

    tracks, duration = await probe_audio_tracks(
        media_url, source_page_url=source_page_url
    )
    start = duration / 3 if duration else 0.0
    with tempfile.TemporaryDirectory(
        prefix="rtr_full_audio_variant_", dir=out_path.parent
    ) as tmpdir:
        best = await _first_louder_variant(
            media_url,
            _audio_variants(tracks, include_left=True),
            start=start,
            duration=_VARIANT_SAMPLE_SECONDS,
            source_page_url=source_page_url,
            quiet_db=mean_volume,
            work_dir=Path(tmpdir),
        )
    if best is None:
        logger.info(
            "Full audio for %s is quiet (%.1fdB) and no channel or track is louder",
            media_url,
            mean_volume,
        )
        return True, None
    args, sample_db, _path = best
    logger.warning(
        "Full audio for %s is quiet (%.1fdB) after mono downmix; %s reads "
        "%.1fdB -- pulling the whole file again with it",
        media_url,
        mean_volume,
        " ".join(args),
        sample_db,
    )
    retry_path = out_path.with_suffix(".variant.mp3")
    retry_ok, retry_reason = await _pull_full_audio(
        media_url,
        source_page_url=source_page_url,
        out_path=retry_path,
        audio_args=args,
    )
    if retry_ok:
        retry_path.replace(out_path)
    else:
        retry_path.unlink(missing_ok=True)
        logger.warning(
            "Re-pull of %s with %s failed (%s); keeping the quiet file",
            media_url,
            " ".join(args),
            retry_reason,
        )
    return True, None


async def _pull_full_audio(
    media_url: str,
    *,
    source_page_url: str,
    out_path: Path,
    audio_args: Sequence[str] = (),
) -> tuple[bool, Optional[str]]:
    """The one sequential read extract_full_audio() describes."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        returncode, _stdout, stderr = await _run(
            "ffmpeg",
            "-y",
            *_ffmpeg_input_header_args(source_page_url, media_url),
            "-i",
            media_url,
            "-vn",
            *(audio_args or _MONO_DOWNMIX_ARGS),
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
            str(out_path),
            timeout=_FULL_AUDIO_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        logger.exception("ffmpeg not found extracting full audio for %s", media_url)
        return False, "ffmpeg not found on PATH"
    except asyncio.TimeoutError:
        logger.warning(
            "Full-audio extraction timed out after %ss for %s",
            _FULL_AUDIO_TIMEOUT_SECONDS,
            media_url,
        )
        return (
            False,
            f"full-audio download timed out after {_FULL_AUDIO_TIMEOUT_SECONDS}s",
        )

    if returncode != 0:
        return False, _classify_nonzero_exit(
            returncode, stderr, prefix="full-audio ffmpeg"
        )
    if not (out_path.exists() and out_path.stat().st_size > 0):
        return False, "full-audio ffmpeg reported success but wrote nothing"
    return True, None


async def slice_cached_audio(
    cached_path: Path,
    *,
    start: float,
    duration: float,
    out_path: Path,
    is_final_chunk: bool = False,
) -> tuple[bool, Optional[str]]:
    """Cut one chunk out of an already-downloaded audio file. Local disk
    only -- no network, no seek penalty, and `-c copy` so there is no
    re-encode either. Input-side `-ss` is correct and cheap here: the
    pathology it triggers on remote HLS/progressive sources is entirely
    about fetching, and this file is on disk.

    **The slice is checked before it is handed to Whisper (WO-935).**
    `-c copy` only proves ffmpeg exited 0 and wrote bytes. A corrupt or
    truncated byte range in the cached whole-file audio therefore used to
    reach `engine.transcribe_chunk()` raw, as an unhandled PyAV
    `InvalidDataError` (errno 1094995529) -- 5 real production jobs on 2
    platforms, one losing 15 of 25 chunks (BACKLOG). The same
    `_decode_stats()` check `extract_chunk_audio()` has had since
    2026-08-21 now runs here, so an undecodable slice is an ordinary
    `(False, reason)`. Verified with real ffmpeg 2026-09-21: a slice that
    starts past the end of the cached file exits 0 and writes a 369-byte
    file that then fails to decode with exit 183.

    It also fails a slice that decodes but is MORE than
    `_SHORT_CHUNK_TOLERANCE_SECONDS` shorter than `duration` -- a cache cut
    off mid-chunk (the file is valid, just short). `is_final_chunk` turns
    that half off: the last chunk of a file is asked for "what is left of
    the probed duration", which the audio may not quite hold. The caller
    decides (worker.segment_utils.is_last_window_of_source()).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        returncode, _stdout, stderr = await _run(
            "ffmpeg",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(cached_path),
            "-t",
            str(duration),
            "-c",
            "copy",
            str(out_path),
        )
    except FileNotFoundError:
        return False, "ffmpeg not found on PATH"
    except asyncio.TimeoutError:
        return False, "slicing cached audio timed out"

    if returncode != 0:
        tail = _stderr_tail(stderr, 500)
        return False, f"slicing cached audio exited {returncode}: {tail}"
    if not (out_path.exists() and out_path.stat().st_size > 0):
        return False, "slicing cached audio produced no output"

    decodable, _mean_volume, decoded_seconds = await _decode_stats(out_path)
    if not decodable:
        logger.warning(
            "Cached-audio slice at %ss for %s exists (%s bytes) but isn't decodable",
            start,
            cached_path,
            out_path.stat().st_size,
        )
        return False, (
            "slicing cached audio produced a file that isn't decodable "
            "(likely truncated/corrupt)"
        )
    if not is_final_chunk and _chunk_is_materially_short(duration, decoded_seconds):
        return False, "slicing cached audio: " + _short_chunk_reason(
            duration, decoded_seconds
        )
    return True, None


# WO-1062: an HLS master whose audio is a separate rendition stored as ONE
# file, every segment a byte range of it -- Cablecast's
# `#EXT-X-MEDIA:TYPE=AUDIO,URI="1080p_audio.m3u8"` whose playlist is
# `#EXT-X-MAP:URI="./1080p_audio.mp4"` plus `#EXT-X-BYTERANGE` lines that
# all point back at `./1080p_audio.mp4`. See
# single_file_audio_rendition_url() for why it matters.
_HLS_AUDIO_RENDITION_RE = re.compile(
    r'^#EXT-X-MEDIA:(?=[^\n]*TYPE=AUDIO)[^\n]*URI="([^"]+)"', re.MULTILINE
)
_HLS_MAP_URI_RE = re.compile(r'^#EXT-X-MAP:[^\n]*URI="([^"]+)"', re.MULTILINE)
_PLAYLIST_FETCH_TIMEOUT_SECONDS = 15


async def single_file_audio_rendition_url(
    media_url: str, *, source_page_url: str
) -> Optional[str]:
    """The one audio file behind `media_url`'s separate audio rendition,
    or None when the stream isn't that shape (or a playlist can't be
    read). Never raises.

    **Why (WO-1062).** On such a stream the worker's ffmpeg (7.1.5)
    writes an empty 224-byte file for any input-side `-ss` into the
    playlist (WO-45), and WO-45's output-side fallback reads the stream
    from the start to reach `start`, which stops fitting the 120 s
    timeout somewhere past 5-9 hours in. Real case: Collier County FL's
    11 h 10 min County Commission meeting (job 4306) died at chunk 77,
    9 h 37 min in; on the worker's own image the fallback took 178 s
    there. The same audio read straight from the underlying file with an
    input-side `-ss` took 9 s, at 15 min, 9 h 37 min and 11 h alike.

    Only the one-file shape qualifies: every segment line must name the
    `#EXT-X-MAP` file itself. Of 10 real Cablecast tenants checked
    2026-09-25, 4 had this shape (Bedford, Peabody, Salem, TVCTV), 3 had
    no separate audio at all, and 3 split their audio into hundreds of
    `.m4s` files -- no single file to read, so those return None and keep
    the output-side fallback."""
    page = urlparse(source_page_url)
    headers = {
        "User-Agent": _DESKTOP_USER_AGENT,
        "Referer": f"{page.scheme}://{page.netloc}/",
    }
    timeout = aiohttp.ClientTimeout(total=_PLAYLIST_FETCH_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.get(media_url) as response:
                if response.status != 200:
                    return None
                master = await response.text(errors="replace")
            rendition = _HLS_AUDIO_RENDITION_RE.search(master)
            if not rendition:
                return None
            rendition_url = urljoin(media_url, rendition.group(1))
            async with session.get(rendition_url) as response:
                if response.status != 200:
                    return None
                playlist = await response.text(errors="replace")
    except Exception as e:
        logger.warning("Couldn't read the audio rendition of %s: %s", media_url, e)
        return None

    map_uri = _HLS_MAP_URI_RE.search(playlist)
    if not map_uri:
        return None
    audio_file = urljoin(rendition_url, map_uri.group(1))
    segment_files = {
        urljoin(rendition_url, line.strip()).split("?")[0]
        for line in playlist.splitlines()
        if line.strip() and not line.startswith("#")
    }
    if segment_files != {audio_file.split("?")[0]}:
        return None
    return audio_file


async def extract_chunk_audio(
    media_url: str,
    *,
    start: float,
    duration: float,
    source_page_url: str,
    out_path: Path,
    is_final_chunk: bool = False,
) -> tuple[bool, Optional[str]]:
    """Extract just [start, start+duration) as small mono 16kHz mp3 audio.
    For a direct file this is an HTTP Range fetch of just that slice; for
    HLS, ffmpeg only pulls the .ts segments covering that window off the
    playlist -- not a full re-download per chunk either way. `-ss` before
    `-i` (fast, input-side seeking) rather than after -- chunk boundaries
    don't need frame accuracy, and HLS segment granularity makes
    frame-accurate seeking moot regardless. Returns (True, None) on
    success, or (False, reason) on failure -- the caller is responsible
    for treating a failure as a retryable per-chunk failure, not a fatal
    job error (see archive/db/crud.py's consecutive_chunk_failures
    budget). `reason` is a short, real diagnostic (timeout, ffmpeg's own
    stderr tail, an empty-output-file note) rather than a fixed generic
    string -- real gap closed 2026-08-19: every chunk failure previously
    stored the same static "ffmpeg extraction failed" in
    TranscriptionJob.error_message regardless of *why*, which made a
    genuinely-broken source indistinguishable from a slow/rate-limited one
    from the DB row alone (see BACKLOG.md).

    **ffmpeg's exit code alone is not proof the output is usable.** Real,
    confirmed occurrence (Sentry PYTHON-FASTAPI-R, 2026-08-19 15:57:32
    UTC, job 287 chunk 2/21): ffmpeg exited 0 and wrote a non-empty
    chunk_1.mp3, then faster-whisper's PyAV open of that same file raised
    `InvalidDataError: [Errno 1094995529] Invalid data found when
    processing input` -- almost certainly an interrupted read from the
    source stream mid-extraction. The corruption was in fact already
    being observed one line later, by the `volumedetect` pass below
    (which fully decodes the file): ffmpeg exits non-zero on an
    undecodable input, and that exit code was simply discarded. So the
    guard costs no extra subprocess -- `_mean_volume_db()` now reports
    decodability alongside the volume, and an undecodable file becomes a
    normal retryable `(False, reason)` here instead of an exception
    thrown from deep inside whisper. Verified against real ffmpeg
    2026-08-21: a severely truncated/garbage mp3 exits 183 (= the low
    byte of AVERROR_INVALIDDATA, the *same* error code PyAV surfaces as
    errno 1094995529), while a valid file exits 0. That check alone had a
    limit: a file truncated only at its *tail* still decodes cleanly
    (confirmed -- the first 1000 bytes of a real 12.6KB mp3 exit 0 with a
    correct mean_volume), and PyAV opens those too, so it caught "not
    playable at all," not "shorter than requested." The next paragraph is
    the length half.

    **Shorter than requested is now caught too (WO-935).** The same decode
    pass reports how much audio actually decoded (`_decode_stats()`), and a
    chunk that decodes more than `_SHORT_CHUNK_TOLERANCE_SECONDS` shorter
    than `duration` is treated like an undecodable one: one output-side-seek
    retry (a truncated pull is often transient), then a plain `(False,
    reason)`. That tolerance is measured on real media -- see the constant's
    own comment. `is_final_chunk=True` skips this half of the check: the
    last chunk of a file is asked for "what is left of the probed duration",
    which the audio may not quite hold, so a cut inside the last chunk is
    NOT caught here. A finished transcript whose last cue stops 10+ minutes
    short is caught later instead, by
    coverage_check.own_transcript_early_end_warning(). The caller decides
    (worker.segment_utils.is_last_window_of_source()); the default is the
    strict check.

    **A failed seek gets one output-side-seek retry before giving up
    (WO-45).** The extraction below is a fast input-side `-ss`, which on
    some real HLS packagings returns an exit-0 file with nothing
    decodable in it -- so a failure whose shape fits that (non-zero
    exit, empty output, or the undecodable case above) is retried once
    with `-ss` moved after `-i`, at any `start > 0`. See
    _extract_chunk_once()'s own block comment for the measured evidence,
    what it costs, and the cheaper alternatives that were tested and
    don't work. The retry only ever runs on the failure path; a
    successful extraction is exactly as cheap as it was before. When the
    stream keeps its audio in one separate file (WO-1062,
    single_file_audio_rendition_url()), the retry is a fast input-side
    seek into that file instead -- the output-side seek reads the stream
    from the start, which runs past the timeout deep into a long meeting.

    A stereo source whose left/right channels are (near-)phase-inverted
    is a real, confirmed failure mode of the plain `-ac 1` downmix below
    (see `_SUSPICIOUSLY_QUIET_MEAN_VOLUME_DB`'s own comment for the full
    real-data writeup) -- destructive cancellation leaves faster-whisper
    almost nothing real to transcribe, and it hallucinates on the
    near-silent result instead of failing loudly. After the normal
    downmix, this checks the *already-extracted* file's own mean volume
    (cheap -- no network, just decoding the small file already on disk)
    and, only when it looks suspiciously quiet, re-extracts using the
    left channel alone instead of an averaged downmix -- avoiding the
    cancellation outright rather than just detecting its symptom
    downstream (see worker/segment_utils.py's separate hallucination-
    warning check, the defense-in-depth layer for whatever this doesn't
    catch -- e.g. a source that's *genuinely* bad/corrupted audio, not a
    phase-inversion artifact this can actually fix).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)

    ok, reason, worth_seek_retry = await _extract_chunk_once(
        media_url,
        start=start,
        duration=duration,
        source_page_url=source_page_url,
        out_path=out_path,
    )
    decodable, mean_volume = (False, None)
    if ok:
        decodable, mean_volume, decoded_seconds = await _decode_stats(out_path)
        if not decodable:
            # The signature of the WO-45 seek bug: exit 0, a real file on
            # disk, nothing decodable in it.
            reason = (
                "ffmpeg reported success but the output file isn't decodable "
                "(likely truncated/corrupt)"
            )
            logger.warning(
                "Chunk audio at %ss for %s exists (%s bytes) but isn't decodable -- "
                "retrying once before giving up",
                start,
                media_url,
                out_path.stat().st_size,
            )
            ok, worth_seek_retry = False, True
        elif not is_final_chunk and _chunk_is_materially_short(
            duration, decoded_seconds
        ):
            # WO-935: decodable but SHORT -- a valid file whose tail is
            # missing. Same recovery as above: one output-side retry.
            reason = _short_chunk_reason(duration, decoded_seconds)
            logger.warning(
                "Chunk audio at %ss for %s decodes but is short: %s -- "
                "retrying once before giving up",
                start,
                media_url,
                reason,
            )
            ok, worth_seek_retry = False, True

    # `start > 0` because at 0 there is no seek to get wrong -- the
    # fallback would be an identical, slower run of the same command.
    read_url = media_url
    if not ok and worth_seek_retry and start > 0:
        # WO-1062: when the audio lives in one separate file, a fast
        # input-side seek into THAT file replaces the slow output-side
        # retry (still one retry, so the 2 x 120 s worst case above holds;
        # the two playlist reads are capped at 15 s each).
        audio_file = (
            await single_file_audio_rendition_url(
                media_url, source_page_url=source_page_url
            )
            if is_hls(media_url)
            else None
        )
        retry_url = audio_file or media_url
        retry_ok, retry_reason, _ = await _extract_chunk_once(
            retry_url,
            start=start,
            duration=duration,
            source_page_url=source_page_url,
            out_path=out_path,
            output_side_seek=audio_file is None,
        )
        retry_decodable = False
        retry_short = False
        if retry_ok:
            (
                retry_decodable,
                retry_volume,
                retry_decoded_seconds,
            ) = await _decode_stats(out_path)
            retry_short = (
                not is_final_chunk
                and retry_decodable
                and _chunk_is_materially_short(duration, retry_decoded_seconds)
            )
        if retry_ok and retry_decodable and not retry_short:
            logger.info(
                "Chunk audio at %ss for %s recovered by %s after the input-side "
                "seek returned %s -- see media_probe.py's WO-45/WO-1062 notes",
                start,
                media_url,
                f"reading its audio file {audio_file}"
                if audio_file
                else "an output-side seek",
                reason,
            )
            ok, reason, decodable, mean_volume = True, None, True, retry_volume
            read_url = retry_url
        else:
            # Deliberately keep the ORIGINAL reason, not the retry's. The
            # first attempt is what the normal path does; the retry
            # failing too (commonly by timing out on a long skip) is a
            # detail of the recovery attempt, not a better description of
            # what is wrong with this chunk.
            logger.warning(
                "%s fallback for %s @ %ss did not recover the chunk (%s)",
                "Audio-file" if audio_file else "Output-side-seek",
                media_url,
                start,
                retry_reason or ("still short" if retry_short else "still undecodable"),
            )

    if not ok:
        # `reason` is always set on the failure path -- either by
        # _extract_chunk_once() or by the undecodable branch above -- and
        # a recovered retry resets it to None along with ok=True.
        return False, reason

    if mean_volume is not None and mean_volume < _SUSPICIOUSLY_QUIET_MEAN_VOLUME_DB:
        logger.warning(
            "Chunk audio at %ss looks suspiciously quiet after mono downmix (%.1fdB) -- "
            "retrying with the left channel alone in case this is stereo phase "
            "cancellation (see media_probe.py's own docstring)",
            start,
            mean_volume,
        )
        left_path = out_path.with_suffix(".left.mp3")
        try:
            returncode2, _stdout2, stderr2 = await _run(
                "ffmpeg",
                "-y",
                *_ffmpeg_input_header_args(source_page_url, read_url),
                "-ss",
                str(start),
                "-i",
                # WO-1062: the URL that actually produced the chunk -- an
                # input-side seek into the original stream is the thing
                # that failed on a separate-audio-file stream.
                read_url,
                "-t",
                str(duration),
                "-vn",
                "-af",
                f"pan=mono|c0=c0,{_FILL_AUDIO_GAPS_FILTER}",
                "-ar",
                "16000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "32k",
                str(left_path),
            )
        except (FileNotFoundError, asyncio.TimeoutError):
            logger.exception(
                "Left-channel fallback extraction failed for %s @ %ss", media_url, start
            )
            return True, None  # keep the original (quiet, but present) mono result
        if returncode2 == 0 and left_path.exists() and left_path.stat().st_size > 0:
            # An undecodable *fallback* extraction isn't worth failing the
            # chunk over -- the already-verified original mono file below is
            # still usable, so this only cares whether a real, louder volume
            # came back.
            _left_decodable, left_volume = await _mean_volume_db(left_path)
            if left_volume is not None and left_volume > mean_volume + _LOUDER_BY_DB:
                # A real, meaningfully louder single channel -- confirms this
                # was cancellation, not a genuinely quiet source (where a
                # single channel wouldn't be any louder than the mix). Use it.
                left_path.replace(out_path)
                logger.info(
                    "Chunk audio at %ss: left channel (%.1fdB) is real signal the mono "
                    "downmix had cancelled (%.1fdB) -- using it instead",
                    start,
                    left_volume,
                    mean_volume,
                )
                return True, None
            left_path.unlink(missing_ok=True)
        else:
            logger.warning(
                "Left-channel fallback extraction failed (%s) for %s @ %ss: %s",
                returncode2,
                media_url,
                start,
                _stderr_tail(stderr2, 500),
            )
        await _try_other_audio_tracks(
            read_url,
            start=start,
            duration=duration,
            source_page_url=source_page_url,
            out_path=out_path,
            quiet_db=mean_volume,
        )
    return True, None


async def _try_other_audio_tracks(
    read_url: str,
    *,
    start: float,
    duration: float,
    source_page_url: str,
    out_path: Path,
    quiet_db: float,
) -> None:
    """WO-2041: a chunk still quiet after the left-channel retry may have
    its speech on another audio track (Chabot-Las Positas CCD, see
    _MONO_DOWNMIX_ARGS). One ffprobe counts the tracks; only when there
    is more than one is this chunk cut again per other track (mono, then
    left channel), and the first that reads _LOUDER_BY_DB louder replaces
    `out_path`. Otherwise `out_path` is left as it is."""
    tracks, _duration = await probe_audio_tracks(
        read_url, source_page_url=source_page_url
    )
    if len(tracks) < 2:
        return
    with tempfile.TemporaryDirectory(
        prefix="rtr_chunk_track_", dir=out_path.parent
    ) as tmpdir:
        best = await _first_louder_variant(
            read_url,
            _audio_variants(tracks, include_left=False),
            start=start,
            duration=duration,
            source_page_url=source_page_url,
            quiet_db=quiet_db,
            work_dir=Path(tmpdir),
        )
        if best is None:
            return
        args, volume, path = best
        path.replace(out_path)
    logger.info(
        "Chunk audio at %ss: %s (%.1fdB) carries the sound the default track "
        "lacked (%.1fdB) -- using it instead",
        start,
        " ".join(args),
        volume,
        quiet_db,
    )


# --- Split a chunk that times out (job 14228, 2026-12-11) -----------------
#
# The 120 s ffmpeg budget is per call, and a chunk's call has to move every
# byte of its window: on a progressive MP4 ffmpeg cannot read the audio
# track alone, so it downloads the video track too. A slow server with a
# high-bitrate file can therefore NEVER fit one chunk inside the budget,
# and the worker used to retry the same size until the job failed.
#
# Measured on the case that prompted this (Sandown NH, Cablecast on a bare
# IP, http://173.209.96.235/store-3/2486-.../vod.mp4, from the office Mac):
#
#   file             1.6 GB, 2,801 s, H.264 1080p, 4.62 Mbit/s in all
#   server speed     ~780 KB/s (~6.2 Mbit/s), steady, no refusals
#   450 s chunk      283 s to extract (budget 120 s) -> 3 of 3 timeouts
#   90 s chunks      all 32 worked in the local re-run
#
# So a timed-out window is cut in half and each half is extracted on its
# own budget; a half that also times out is cut again, down to
# _SPLIT_ON_TIMEOUT_MIN_SECONDS. The halves are joined back into one file,
# so the caller still transcribes and reports ONE chunk: nothing about the
# job's stored chunk layout changes, and the timestamps are the same.
#
# The 120 s budget itself is unchanged -- BACKLOG.md's standing decision
# against raising it still holds. Only a timeout splits; any other failure
# (404, undecodable output, short audio) is returned as before, because a
# smaller window cannot fix those.
_SPLIT_ON_TIMEOUT_MIN_SECONDS = 60.0


def is_timeout_reason(reason: Optional[str]) -> bool:
    """True for extract_chunk_audio()'s own 120 s timeout message."""
    return bool(reason) and reason.startswith("ffmpeg timed out after")


async def _concat_audio(
    parts: Sequence[Path], out_path: Path
) -> tuple[bool, Optional[str]]:
    """Join same-format mp3 pieces into `out_path` without re-encoding."""
    list_path = out_path.with_suffix(".concat.txt")
    list_path.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))
    try:
        returncode, _stdout, stderr = await _run(
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-c",
            "copy",
            str(out_path),
        )
    except (FileNotFoundError, asyncio.TimeoutError) as e:
        return False, f"joining split chunk pieces failed: {type(e).__name__}"
    finally:
        list_path.unlink(missing_ok=True)
    if returncode != 0 or not (out_path.exists() and out_path.stat().st_size > 0):
        return False, (
            f"joining split chunk pieces failed (exit {returncode}): "
            f"{_stderr_tail(stderr, 300)}"
        )
    return True, None


async def extract_chunk_audio_splitting_on_timeout(
    media_url: str,
    *,
    start: float,
    duration: float,
    source_page_url: str,
    out_path: Path,
    is_final_chunk: bool = False,
    extract=None,
    min_piece_seconds: float = _SPLIT_ON_TIMEOUT_MIN_SECONDS,
) -> tuple[bool, Optional[str]]:
    """extract_chunk_audio(), but a window that times out is cut in half
    and retried as two smaller windows (recursively, down to
    `min_piece_seconds`). Same arguments and same `(ok, reason)` return.
    See the block comment above for why and for the measurements.

    `extract` is the single-window extractor to call; it defaults to
    extract_chunk_audio(). Callers pass their own module-level name for it
    so a test that replaces that name still controls every call.

    Only the last piece of a final chunk is treated as final: every other
    piece must hold its full length, the same WO-935 check a whole chunk
    gets.
    """
    extract = extract or extract_chunk_audio
    ok, reason = await extract(
        media_url,
        start=start,
        duration=duration,
        source_page_url=source_page_url,
        out_path=out_path,
        is_final_chunk=is_final_chunk,
    )
    if ok or not is_timeout_reason(reason) or duration / 2 < min_piece_seconds:
        return ok, reason

    half = duration / 2
    logger.info(
        "Chunk %s @ %ss (%ss) timed out -- splitting into two %ss pieces",
        media_url,
        start,
        duration,
        half,
    )
    parts: list[Path] = []
    try:
        for i, (piece_start, piece_duration) in enumerate(
            ((start, half), (start + half, duration - half))
        ):
            piece_path = out_path.with_name(f"{out_path.stem}.part{i}{out_path.suffix}")
            parts.append(piece_path)
            piece_ok, piece_reason = await extract_chunk_audio_splitting_on_timeout(
                media_url,
                start=piece_start,
                duration=piece_duration,
                source_page_url=source_page_url,
                out_path=piece_path,
                is_final_chunk=is_final_chunk and i == 1,
                extract=extract,
                min_piece_seconds=min_piece_seconds,
            )
            if not piece_ok:
                # Keep the original timeout as the headline: a split that
                # still fails is the same slow-source problem.
                return (
                    False,
                    f"{reason}; split into smaller pieces, still failed: {piece_reason}",
                )
        return await _concat_audio(parts, out_path)
    finally:
        for p in parts:
            p.unlink(missing_ok=True)


# --- Tail-silence sample (own-transcript early-end check) -----------------
#
# Our own transcription covers the whole audio, and the voice filter skips
# silence. So when an own transcript's last cue is far short of the video's
# end, the usual reason is dead air after the meeting, not a cut. Measured
# 2026-09-21 on the two real pages that rule flagged (30-second samples,
# volume only):
#
#   page                          speech before      after the last cue
#   Leon Valley TX show 179       -38 dB (20,050 s)  -83 dB from 20,500 s
#   (page 1676)
#   Leon Valley TX show 185       -22 dB (11,750 s)  -71 dB from 12,500 s
#
# Speech read -22 to -41 dB, dead air -71 to -83 dB. -60 dB sits in the
# middle of that gap with about 20 dB of room on each side.
# coverage_check.own_transcript_early_end_warning() samples once, halfway
# between the last cue and the video's end, and skips its warning when this
# says the sample is silent.
TAIL_SILENCE_SAMPLE_SECONDS = 30.0
TAIL_SILENCE_MAX_MEAN_VOLUME_DB = -60.0


def is_silent_mean_volume(mean_volume_db: Optional[float]) -> bool:
    """True when a sample's mean volume reads as silence. None (no reading)
    is never silence: no reading is not a finding."""
    return (
        mean_volume_db is not None and mean_volume_db < TAIL_SILENCE_MAX_MEAN_VOLUME_DB
    )


async def sample_mean_volume_db(
    media_url: str,
    *,
    start: float,
    source_page_url: str,
    duration: float = TAIL_SILENCE_SAMPLE_SECONDS,
) -> Optional[float]:
    """Mean volume (dB) of `duration` seconds of `media_url` from `start`,
    or None when it cannot be read. Volume only: nothing is transcribed.

    Cuts the sample with `extract_chunk_audio()`, so it gets every fix that
    function already carries: the browser-like headers, the Cablecast
    audio-file and output-side-seek retries (WO-45/WO-1062), and the
    left-channel retry for a stereo source whose mono mix cancels to
    near-silence (Port Coquitlam). That last one matters here: without it a
    phase-inverted tail would read as silent. `media_url` may be a local
    file (a job's whole-audio cache), which needs no network at all.

    `is_final_chunk=True` because a sample near the end of a file may
    decode a little shorter than asked for, and that is fine for a volume
    reading. None on any failure (extraction failed, undecodable, no
    `mean_volume` line); the caller decides what "no reading" means.
    """
    with tempfile.TemporaryDirectory(prefix="rtr_tail_sample_") as tmpdir:
        out_path = Path(tmpdir) / "tail_sample.mp3"
        ok, reason = await extract_chunk_audio(
            media_url,
            start=max(0.0, start),
            duration=duration,
            source_page_url=source_page_url,
            out_path=out_path,
            is_final_chunk=True,
        )
        if not ok:
            logger.warning(
                "Tail sample at %ss of %s could not be cut: %s",
                start,
                media_url,
                reason,
            )
            return None
        decodable, mean_volume, _decoded_seconds = await _decode_stats(out_path)
        if not decodable or mean_volume is None:
            logger.warning(
                "Tail sample at %ss of %s gave no volume reading", start, media_url
            )
            return None
        return mean_volume


def media_position_in_chunk_plan(
    chunk_plan: Sequence[dict], meeting_seconds: float
) -> Optional[tuple[str, float]]:
    """`(media_url, seconds into that file)` for a point on a WO-79
    multi-clip meeting's timeline, or None when no plan entry covers it.
    Each entry's `start` is meeting-relative and `media_start` (WO-95,
    absent on older plans) is where its window begins inside its own
    file."""
    for entry in chunk_plan:
        entry_start = float(entry["start"])
        if entry_start <= meeting_seconds < entry_start + float(entry["duration"]):
            return (
                entry["media_url"],
                float(entry.get("media_start", 0.0)) + meeting_seconds - entry_start,
            )
    return None


# A meeting-card frame is a social/OG image, not a still anyone studies:
# 1280px wide is the largest size Twitter/Bluesky/Mastodon/Google actually
# use for a large summary card, and JPEG quality 4 keeps a real 1280x720
# council-chamber frame around 60-120KB -- small enough to live as bytes
# in Postgres (see archive/db/models.py's MeetingPageThumbnail) without a
# vendor object store.
_FRAME_MAX_WIDTH = 1280
_FRAME_JPEG_QUALITY = "4"
# Deliberately far below _SUBPROCESS_TIMEOUT_SECONDS' 120s. With
# input-side `-ss` this reads ~1-2MB before it has a frame; anything
# still running at 45s is a stalled/rate-limited CDN, and the caller
# (a background warm task behind a semaphore) is better off giving the
# slot back than holding it for two minutes. Granicus timeouts are
# routine here, not exceptional -- see BACKLOG.md.
_FRAME_TIMEOUT_SECONDS = 45


async def extract_frame(
    media_url: str,
    *,
    offset: float,
    source_page_url: str,
    out_path: Path,
) -> tuple[bool, Optional[str]]:
    """Grab a single JPEG frame at `offset` seconds. Returns (True, None)
    on success or (False, reason) on any failure -- never raises, since
    every caller is a best-effort thumbnail warm whose correct response
    to failure is "this page has no card yet," not an error.

    **`-ss` before `-i` (input-side/fast seeking), deliberately.** Measured
    in this repo against a real HLS source: reaching the 900s mark costs
    ~1.6MB read input-side versus ~31.7MB for accurate output-side
    seeking, because output-side decodes everything up to the target.
    Fast seeking can land up to ~36s early on HLS (it snaps to the
    nearest segment/keyframe), which is irrelevant for a thumbnail --
    the targeting tiers in archive/utils/video_thumbnail.py are all
    "somewhere in this stretch of the meeting," never a specific frame.

    Same `-headers` treatment as every other function here: a bare
    request to archive-stream.granicus.com returns 403 where a
    browser-shaped one succeeds (see this module's own docstring).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        returncode, _stdout, stderr = await _run(
            "ffmpeg",
            "-y",
            *_ffmpeg_input_header_args(source_page_url, media_url),
            "-ss",
            str(max(0, int(offset))),
            "-i",
            media_url,
            "-frames:v",
            "1",
            # Downscale wide sources, never upscale a small one: `-2`
            # keeps the height even (required by the JPEG encoder's
            # chroma subsampling) and preserves the aspect ratio.
            "-vf",
            f"scale='min({_FRAME_MAX_WIDTH},iw)':-2",
            "-q:v",
            _FRAME_JPEG_QUALITY,
            "-an",
            "-sn",
            # `-update 1` is the documented-correct way to write ONE image
            # to a fixed filename; without it the image2 muxer expects a
            # sequence pattern like %03d. ffmpeg 8.x warns and writes the
            # file anyway, but the Archive runs 5.1.9 (confirmed via
            # /api/health's media_tools block, 2026-08-22) and older
            # builds are not guaranteed to. Harmless either way, and it
            # removes one candidate explanation for the exit-0/no-file
            # case below.
            "-update",
            "1",
            "-f",
            "image2",
            str(out_path),
            timeout=_FRAME_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        logger.warning("ffmpeg not found extracting a frame from %s", media_url)
        return False, "ffmpeg not found on PATH"
    except asyncio.TimeoutError:
        logger.warning(
            "ffmpeg timed out extracting a frame from %s @ %ss", media_url, offset
        )
        return False, f"ffmpeg timed out after {_FRAME_TIMEOUT_SECONDS}s"
    except OSError as exc:
        return False, f"ffmpeg could not be started: {exc}"

    if returncode != 0:
        stderr_tail = _stderr_tail(stderr, 300)
        logger.warning(
            "ffmpeg frame extraction failed (%s) for %s @ %ss: %s",
            returncode,
            media_url,
            offset,
            stderr_tail,
        )
        return False, f"ffmpeg exited {returncode}: {stderr_tail}"
    # ffmpeg can exit 0 having written nothing at all, so this has to be
    # caught by looking at the file rather than the exit code -- the same
    # "exit code alone is not proof the output is usable" lesson
    # extract_chunk_audio() above learned from a real Sentry occurrence.
    #
    # This used to report "(offset past end?)" and throw `stderr` away.
    # Both were wrong. The guess was measured false on 2026-08-22: four
    # Cablecast pages that failed this way on the Archive each extracted a
    # real JPEG locally at the exact same offset, so the offset was fine.
    # And discarding stderr meant 68 failures in one sweep had already
    # explained themselves and we deleted the explanation -- the nonzero
    # branch above keeps its tail, this one did not. So: state only what
    # is actually known (exit 0, no file, at this offset) and hand back
    # ffmpeg's own complaint.
    if not (out_path.exists() and out_path.stat().st_size > 0):
        stderr_tail = _stderr_tail(stderr, 300)
        logger.warning(
            "ffmpeg wrote no frame despite exit 0 for %s @ %ss: %s",
            media_url,
            offset,
            stderr_tail,
        )
        return False, (
            f"ffmpeg exited 0 but wrote no frame @ {int(max(0, offset))}s"
            + (f": {stderr_tail}" if stderr_tail else " (no stderr)")
        )
    return True, None

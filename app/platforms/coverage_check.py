"""WO-923: warn the reader when a transcript covers only part of the video.

The problem: a caption feed can simply stop partway through a meeting and
nothing on the page says so. Measured example (2026-09-20): the Rhode Island
Senate page from Capitol TV (Cablecast) has cues from 22 seconds to about
81 minutes, while its video runs about 149 minutes. The transcript reads as
complete. Before this module nothing compared the last caption time to the
video's own length, except a Granicus-only cue-count check and the Archive's
opportunistic check that only runs when a transcription job is requested
(`archive/db/crud.py`, `_flag_default_transcript_if_truncated_early`).

What this does: after any adapter resolves, if the video's real duration is
known (an adapter set `video_duration_seconds`, or a header-only probe of an
HLS/progressive file answers) and the transcript has cues, compare the last
cue to the duration. If the transcript stops well short, add one plain
warning to `transcript_warnings`.

**The warning reuses the Archive's existing marker on purpose.** The text
contains "may end before the meeting did", which is
`archive/db/crud.py`'s `_EARLY_TRUNCATION_MARKER`. That marker is already
wired into every place a quality marker needs to be (the Python "good
transcript" check, the raw-SQL twin, and the `truncated_transcript`
reporting bucket), so a page carrying this warning is automatically not
counted as having a good transcript and stays eligible for re-transcription.
`tests/test_partial_transcript_marker.py` pins the substring on both sides.
The wording is the same as the Archive's own, so a page flagged here and a
page flagged there read identically.

Threshold, from a measured sample (BACKLOG_DONE.md, WO-923): a transcript is
"partial" only when it covers under 90% of the video AND the uncovered tail
is at least 10 minutes. Real meetings end a little before the video does
(measured gaps of 0 to 5 minutes on 30-minute to 4-hour videos), and a
one-minute clip can be 10% short by a few seconds. Both conditions are
needed: the ratio protects long meetings, the gap protects short clips.

Never guesses a duration. No duration means no check and no warning.

**Our own transcripts get the same check, with a tail-silence sample
(2026-10-16).** See `own_transcript_early_end_warning()`: one function
called by every path that finishes an own transcript.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from pathlib import Path
from typing import Awaitable, Callable, Optional, Sequence

from . import media_probe
from .media_probe import is_plausible_meeting_duration, probe_duration
from .models import ResolvedMeeting

logger = logging.getLogger(__name__)

# Must stay a substring of the warning below AND equal to
# archive/db/crud.py's _EARLY_TRUNCATION_MARKER (the resolver cannot import
# from archive/, so tests/test_partial_transcript_marker.py checks the two
# are identical).
PARTIAL_TRANSCRIPT_MARKER = "may end before the meeting did"

PARTIAL_COVERAGE_MAX_RATIO = 0.90
PARTIAL_COVERAGE_MIN_GAP_SECONDS = 600.0

# Header-only probes finish in a second or two; a slow host must never hold
# up a resolve. On timeout there is simply no check.
PROBE_TIMEOUT_SECONDS = 25.0

# Formats a header-only ffprobe can answer for. YouTube/Vimeo/Viebit are
# iframes (no media file to read) and YouTube is never fetched from here.
_PROBEABLE_FORMATS = {"m3u8", "mp4", "mp3", "m4a", "wav"}


def check_enabled() -> bool:
    return os.environ.get("RTR_PARTIAL_TRANSCRIPT_CHECK", "1") != "0"


def last_cue_seconds(segments: Sequence) -> float:
    """Latest cue end (falling back to start) across all cues; 0.0 if none.

    Takes cue objects (a resolver's `TranscriptSegment`) or plain dicts (the
    `{"start", "end", "text"}` shape our own transcription stores), so the
    same rule serves both -- see `own_transcript_early_end_warning()`."""
    latest = 0.0
    for s in segments:
        if isinstance(s, dict):
            end = s.get("end") or s.get("start") or 0.0
        else:
            end = getattr(s, "end", None) or getattr(s, "start", None) or 0.0
        latest = max(latest, float(end))
    return latest


def looks_partial(last_cue_s: float, duration_s: Optional[float]) -> bool:
    if not duration_s or duration_s <= 0 or last_cue_s <= 0:
        return False
    if not is_plausible_meeting_duration(duration_s):
        return False
    gap = duration_s - last_cue_s
    return (
        last_cue_s / duration_s < PARTIAL_COVERAGE_MAX_RATIO
        and gap >= PARTIAL_COVERAGE_MIN_GAP_SECONDS
    )


def duration_words(seconds: float, *, attributive: bool = False) -> str:
    """Reads "3 hours 40 minutes", or "3 hour 40 minute" before a noun. Same
    wording as archive/db/crud.py's _duration_words (duplicated because
    the resolver does not import from archive/)."""
    total_minutes = max(1, round(max(0.0, seconds) / 60))
    hours, minutes = divmod(total_minutes, 60)

    def unit(value: int, word: str) -> str:
        if attributive or value == 1:
            return f"{value} {word}"
        return f"{value} {word}s"

    if not hours:
        return unit(minutes, "minute")
    if not minutes:
        return unit(hours, "hour")
    return f"{unit(hours, 'hour')} {unit(minutes, 'minute')}"


def partial_transcript_warning(last_cue_s: float, duration_s: float) -> str:
    return (
        f"This transcript {PARTIAL_TRANSCRIPT_MARKER} — it covers "
        f"about {duration_words(last_cue_s)} of what looks like a "
        f"{duration_words(duration_s, attributive=True)} recording. "
        "The captions stop early at the source."
    )


def own_transcript_tail_sample_start(
    segments: Sequence, duration_seconds: Optional[float]
) -> Optional[float]:
    """Where the tail-silence sample starts, or None when the transcript does
    not look partial (so nothing needs sampling). The 30-second sample is
    centred halfway between the last cue and the video's end."""
    last = last_cue_seconds(segments)
    if not looks_partial(last, duration_seconds):
        return None
    midpoint = last + (duration_seconds - last) / 2
    return max(0.0, midpoint - media_probe.TAIL_SILENCE_SAMPLE_SECONDS / 2)


def own_transcript_early_end_text(last_cue_s: float, duration_s: float) -> str:
    """The Archive's own job-creation wording
    (`_flag_default_transcript_if_truncated_early`). It does not say "the
    captions stop early at the source": that would be false for a
    transcript we made ourselves."""
    return (
        f"This transcript {PARTIAL_TRANSCRIPT_MARKER} — it covers "
        f"about {duration_words(last_cue_s)} of what looks like a "
        f"{duration_words(duration_s, attributive=True)} recording."
    )


async def own_transcript_early_end_warning(
    segments: Sequence,
    duration_seconds: Optional[float],
    *,
    media_url: Optional[str],
    source_page_url: str,
    chunk_plan: Optional[Sequence[dict]] = None,
) -> Optional[str]:
    """The "may end before the meeting did" warning for a transcript WE
    made, or None. Both transcription paths call this one function on the
    finished transcript: the cloud worker (`worker/main.py`, before the
    last chunk's `report_chunk_result()`), `scripts/transcribe_backlog_
    locally.py`'s `transcribe_meeting()`, and `scripts/retranscribe_first_
    chunk.py` (so a spliced transcript keeps the flag).

    Rules (Ryan's yes to build it, 2026-10-16; BACKLOG "Own transcription:
    a warning for a transcript that stops early"):

    1. Same threshold as WO-923 (`looks_partial()`): the last cue is under
       90% of the video AND 10+ minutes are uncovered. Not changed here.
    2. Only the LAST cue is compared. Gaps inside a transcript are normal
       (the voice filter skips silence).
    3. The tail is sampled before warning. Our own transcription covers the
       whole audio, so a short last cue usually means silence after the
       meeting. 30 seconds halfway between the last cue and the video's end
       are read for volume (`media_probe.sample_mean_volume_db()`); a mean
       under `media_probe.TAIL_SILENCE_MAX_MEAN_VOLUME_DB` (-60 dB) is
       silence, and no warning is given. Measured on the two real pages
       the rule flags: page 1676 reads -83 dB after its last cue, Leon
       Valley show 185 reads -71 dB, while speech read -22 to -41 dB.
    4. No reading means no warning. A sample that cannot be cut or read
       (source gone, no volume line) is logged and returns None: on the
       evidence so far a short last cue is more often dead air than a cut,
       so an unproven warning would more likely be wrong.
    5. The length must be real. `None`/0 means "cannot measure": None.
    6. `RTR_PARTIAL_TRANSCRIPT_CHECK=0` switches it off, the same switch as
       the resolve-time check (the test suite sets it to 0).

    `media_url` is what to sample: a remote URL, or a local file such as a
    job's whole-audio cache (no network then). For a WO-79 multi-clip
    meeting pass `chunk_plan` and the sample point is mapped onto the clip
    that holds it (`media_probe.media_position_in_chunk_plan()`).

    The warning carries `PARTIAL_TRANSCRIPT_MARKER`, which is the Archive's
    `_EARLY_TRUNCATION_MARKER`, so it is already wired into the "good
    transcript" checks and the `truncated_transcript` report bucket.
    """
    if not check_enabled():
        return None
    sample_start = own_transcript_tail_sample_start(segments, duration_seconds)
    if sample_start is None:
        return None
    last = last_cue_seconds(segments)

    read_url: Optional[str] = media_url
    read_start = sample_start
    if chunk_plan:
        located = media_probe.media_position_in_chunk_plan(chunk_plan, sample_start)
        read_url, read_start = located if located else (None, sample_start)
    if not read_url:
        logger.warning(
            "Own transcript ends at %.0fs of %.0fs, but there is no media to "
            "sample the tail from -- no early-end warning",
            last,
            duration_seconds,
        )
        return None

    try:
        mean_volume = await media_probe.sample_mean_volume_db(
            read_url, start=read_start, source_page_url=source_page_url
        )
    except Exception:
        logger.warning(
            "Tail sample of %s at %.0fs failed -- no early-end warning",
            read_url,
            read_start,
            exc_info=True,
        )
        return None
    if mean_volume is None:
        logger.warning(
            "Own transcript ends at %.0fs of %.0fs and the tail at %.0fs could "
            "not be read -- no early-end warning",
            last,
            duration_seconds,
            sample_start,
        )
        return None
    if media_probe.is_silent_mean_volume(mean_volume):
        logger.info(
            "Own transcript ends at %.0fs of %.0fs; the tail at %.0fs is silent "
            "(%.1f dB) -- dead air after the meeting, no warning",
            last,
            duration_seconds,
            sample_start,
            mean_volume,
        )
        return None
    logger.info(
        "Own transcript ends at %.0fs of %.0fs and the tail at %.0fs has sound "
        "(%.1f dB) -- adding the early-end warning",
        last,
        duration_seconds,
        sample_start,
        mean_volume,
    )
    return own_transcript_early_end_text(last, duration_seconds)


# --- A source that ends before its stated length (WO-2042) ----------------
#
# Some files hold less audio than their container says. Measured 2026-12-18
# (WO-2040): Maywood CA's mp4 states 2,711 s but the audio stops near
# 2,147 s ("partial file"); Falls Church VA's Granicus HLS (4,246 s) decodes
# only 131 s of a 300 s window from 3,900 s; Moultonborough NH's last chunk
# never decodes. Only the planned last chunk may come up short (WO-935), so
# these jobs failed the same chunk on every try and were re-run every 30
# days. Both transcription paths now ask this check after a chunk fails
# short or undecodable: when nothing after that chunk decodes either, the
# chunk is taken as the real end and the job finishes with what is there.
#
# No warning is added for this. The transcript then covers the whole real
# recording; the file's stated length is simply wrong. The ordinary early-
# end check still runs on the finished transcript, and it already says
# nothing when the tail cannot be read.
SOURCE_END_FAILURE_REASONS = ("isn't decodable", "output is only", "produced no output")
# Where to look for audio after the failed chunk: its own end, and one
# minute before the stated end.
SOURCE_END_LAST_SAMPLE_BEFORE_END_SECONDS = 60.0


def is_source_end_failure(reason: Optional[str]) -> bool:
    """True when a chunk's extraction error says the audio was short or
    undecodable -- the two ways a file that ends early fails. A timeout or
    an HTTP error is not this."""
    return bool(reason) and any(r in reason for r in SOURCE_END_FAILURE_REASONS)


async def no_audio_after(
    media_url: str,
    *,
    after_seconds: float,
    duration_seconds: Optional[float],
    source_page_url: str,
) -> bool:
    """True when no 30-second sample from `after_seconds` to the stated end
    can be read at all (WO-2042). Silence that decodes is still audio, so it
    returns False. Nothing left to sample (the failed chunk was the last)
    returns True. A stated length that is missing returns False: no
    guessing."""
    if not duration_seconds:
        return False
    points = sorted(
        {
            p
            for p in (
                after_seconds,
                duration_seconds - SOURCE_END_LAST_SAMPLE_BEFORE_END_SECONDS,
            )
            if after_seconds <= p < duration_seconds - 5
        }
    )
    for point in points:
        mean_volume = await media_probe.sample_mean_volume_db(
            media_url, start=point, source_page_url=source_page_url
        )
        if mean_volume is not None:
            logger.info(
                "Audio still decodes at %.0fs of %s -- not the end of the source",
                point,
                media_url,
            )
            return False
    return True


# --- A recording with no sound at all (WO-2051) ---------------------------
#
# Some recordings are silent from start to end at the source. Transcribing
# one costs the whole job and yields nothing: job 15057 (a Yazoo City MS test
# clip, 2026-12-23) spent about 19 minutes on 24 chunks at -87 dB.
#
# Byte-identical to archive/db/crud.py's NO_SOUND_WARNING: nothing here may
# import from archive/, so tests/test_silent_recording_check.py checks the
# two match.
NO_SOUND_WARNING = (
    "This recording has no sound at the source: every part we checked is "
    "silent, so there is nothing to transcribe."
)
SILENCE_MIN_SAMPLES = 5
# A long recording gets more than five samples. Five spread over a 4-hour
# file sit 48 minutes apart, so a 20-minute meeting before hours of dead air
# would fall between them and be labelled silent.
SILENCE_MAX_SAMPLE_GAP_SECONDS = 300.0


def silence_check_enabled() -> bool:
    return os.environ.get("RTR_SILENCE_CHECK", "1") != "0"


def silence_sample_points(duration_seconds: float) -> list[float]:
    """Centres of the 30-second samples, evenly spread over the recording:
    at least five, and never more than five minutes apart. The middle comes
    first: a recording with sound is most likely to have it there, and the
    first sample with sound ends the check."""
    count = max(
        SILENCE_MIN_SAMPLES,
        math.ceil(duration_seconds / SILENCE_MAX_SAMPLE_GAP_SECONDS),
    )
    points = [duration_seconds * (i + 0.5) / count for i in range(count)]
    middle = points.pop(count // 2)
    return [middle, *points]


async def recording_is_silent(
    media_url: Optional[str],
    *,
    duration_seconds: Optional[float],
    source_page_url: str,
    chunk_plan: Optional[Sequence[dict]] = None,
    first_chunk_path: Optional[Path] = None,
) -> bool:
    """True only when every sample across the whole recording was read and
    every one is silent (`media_probe.is_silent_mean_volume()`, -60 dB).
    Used by both transcription paths: `worker/main.py` and `scripts/
    transcribe_backlog_locally.py`.

    An unreadable sample, an unknown length, or any error gives False: no
    reading is not a finding, and the job then runs as it always did.

    `first_chunk_path` is the first chunk's audio, already on local disk.
    When given, it is measured first, and if it has sound the answer is
    False with no network request. So an ordinary meeting pays one local
    decode. A silent first chunk alone proves nothing (a meeting can open
    with a long wait), so the rest is then sampled.

    `media_url` may be a local file. For a multi-clip meeting pass
    `chunk_plan`; each sample is mapped onto the clip that holds it."""
    if not silence_check_enabled() or not duration_seconds or duration_seconds <= 0:
        return False
    try:
        if first_chunk_path is not None:
            _decodable, volume = await media_probe._mean_volume_db(first_chunk_path)
            if not media_probe.is_silent_mean_volume(volume):
                return False
        points = silence_sample_points(duration_seconds)
        for point in points:
            start = max(0.0, point - media_probe.TAIL_SILENCE_SAMPLE_SECONDS / 2)
            read_url, read_start = media_url, start
            if chunk_plan:
                located = media_probe.media_position_in_chunk_plan(chunk_plan, start)
                read_url, read_start = located if located else (None, start)
            if not read_url:
                return False
            volume = await media_probe.sample_mean_volume_db(
                read_url, start=read_start, source_page_url=source_page_url
            )
            if not media_probe.is_silent_mean_volume(volume):
                logger.info(
                    "Silence check of %s: %s at %.0fs -- not a silent recording",
                    source_page_url,
                    "no reading" if volume is None else f"{volume:.1f} dB",
                    start,
                )
                return False
    except Exception:
        logger.warning(
            "Silence check of %s failed -- treating it as not silent",
            source_page_url,
            exc_info=True,
        )
        return False
    logger.info(
        "Silence check of %s: all %d samples are silent -- no sound at the source",
        source_page_url,
        len(points),
    )
    return True


DurationProbe = Callable[[str, str], Awaitable[Optional[float]]]


async def _default_probe(media_url: str, source_url: str) -> Optional[float]:
    return await asyncio.wait_for(
        probe_duration(media_url, source_page_url=source_url),
        timeout=PROBE_TIMEOUT_SECONDS,
    )


async def flag_partial_transcript(
    result: ResolvedMeeting, *, probe: Optional[DurationProbe] = None
) -> ResolvedMeeting:
    """Add the partial-transcript warning to `result` when warranted.
    Idempotent and never raises: any failure just means no check."""
    try:
        if not check_enabled() or not result.segments or not result.video_url:
            return result
        if any(PARTIAL_TRANSCRIPT_MARKER in w for w in result.transcript_warnings):
            return result
        duration = result.video_duration_seconds
        if duration is None:
            if result.video_format not in _PROBEABLE_FORMATS:
                return result
            duration = await (probe or _default_probe)(
                result.video_url, result.source_url
            )
            if duration is None:
                return result
            result.video_duration_seconds = float(duration)
        last = last_cue_seconds(result.segments)
        if looks_partial(last, duration):
            result.transcript_warnings = [
                *result.transcript_warnings,
                partial_transcript_warning(last, duration),
            ]
    except Exception:  # noqa: BLE001 -- a quality check must never break a resolve
        logger.exception("partial-transcript check failed for %s", result.source_url)
    return result

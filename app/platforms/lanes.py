"""Which of our machines may fetch a meeting's video (WO-2091).

One list, read at every point where transcription work starts, so a video
the Render workers can never read does not reach them and is not counted as
a failure. Anything not listed stays on Render: a wrong entry here would
turn away a site that works, so add one only with live evidence, and never
for a site Render has transcribed recently.

This is about fetching VIDEO. A Viebit meeting whose captions the city
turned on still gets its transcript from those captions.
"""

from typing import Optional
from urllib.parse import urlparse

RENDER = "render"
YOUTUBE_DRIP = "youtube-drip"
VIMEO_DRIP = "vimeo-drip"
NOBODY = "nobody"

# Platforms whose link is the video itself, with no meeting page around it.
# Here, not in queue_probe.py, because the Archive reads it while saving a page
# and that module imports yt_dlp, which the Archive does not install (WO-2095).
BARE_VIDEO_LINK_PLATFORMS = frozenset({"youtube", "vimeo", "direct_file"})

# kind -> (lane, hosts, why)
_LANES = {
    # CLAUDE.md: only the drip Mac makes YouTube requests.
    "youtube": (YOUTUBE_DRIP, ("youtube.com", "youtu.be"), "it is on YouTube"),
    # Vimeo challenges Render's address (WO-1120).
    "vimeo": (VIMEO_DRIP, ("vimeo.com",), "it is on Vimeo"),
    # vbfast-vod.viebit.com/robots.txt forbids all robots (WO-2009).
    "viebit": (NOBODY, ("viebit.com",), "Viebit's robots.txt forbids it"),
}


def _kind_of(platform, video_format, video_url) -> Optional[str]:
    for value in (video_format, platform):
        if (value or "").lower() in _LANES:
            return (value or "").lower()
    host = (urlparse(video_url or "").hostname or "").lower()
    for kind, (_lane, hosts, _why) in _LANES.items():
        if any(host == h or host.endswith("." + h) for h in hosts):
            return kind
    return None


def lane_for(platform=None, video_format=None, video_url=None) -> str:
    """The lane that may fetch this video. A page with no stored video goes
    to Render: its re-resolve may still find a readable file."""
    kind = _kind_of(platform, video_format, video_url)
    return _LANES[kind][0] if kind else RENDER


def wrong_lane_reason(result) -> Optional[str]:
    """For a fresh ResolvedMeeting on a Render worker: None when Render may
    fetch it, else the reason to record. A `server_media_url` (ChampDS) is
    what the worker would really download, so it decides alone."""
    server_url = getattr(result, "server_media_url", None)
    kind = (
        _kind_of(None, None, server_url)
        if server_url
        else _kind_of(None, result.video_format, result.video_url)
    )
    if kind is None:
        return None
    lane, _hosts, why = _LANES[kind]
    if lane == NOBODY:
        return "[Robots.txt] No machine of ours may fetch this video: " + why + "."
    return f"[Wrong lane] Render cannot fetch this video: {why}. The drip Mac can."

"""A switch for one resolve: do not ask YouTube or Vimeo for anything.

Why (WO-2081): rtr-upcoming's nightly recordings search runs on Render and
sends this service the one meeting page it found. When that page's video turns
out to be on YouTube or Vimeo, the answer rtr-upcoming needs is a link to it,
and the link is built from the video's id. Asking YouTube for captions there
would add automatic requests that nobody asked for (CLAUDE.md: YouTube is
fetched only by the drip Mac).

`scripts/youtube_fetch_guard.py` cannot do this job in the web service. It
changes the whole process, so it would also stop a reader who pastes a YouTube
link at the same moment. This is a `ContextVar`: it is on for the task that
sets it, and for the threads `asyncio.to_thread()` starts from it, and off for
every other request.

    with no_external_video_requests():
        result = await finder.resolve(url)

While it is on, the YouTube and Vimeo adapters return the playable video with
no title, date or captions, and no channel is searched.
"""

from contextlib import contextmanager
from contextvars import ContextVar

_OFF: ContextVar[bool] = ContextVar("external_video_requests_off", default=False)


def external_video_requests_off() -> bool:
    return _OFF.get()


@contextmanager
def no_external_video_requests():
    token = _OFF.set(True)
    try:
        yield
    finally:
        _OFF.reset(token)

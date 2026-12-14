"""Shared headless-browser fetch for Cloudflare-JS-challenge-gated sources.

Every other adapter in this repo is a plain `aiohttp.ClientSession.get()` --
this is the one genuinely new kind of dependency, added deliberately (not
defaulted into) after confirming plain HTTP requests can't get past a real
Cloudflare "Just a moment..." JS challenge, and that there's no lighter
workaround: a real visitor's own browser passes it fine, but neither a
server-side `aiohttp` request (realistic headers alone don't help, unlike
Granicus's simpler Referer-only 403) nor a client-side `fetch()` from the
visitor's browser (blocked by CORS on both known real cases) can reach the
page on this app's behalf. See BACKLOG_DONE.md for the full investigation
(Minneapolis LIMS and SLC's meeting-recap pages, the two real cases this
was built for).

**The fix that actually worked, confirmed live against both real sites,
is much smaller than a full "stealth" setup**: a plain headless Chromium
launch alone still gets served the Cloudflare challenge page (confirmed
live against Minneapolis LIMS) -- Playwright's default context sends a
User-Agent string that identifies itself as a headless browser, an easy
signal for Cloudflare's bot detection to key on. Setting a normal desktop
Chrome User-Agent + a real viewport size (nothing else -- no stealth
plugins, no `--disable-blink-features=AutomationControlled`, no extra
wait time) was sufficient for both sites tested. Confirmed by isolating
each variable independently before combining them, not assumed.

A single Chromium instance is launched lazily on first use and reused
across requests (real cold-launch cost, confirmed live: ~1-2s just to
start the browser, on top of page-load/challenge-resolution time) --
launching fresh per-request would make every Cloudflare-gated resolve
noticeably slower than it needs to be. Guarded by a lock so concurrent
first-callers don't race to launch two browsers.

**Real production incident, 2026-08-09, confirmed the deployment risk
flagged above: `render.yaml`'s `playwright install --with-deps chromium`
build step did not leave a working browser binary where the running
service looks for it** -- a real user hit `BrowserType.launch: Executable
doesn't exist at /opt/render/.cache/ms-playwright/...` on a real
Minneapolis LIMS resolve, and Playwright's own multi-line ASCII-art error
message leaked verbatim onto the page (`app/main.py`'s `/api/resolve`
catches any `Exception` from `finder.resolve()` and shows `str(e)`
directly -- fine for every other adapter's typically-short exceptions,
not fine for this one). Root cause of the missing binary itself is still
unconfirmed (possibilities: the Render service isn't actually
Blueprint-synced to this repo's `render.yaml`, so the dashboard's own
build command never picked up the change; `--with-deps`'s apt-get step
silently failing without permissions in Render's build environment; a
build-time-vs-runtime `$HOME`/cache-path mismatch) -- worth checking
Render's actual build logs directly, not just guessing from here.

**`_get_browser()` below now self-heals**: if the browser fails to
launch because the binary is missing, it runs `playwright install
chromium` once, right there in the running process, and retries -- so a
misconfigured/incomplete build step doesn't leave this permanently
broken until a redeploy. This does NOT replace fixing the real build
step (see BACKLOG.md) -- it's a safety net, and the self-heal itself
costs real time (a real browser download) on whichever request first
triggers it after each process start, and won't survive a restart on a
host with an ephemeral filesystem. `fetch_via_browser()` also now raises
a short, clean message instead of letting Playwright's own multi-line
error text reach a real visitor's page.

**Real production incident, 2026-09-02: that self-heal used to call
`subprocess.run()` directly from `_get_browser()`, which is awaited from
the startup lifespan** -- since this app runs a single-threaded asyncio
event loop, that blocked *everything* (including Render's own
`/api/health` polling) for up to the install's 300s timeout on every
restart where the binary wasn't where the running service expected it.
Render's health checks starved during that window, concluded the
instance was unresponsive, and restarted it -- so a browser that needed
to self-heal turned into ~10 minutes of the whole site returning 502,
not just Cloudflare-gated resolves failing. `_install_chromium()` is now
run via `asyncio.to_thread()` so it can't block other requests or health
checks while it downloads. This doesn't fix why the build-time install
isn't reliably surviving to runtime (see BACKLOG.md) -- it fixes the
blast radius of that still-open gap.

**Real production incident, 2026-08-09: `worker/main.py` imports
`app.platforms` (for fresh video_url re-resolution before each
transcription chunk -- see its module docstring), which registers every
adapter including this one -- but `playwright` is deliberately absent
from `worker/requirements.txt` (kept lean on purpose, see that file's
own comment). A top-level `from playwright.async_api import ...` here
meant just importing this module crashed the *entire* worker process at
startup with `ModuleNotFoundError`, taking down every job (not just
LIMS/SLC ones) -- confirmed live from a real Render worker crash log.
Made the import lazy/optional below so `register_all_finders()` always
succeeds regardless of whether playwright is installed; only a resolve
that actually needs a real browser (LIMS/SLC specifically) fails, with
the same clean `HeadlessBrowserUnavailable` message as the
missing-binary case above -- not a whole-service outage. The worker
still can't itself do a Cloudflare-gated re-resolve until playwright is
added to its own requirements/Dockerfile too (a real, separate
decision, given the image-size/build-time cost of a full Chromium
install -- not made here, see BACKLOG.md).
"""

import asyncio
import logging
import subprocess
import sys
from typing import Callable, Optional, Tuple
from urllib.parse import urlparse

try:
    from playwright.async_api import Browser, Route, async_playwright
except ImportError:
    Browser = None  # type: ignore[assignment,misc]
    Route = None  # type: ignore[assignment,misc]
    async_playwright = None

from ..utils.url_guard import BlockedURLError, check_destination

logger = logging.getLogger("rtr_deeplink.headless_browser")

# Confirmed live 2026-08-09: this specific combination (realistic desktop
# Chrome UA + a real viewport) is what actually matters -- isolated from
# wait-time and --disable-blink-features=AutomationControlled, neither of
# which made a difference on their own.
_REALISTIC_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_VIEWPORT = {"width": 1280, "height": 800}

# How long to let a JS-rendered page settle (scripts run, the player or
# listing fill in) before reading it. Set to 4s when 3s was not reliably
# enough on Minneapolis LIMS (2026-08-09; that page sat behind a
# non-interactive Cloudflare check, which is why older notes describe this
# as "letting a challenge resolve"). WO-1997 (Ryan, 2026-12-14): this is a
# settle wait, never a way to wait out a human check. A caller that can
# recognise a challenge page passes `stop_if`, and a page that IS the
# challenge comes back at once, with no settle wait and no retry.
DEFAULT_WAIT_MS = 4000

_browser: Optional[Browser] = None
_browser_lock = asyncio.Lock()
_playwright_cm = None
_install_attempted = False


class HeadlessBrowserUnavailable(Exception):
    """Raised in place of Playwright's own raw (multi-line, ASCII-art)
    error text, which is not fit to show a real visitor -- see this
    module's docstring for the real 2026-08-09 incident this fixes."""


def _install_chromium() -> bool:
    """Runs `playwright install chromium chromium-headless-shell`, once.
    Real download (tens of seconds to a couple minutes depending on
    network), so this is a last-resort self-heal for a build step that
    didn't work, not a substitute for fixing that build step. Must name
    both browsers -- `playwright install chromium` alone does not pull
    `chromium-headless-shell`, which is what `launch(headless=True)`
    actually needs (root-caused 2026-08-31, see render.yaml's matching
    comment); installing "chromium" alone here used to "succeed" while
    leaving the real missing binary still missing. Returns whether it
    succeeded.

    Blocking (uses `subprocess.run`) -- callers must run this off the event
    loop (`asyncio.to_thread`), never await it directly. Real production
    incident, 2026-09-02: this used to be called straight from `_get_browser`
    (itself awaited from the startup lifespan), which froze the *entire*
    single-threaded event loop -- including Render's own `/api/health`
    polling -- for up to this function's 300s timeout on every restart
    where the build-installed binary wasn't where the running service
    expected it. Render's health checks starved during that window,
    concluded the instance was unresponsive, and restarted it -- turning
    "one adapter's browser is briefly unavailable" into "the whole site is
    down" for ~10 minutes at a time. See BACKLOG.md for the still-open
    question of why the build-time install isn't reliably surviving to
    runtime in the first place; this fix addresses the blast radius, not
    that root cause."""
    global _install_attempted
    if _install_attempted:
        return False
    _install_attempted = True
    logger.warning(
        "Chromium binary missing -- attempting a runtime "
        "`playwright install chromium chromium-headless-shell`."
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "playwright",
                "install",
                "chromium",
                "chromium-headless-shell",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            logger.error("Runtime playwright install failed: %s", result.stderr[-2000:])
            return False
        logger.warning("Runtime playwright install succeeded.")
        return True
    except Exception:
        logger.exception("Runtime playwright install raised.")
        return False


async def _get_browser() -> Browser:
    global _browser, _playwright_cm
    if async_playwright is None:
        raise HeadlessBrowserUnavailable(
            "This meeting needs a real browser to load, and it isn't available right now."
        )
    if _browser is not None:
        return _browser
    async with _browser_lock:
        if _browser is not None:  # another caller won the race while we waited
            return _browser
        _playwright_cm = async_playwright()
        playwright = await _playwright_cm.start()
        try:
            _browser = await playwright.chromium.launch(headless=True)
        except Exception as e:
            if "Executable doesn't exist" not in str(e) or not await asyncio.to_thread(
                _install_chromium
            ):
                raise HeadlessBrowserUnavailable(
                    "This meeting needs a real browser to load, and it isn't available right now."
                ) from e
            logger.warning(
                "Chromium binary was missing; self-heal install succeeded, "
                "retrying launch.",
                exc_info=True,
            )
            _browser = await playwright.chromium.launch(headless=True)
        return _browser


async def warm_up() -> None:
    """Launches the shared browser (including the runtime self-heal
    install if the binary is missing) once, at app startup, instead of
    waiting for the first real Cloudflare-gated resolve to pay that cost.
    Two real reasons this matters, not just tidiness: (1) a cold Chromium
    launch is real, measured latency (~1-2s) -- without this, whichever
    real visitor happens to be the first to hit Minneapolis LIMS or SLC
    after each deploy/restart eats that delay live; (2) a broken install
    (this repo's own real 2026-08-09 incident) now fails loudly in
    startup/deploy logs, where it's actually visible, instead of silently
    waiting to surface as a raw error on some future visitor's page.
    Caller (app/main.py's lifespan) is expected to catch and log any
    exception here, matching how `init_models()` failing doesn't stop the
    app from serving everything else it doesn't depend on."""
    await _get_browser()


async def _guard_route(route: "Route") -> None:
    """Playwright request interceptor, installed on every context below --
    a real browser follows redirects and loads sub-resources entirely on
    its own, with no concept of this app's SSRF guard. `page.goto()`'s own
    URL passing check_destination() once (see fetch_via_browser) doesn't
    cover a server-side redirect the browser follows mid-navigation, which
    is exactly the gap this closes. Runs for every request the page makes,
    not just the top-level navigation -- a route handler can't selectively
    apply to only navigations without dropping that same protection for
    redirects Playwright treats as ordinary requests."""
    try:
        await check_destination(route.request.url)
    except BlockedURLError:
        await route.abort()
        return
    await route.continue_()


async def fetch_via_browser(
    url: str,
    *,
    wait_ms: int = DEFAULT_WAIT_MS,
    stop_if: Optional[Callable[[str], bool]] = None,
) -> str:
    """Loads `url` in a real (headless) Chromium tab and returns the
    rendered HTML -- for a source a plain HTTP request cannot read (a
    JS-rendered page, or one that answers plain clients with a challenge).
    Each call gets its own browser context (cheap relative to the shared
    browser instance itself) so concurrent fetches don't share
    cookies/state with each other.

    `stop_if` (WO-1997): checked on the page as first loaded; when it is
    true (the page is a human check) that HTML is returned at once, with
    no settle wait. Nothing here clicks, solves or reloads a challenge."""
    await check_destination(url)
    browser = await _get_browser()
    context = await browser.new_context(
        user_agent=_REALISTIC_USER_AGENT, viewport=_VIEWPORT
    )
    try:
        await context.route("**/*", _guard_route)
        page = await context.new_page()
        await page.goto(url, timeout=20000)
        if stop_if is not None:
            first = await page.content()
            if stop_if(first):
                return first
        await page.wait_for_timeout(wait_ms)
        return await page.content()
    finally:
        await context.close()


# Hosts no headless load in this module may ever reach, whatever a page asks
# for (CLAUDE.md: YouTube is fetched only by the drip Mac). `fetch_via_browser()`
# above never needed this because its callers only open non-YouTube pages;
# `fetch_api_reply_via_browser()` is new and takes the same belt-and-braces.
_NEVER_LOAD_SUFFIXES = (
    "youtube.com",
    "youtu.be",
    "googlevideo.com",
    "youtube-nocookie.com",
    "ytimg.com",
)


def _is_never_load_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in _NEVER_LOAD_SUFFIXES)


async def _guard_route_api_capture(route: "Route") -> None:
    """`_guard_route` plus a hard stop on YouTube hosts."""
    if _is_never_load_host(route.request.url):
        await route.abort()
        return
    await _guard_route(route)


async def fetch_api_reply_via_browser(
    page_url: str,
    *,
    reply_url_contains: str,
    timeout_ms: int = 30000,
) -> Optional[Tuple[int, str]]:
    """Loads `page_url` in a real (headless) Chromium tab and returns
    `(status, body_text)` of the first GET reply whose URL contains
    `reply_url_contains`, or None when no such reply arrives in time.

    For a source whose data call carries a token that only the vendor's own
    script, running inside a real page, can mint (AV Capture All's AWS WAF
    token). The page makes the call itself; this only reads the answer. No
    header is built or replayed here. Same SSRF guard, shared browser and
    per-call context as `fetch_via_browser()`; raises
    `HeadlessBrowserUnavailable` when no browser can start."""
    await check_destination(page_url)
    browser = await _get_browser()
    context = await browser.new_context(
        user_agent=_REALISTIC_USER_AGENT, viewport=_VIEWPORT
    )
    try:
        await context.route("**/*", _guard_route_api_capture)
        page = await context.new_page()

        def _wanted(response) -> bool:
            return (
                reply_url_contains in response.url and response.request.method == "GET"
            )

        try:
            async with page.expect_response(_wanted, timeout=timeout_ms) as waiting:
                await page.goto(
                    page_url, wait_until="domcontentloaded", timeout=timeout_ms
                )
            response = await waiting.value
            return response.status, await response.text()
        except Exception as exc:  # Playwright TimeoutError, navigation or body errors
            logger.warning(
                "headless API capture for %s found no reply: %s: %s",
                page_url,
                type(exc).__name__,
                str(exc).splitlines()[0] if str(exc) else "",
            )
            return None
    finally:
        await context.close()

"""Host facts detect_platform() needs from adapters that import yt_dlp.

Keep this module free of adapter imports (WO-2095). The Archive calls
detect_platform() while saving a page and does not install yt_dlp, so an
import of proudcity.py or boarddocs.py there fails in production only.
"""

import re
from urllib.parse import urlparse

BOARDDOCS_HOST = "go.boarddocs.com"
# Tenant path shape confirmed live on all 6 tenants checked:
# `/{st}/{slug}/Board.nsf/...` -- `st`/`slug` are lowercase in every real
# example seen, but this doesn't assume that (lowered by boarddocs.py).
BOARDDOCS_TENANT_PATH_RE = re.compile(
    r"^/([A-Za-z0-9]+)/([A-Za-z0-9_-]+)/Board\.nsf(?:/|$)"
)


def is_boarddocs_tenant_url(url: str) -> bool:
    """True for any `go.boarddocs.com/{st}/{slug}/Board.nsf/...` URL --
    tenant-level (`Public`, `vpublic?open`) or meeting-level
    (`goto?open&id=...`) alike. Used by `detect_platform()`."""
    parsed = urlparse(url)
    if parsed.netloc.lower() != BOARDDOCS_HOST:
        return False
    return BOARDDOCS_TENANT_PATH_RE.match(parsed.path) is not None


# How this list is built: see proudcity.py.
PROUDCITY_KNOWN_DOMAINS = frozenset(
    {
        # Live-verified 2026-08-26 with a real, current `meeting` post
        # type and a real resolved video -- see BACKLOG_DONE.md.
        "townoffairfaxca.gov",
        "www.cityofbelvedere.org",
        "www.cityofsanrafael.org",
        "www.somervillenj.org",
        "www.holyoke.org",
        "cityofmiamisburg.com",
        "santa-ana.gov",
        "www.colma.ca.gov",
        # Added the same day, second enumeration/push round -- real video
        # confirmed and pushed:
        "delawarecounty.in.gov",
        "www.cityofmontclair.org",
        "elatownship.gov",
        "cityofpalmview.gov",
        "www.westhamptonbeach.gov",
        # Confirmed real (agenda content pushed) but no video found on the
        # meeting checked -- included so a re-resolve gets the reliable
        # jurisdiction/agenda_items treatment rather than generic_fallback's
        # best-effort one, not because video is expected here.
        "www.johnsoncitytx.org",
        "wilmingtonohio.gov",
        "www.hellamtownship.gov",
        "mckenziecountynd.gov",
        "alvordtx.gov",
        "cherrytownship.com",
        "franklin-twp.org",
    }
)

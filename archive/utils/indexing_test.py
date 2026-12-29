"""The meetings that get extra internal links during the Google indexing
test (started 2026-12-29).

Why this exists: Search Console showed Google had fetched only 405 new
URLs in 90 days and held 12,242 pages as "Discovered - currently not
indexed". The test asks one question: does a plain link from the home
page and from the meeting's state page get a page fetched and kept?

`archive/data/indexing_test_links.csv` holds the 50 TEST pages only. The
50 comparison pages get no links, so they are deliberately not in this
repo's code path; the full list of 100 (test and comparison) is in
rtr-business `research/search_console_2026-12-28/`.

To end the test, empty the CSV down to its header row. Every caller
treats an empty or missing file as "no list", and both templates render
nothing for an empty list.
"""

import csv
import logging
from datetime import date
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

LINKS_FILE = Path(__file__).parent.parent / "data" / "indexing_test_links.csv"

_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _slug_from_url(url: str) -> str:
    """`https://redtaperecordings.com/m/<slug>` -> `<slug>`. A bare slug
    passes through unchanged."""
    url = (url or "").strip()
    if "/m/" in url:
        url = url.rsplit("/m/", 1)[1]
    return url.split("?", 1)[0].strip("/")


def _display_date(iso: str) -> str:
    """`2026-09-02` -> `Sep 2, 2026`. An unreadable date renders as
    nothing rather than as a guess."""
    try:
        d = date.fromisoformat((iso or "").strip())
    except ValueError:
        return ""
    return f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"


@lru_cache(maxsize=1)
def linked_meetings() -> tuple:
    """Every row of the CSV, in file order (largest government first).
    Cached for the life of the process: the file only changes with a
    deploy."""
    try:
        with open(LINKS_FILE, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return ()
    except Exception:
        logger.exception("Could not read %s", LINKS_FILE)
        return ()
    out = []
    seen = set()
    for row in rows:
        slug = _slug_from_url(row.get("url", ""))
        if not slug or slug in seen:
            continue
        seen.add(slug)
        out.append(
            {
                "slug": slug,
                "government": (row.get("government") or "").strip(),
                "state": (row.get("state") or "").strip().upper(),
                "body": (row.get("body") or "").strip(),
                "date_display": _display_date(row.get("meeting_date", "")),
            }
        )
    return tuple(out)

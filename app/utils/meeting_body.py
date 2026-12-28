"""Checks on a meeting body that a platform states in its own field (WO-2069).

The body never comes from the title (Ryan, 2026-12-28). The title is used
only to refuse a stated body: Morristown TN files "Beer Board" under "City
Council", and Shenandoah County VA files "Planning Commission Work Session
8/27/26" under "Board of Supervisors". A refused body is left blank.
"""

import re
from typing import Optional

_KIND_RE = re.compile(r"council|commission|committee|board", re.I)
_PLANNING_BODY_RE = re.compile(
    r"\b(?:planning|zoning)\b[\w\s&]{0,20}\b(?:board|commission|committee)\b", re.I
)


def _kinds(text: str) -> set:
    return {m.lower() for m in _KIND_RE.findall(text)}


def names_one_body(name: str) -> bool:
    """True for "City Council"; False for "Evergreen Park Videos" (no body)
    and "County Board and Committee of the Whole" (two)."""
    return len(_KIND_RE.findall(name)) == 1


def stated_body(name: Optional[str], title: Optional[str]) -> Optional[str]:
    """`name` as the platform gives it, less a closing "Meetings" ("City
    Council Meetings", Snyder TX's CivicMedia channel), or None when it is empty, is "Other",
    or the title plainly names another kind of body."""
    name = re.sub(r"\s+meetings?$", "", " ".join((name or "").split()), flags=re.I)
    if not name or name.lower() == "other":
        return None
    title = title or ""
    in_name, in_title = _kinds(name), _kinds(title)
    if in_name and in_title and not in_name & in_title:
        return None
    if in_name and _PLANNING_BODY_RE.search(title):
        if not re.search(r"planning|zoning", name, re.I):
            return None
    return name

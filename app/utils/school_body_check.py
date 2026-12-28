"""Does a meeting filed under a school district name some other body?

WO-2060. A school's website can link to a county's or city's video site (a
joint meeting, a budget hearing). A sweep that follows such a link can queue
the council's own meeting with the school district's `gov_id`, and the
Archive trusts a caller's `gov_id`. Real pages filed that way: 14046
(Westmoreland County VA supervisors), 14864 (Fauquier County VA supervisors)
and 15910 (Trumbull CT Town Council).

`council_body_in_school_meeting()` is a plain wording check on the title and
the meeting body. It only sees what those say: a council meeting titled
"Regular Meeting" passes.
"""

import re
from typing import Optional

# Bodies a school district does not have. "Board of Trustees" and "Board of
# Directors" are left out on purpose: school districts use both names.
_COUNCIL_BODY_RE = re.compile(
    r"\b(?:"
    r"(?:city|town|village|borough|county|township|common|municipal)\s+council"
    r"|board\s+of\s+supervisors"
    r"|board\s+of\s+(?:county\s+)?commissioners"
    r"|(?:city|town|county|borough|township)\s+commission(?:ers)?"
    r"|board\s+of\s+select(?:men|persons?)|select\s*board"
    r"|board\s+of\s+alder(?:men|persons?|s)?"
    r"|township\s+committee"
    r"|planning\s+(?:(?:and|&)\s+zoning\s+)?(?:commission|board)"
    r"|zoning\s+(?:commission|board)"
    r"|(?:fire|police)\s+commission"
    r")\b",
    re.IGNORECASE,
)

# Any of these says the school side really is part of the meeting. "Joint"
# covers a council and school board sitting together.
_SCHOOL_SIDE_RE = re.compile(
    r"\b(?:schools?|education|boe|joint|jointly|student)\b", re.IGNORECASE
)


def council_body_in_school_meeting(
    title: Optional[str], meeting_body: Optional[str]
) -> Optional[str]:
    """The council-type body named in a school district's meeting (as
    written), or None when nothing contradicts the school district."""
    text = " | ".join(part for part in (title, meeting_body) if part)
    if _SCHOOL_SIDE_RE.search(text):
        return None
    match = _COUNCIL_BODY_RE.search(text)
    return match.group(0) if match else None

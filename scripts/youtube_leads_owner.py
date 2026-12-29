"""WO-2063: does a meeting belong to the lead's own government?

`assess_identity()` (scripts/youtube_leads_judge.py) compares the channel's
name with the government's name. That cannot tell "Town of Victor" from
"Victor village", and it says nothing about a channel it does not recognise.
Up to 2026-12-28 an unrecognised single video still passed (297 of 1,625
passes): Becker County MN got the Minnesota Senate, St. Louisville village OH
got Louisville KY's council.

`pick_problem()` is the one gate every pick goes through. It reads a title, a
channel name and a list of owners; it makes no request. "Kind" is city, town,
village, borough, township, county or school. A None answer means "no
objection"; any text means a person should look.
"""

import re
import unicodedata
from collections import Counter
from functools import lru_cache
from typing import Collection, FrozenSet, List, Optional, Sequence, Tuple

from app.utils.gov_registry.registry import Government
from app.utils.gov_registry import tables
from app.utils.school_body_check import council_body_in_school_meeting

SCHOOL = "school"
COUNTY = "county"
# French titles say "conseil municipal", which fits any Canadian municipality.
MUNICIPAL = "municipal"
_LOCAL_KINDS = ("city", "town", "village", "borough", "township")
_KIND_OF_WORD = {
    **{k: k for k in _LOCAL_KINDS},
    "twp": "township",
    "county": COUNTY,
    "parish": COUNTY,
    "ville": MUNICIPAL,
    "municipalite": MUNICIPAL,
    "mrc": COUNTY,
}
_KIND_WORD = "(?:" + "|".join(_KIND_OF_WORD) + ")"
# "Town Hall" and "Village Green" are places, not a kind of government.
_NOT_A_KIND = r"(?! (?:hall|center|centre|square|green|meeting|meetings)\b)"
_BODY = (
    r"(?:council|board|commission|commissioners|committee|trustees|supervisors"
    r"|select\w*|alder\w*|planning|zoning|government)"
)
# In a title a kind counts only where it names a government: "Town of X",
# "Village Board". `@` stands for this government's own name.
_TITLE_KIND_RE = re.compile(
    rf"\b({_KIND_WORD}) (?:of|de|du|d) "
    rf"|\b({_KIND_WORD}) {_BODY}\b"
    rf"|@ ({_KIND_WORD})\b{_NOT_A_KIND}"
    r"|\b\w+ (county)\b"
)
# In a channel's name any kind word counts.
_CHANNEL_KIND_RE = re.compile(rf"\b({_KIND_WORD})\b{_NOT_A_KIND}")
_MUNICIPAL_RE = re.compile(
    r"\b(?:conseil municipal|municipal council|municipality|municipalite|ville de"
    r"|seance (?:ordinaire|extraordinaire|publique|du conseil))\b"
)
_SCHOOL_RE = re.compile(
    r"\bschools? (?:board|committee|district|trustees)\b(?! building)"
    r"|\bpublic schools\b|\bboard of (?:education|ed|school directors)\b|\bboe\b"
    r"|\b\w{0,5}(?:isd|usd)\b|\bcommission scolaire\b|\bcentre de services scolaire\b"
)
_CHANNEL_SCHOOL_RE = re.compile(r"\bschools?\b|\bacademy\b|\bscolaire\b")

# Words in a school district's name that are not its place name.
_DISTRICT_WORDS = frozenset(
    """school schools district districts unified elementary secondary high
    union joint consolidated independent community central free regional area
    public metropolitan cooperative local supervisory exempted""".split()
)
# A place name made only of these names nothing by itself ("Union", "Center").
_COMMON_NAME_WORDS = frozenset(
    """union center centre liberty council commerce economy agenda park lake
    river valley hill hills spring springs grove green oak pine bay beach
    north south east west new old falls creek mill rock cedar fair high big
    little clear grand royal pleasant star summit plain prairie field ridge
    bridge crossing point port mountain central progress independence unity
    harmony concord industry enterprise welcome capital public""".split()
)
# A word beside the name that makes it another place's name: "St. Louisville"
# is not Louisville, "North Andover" is not Andover.
_NAME_BEFORE = frozenset(
    """st ste north south east west new old upper lower mount fort port lake
    san santa los las el la le les glen big little grand saint sainte""".split()
)
_NAME_AFTER = frozenset(
    """heights hills hill park beach falls springs spring grove lake lakes
    valley junction harbor island estates ridge point river bay""".split()
)


# State codes that are also words.
_WORD_CODES = frozenset({"IN", "OR", "ME", "OK", "HI"})


def _tokens(text: Optional[str]) -> List[str]:
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"['\u2019]", "", s).replace("&", " and ")
    out = re.sub(r"[^a-z0-9]+", " ", s).split()
    return [{"saint": "st", "mt": "mount", "ft": "fort"}.get(t, t) for t in out]


def _is_school(gov: Government) -> bool:
    return gov.gov_type == "school_district"


def own_kinds(gov: Government) -> FrozenSet[str]:
    """The kinds this government may be called. Empty when its record does
    not say (a water district, a state board)."""
    if _is_school(gov):
        return frozenset({SCHOOL})
    toks = _tokens(gov.gov_name)
    if gov.gov_id.startswith("ca:csd:"):
        # Canadian names carry no kind, so any municipal kind fits.
        return frozenset({*_LOCAL_KINDS, MUNICIPAL})
    if gov.gov_type == "county":
        # Virginia's independent cities and Alaska's boroughs are filed here.
        return frozenset({COUNTY} | ({"city", "borough"} & set(toks[-1:])))
    if gov.gov_type not in ("municipality", "township"):
        return frozenset()
    if toks[-1:] in (["balance"], ["government"], ["municipality"], ["corporation"]):
        return frozenset({"city", COUNTY})  # Nashville-Davidson, Athens-Clarke
    kinds = {k for k in toks[-2:] if k in _LOCAL_KINDS}
    return frozenset(kinds)


def _names(gov: Government) -> List[Tuple[str, ...]]:
    """The place names that identify this government, longest first."""
    toks = _tokens(re.sub(r"\(.*?\)", " ", gov.gov_name))
    if _is_school(gov):
        number = [t for t in toks if t.isdigit()]
        cut = next(
            (
                i
                for i, t in enumerate(toks)
                if i
                and (t in _DISTRICT_WORDS or t.isdigit())
                and not all(w in _COMMON_NAME_WORDS for w in toks[:i])
            ),
            len(toks),
        )
        base = tuple(toks[:cut])
        if not base or base[0] in _DISTRICT_WORDS:
            return []
        if number and base[-1] == "county":
            # "Will County School District 92": the county has dozens.
            return []
        # "Westerville City School District" is also "Westerville Schools".
        short = base[:-1] if len(base) > 1 and base[-1] == "city" else None
        return [n for n in (base, short) if n]
    if gov.gov_type in ("municipality", "township", "county"):
        if not gov.gov_id.startswith("ca:"):
            while len(toks) > 1 and toks[-1] in (
                *_LOCAL_KINDS,
                "county",
                "parish",
                "charter",
                "plantation",
            ):
                toks = toks[:-1]
        return [tuple(toks)] if toks else []
    return [tuple(toks)] if toks else []


def _find_name(toks: Sequence[str], name: Tuple[str, ...]) -> List[int]:
    n = len(name)
    return [i for i in range(len(toks) - n + 1) if tuple(toks[i : i + n]) == name]


def _masked(text: Optional[str], gov: Government) -> str:
    """The text as plain words, with this government's own name as `@`, so
    "Kansas City" does not read as the kind "city"."""
    toks = _tokens(text)
    for name in _names(gov):
        for i in reversed(_find_name(toks, name)):
            toks[i : i + len(name)] = ["@"]
    return " ".join(toks)


def named_kinds(
    text: Optional[str], gov: Government, *, channel: bool = False
) -> FrozenSet[str]:
    """Every kind of government the text names."""
    if channel:
        # A handle has no spaces: "@TownofChester" says "town of".
        text = re.sub(
            r"(?i)(city|town|village|borough|township|county)of(?=[a-z])",
            r" \1 of ",
            text or "",
        )
    s = _masked(text, gov)
    out = set()
    for m in (_CHANNEL_KIND_RE if channel else _TITLE_KIND_RE).finditer(s):
        out.add(_KIND_OF_WORD[next(g for g in m.groups() if g)])
    if _MUNICIPAL_RE.search(s):
        out.add(MUNICIPAL)
    if _SCHOOL_RE.search(s) or (channel and _CHANNEL_SCHOOL_RE.search(s)):
        out.add(SCHOOL)
        if channel and not _is_school(gov):
            # "Dodge City Public Schools" is a school's channel, not a city's.
            return frozenset({SCHOOL})
    return frozenset(out)


def _other_state(text: Optional[str], gov: Government) -> Optional[str]:
    """The state or province named after a comma ("Spring Hill, TN") when it
    is not this government's."""
    if not gov.state:
        return None
    states = {r.state.upper(): r.name for r in tables.us_states().rows()}
    for m in re.finditer(r",\s*([A-Z]{2})\b(\s*[A-Za-z])?", text or ""):
        code = m.group(1)
        if code in _WORD_CODES and m.group(2):
            continue  # "BOARD MEETING, IN PERSON"
        if code in states and code != gov.state.upper():
            return code
    for code, name in states.items():
        if code != gov.state.upper() and re.search(
            rf",\s*{re.escape(name)}\b(?!\s+(?:st|street|ave|avenue|county)\b)",
            text or "",
            re.I,
        ):
            return code
    return None


@lru_cache(maxsize=1)
def _name_counts() -> Counter:
    """How many governments of one kind share a name in one state."""
    counts: Counter = Counter()
    for table in (
        tables.us_places,
        tables.us_cousubs,
        tables.us_counties,
        tables.us_school_districts,
    ):
        for r in table().rows():
            counts[(r.state.upper(), " ".join(_tokens(r.name)))] += 1
    return counts


# What a school channel puts after its place name when it does not use the
# official name: "Temple Schools", "Clover School District".
_PLAIN_SCHOOL_FORMS = (
    "school district",
    "schools",
    "public schools",
    "public school",
    "public school district",
    "community schools",
    "community school corporation",
    "school corporation",
    "city schools",
    "area schools",
    "district schools",
    "board of education",
    "school board",
    "school committee",
    "boe",
    "sd",
)
# Minnesota's districts are all "Independent School District No. ..." by law,
# and Kansas's all "Unified School District No. ...", whatever the name says.
_STATE_SHORT_FORMS = {"MN": frozenset({"isd"}), "KS": frozenset({"usd"})}


def _short_forms(gov: Government) -> FrozenSet[str]:
    """The letters this district may use after its place name: "usd" for
    "Redondo Beach Unified School District"."""
    toks = _tokens(re.sub(r"\(.*?\)", " ", gov.gov_name))
    out = set(_STATE_SHORT_FORMS.get(gov.state.upper(), ()))
    for name in _names(gov):
        tail = [t for t in toks[len(name) :] if not t.isdigit()]
        if tail[-1:] == ["district"] and "school" not in tail:
            tail.insert(-1, "school")  # Arizona: "Scottsdale Unified District"
        letters = "".join(t[0] for t in tail)
        if len(letters) >= 2 and all(t in _DISTRICT_WORDS for t in tail):
            out.add(letters)
    return frozenset(out)


@lru_cache(maxsize=1)
def _districts_by_name() -> dict:
    """(state, place name) -> the school districts that carry it."""
    out: dict = {}
    for r in tables.us_school_districts().rows():
        gov = Government(
            gov_id=f"us:sd:{r.row_id}",
            gov_name=r.name,
            gov_type="school_district",
            state=r.state,
        )
        for name in _names(gov):
            out.setdefault((r.state.upper(), name), []).append(gov)
    return out


def channel_uses_short_school_name(
    channel_title: Optional[str], gov: Optional[Government]
) -> bool:
    """WO-2078: True when the channel is this district's place name plus a
    school word: "Redondo Beach USD", "Temple ISD Board Meetings", "Clover
    School District". The place name alone is not enough. When districts in
    the state share the place name ("Auburn Union Elementary", "Auburn
    Unified"), only letters that fit this one alone count."""
    if gov is None or not _is_school(gov) or kind_conflict(channel_title, gov):
        return False
    toks = _tokens(channel_title)
    by_name = _districts_by_name()
    state = gov.state.upper()
    for name in _names(gov):
        if all(w in _COMMON_NAME_WORDS for w in name):
            continue
        twins = [g for g in by_name.get((state, name), []) if g.gov_id != gov.gov_id]
        for i in _find_name(toks, name):
            before = toks[i - 1] if i else ""
            rest = toks[i + len(name) :]
            if before in _NAME_BEFORE or not rest:
                continue
            # "New Auburn Schools" is not Auburn's when New Auburn exists.
            if any(
                (state, tuple(toks[j : i + len(name)])) in by_name for j in range(i)
            ):
                continue
            if rest[0] in _short_forms(gov):
                if not any(rest[0] in _short_forms(t) for t in twins):
                    return True
            elif not twins and any(
                rest[: len(f.split())] == f.split() for f in _PLAIN_SCHOOL_FORMS
            ):
                return True
    return False


def shares_its_name(gov: Government) -> bool:
    """True for a name two governments of one kind carry in one state (two
    Edgewood Independent School Districts in Texas). A title cannot tell
    them apart."""
    key = (gov.state.upper(), " ".join(_tokens(gov.gov_name)))
    return _name_counts()[key] > 1


def kind_conflict(
    text: Optional[str], gov: Optional[Government], *, channel: bool = False
) -> Optional[str]:
    """Why the text names a different kind of government, or a different
    state, than `gov`. None when it does not, or when it names both."""
    if gov is None or not text:
        return None
    state = _other_state(text, gov)
    if state:
        return f"names a place in {state}, not {gov.state}"
    if _is_school(gov) and not channel:
        body = council_body_in_school_meeting(text, None)
        if body:
            return f"names {body!r}, and this is a school district"
    own = own_kinds(gov)
    named = named_kinds(text, gov, channel=channel)
    if not own or not named or named & own:
        return None
    if named == {MUNICIPAL} and own & set(_LOCAL_KINDS):
        return None
    return f"names a {'/'.join(sorted(named))}, not a {'/'.join(sorted(own))}"


def title_names_government(title: Optional[str], gov: Optional[Government]) -> bool:
    """True when the title itself names this government and its kind:
    "Lakemore Village Council" for Lakemore village, "Pearland ISD Board" for
    Pearland's school district. "Town Council April Meeting" names no one."""
    if gov is None or kind_conflict(title, gov):
        return False
    toks = _tokens(title)
    own = own_kinds(gov)
    named = named_kinds(title, gov)
    if own and not named & own:
        return False
    if shares_its_name(gov):
        return False
    if _is_school(gov):
        # "City Council Joint Work Session with the Dallas School Board" is
        # the council's meeting: the body named first owns the recording.
        masked = _masked(title, gov)
        council, school = _TITLE_KIND_RE.search(masked), _SCHOOL_RE.search(masked)
        if council and school and council.start() < school.start():
            return False
    for name in _names(gov):
        common = all(w in _COMMON_NAME_WORDS for w in name)
        for i in _find_name(toks, name):
            before = toks[i - 1] if i else ""
            before2 = toks[i - 2] if i > 1 else ""
            after = toks[i + len(name)] if i + len(name) < len(toks) else ""
            if before in _NAME_BEFORE or after in _NAME_AFTER:
                continue
            beside = {
                _KIND_OF_WORD[w]
                for w in (after, before2 if before in ("of", "de") else "")
                if w in _KIND_OF_WORD
            }
            if _is_school(gov):
                # "Wayne Township Board" is not Wayne's school district.
                return True
            if own and beside and not beside & own:
                continue  # "Becker County" is not the city of Becker
            if COUNTY in own and own == {COUNTY} and COUNTY not in beside:
                continue  # a county shares its name with many places
            if common and not beside:
                continue
            return True
    return False


def pick_problem(
    *,
    title: Optional[str],
    channel_title: Optional[str],
    gov: Optional[Government],
    identity_tier: str,
    other_owners: Collection[str] = (),
    confirmed_by_person: bool = False,
) -> Optional[str]:
    """Why this meeting must not be filed under `gov` without a person, or
    None. `other_owners` are the other governments the Archive already files
    this channel under.

    1. The title names another kind of government: always a problem.
    2. The title names this government and its kind: never a problem, also
       on a shared channel.
    3. A channel a person confirmed: no problem.
    4. Otherwise the channel must stand on its own: a recognised name, no
       other kind in it, and no other government already filed under it."""
    conflict = kind_conflict(title, gov)
    if conflict:
        return f"the title {conflict}"
    if title_names_government(title, gov) or confirmed_by_person:
        return None
    if identity_tier == "needs-human":
        return "the channel is not recognised and the title does not name this government and its kind"
    conflict = kind_conflict(channel_title, gov, channel=True)
    if conflict:
        return f"the channel {conflict}, and the title does not name this government"
    if other_owners:
        return (
            "the Archive files this channel under "
            f"{', '.join(sorted(other_owners)[:3])}, and the title does not "
            "name this government"
        )
    return None

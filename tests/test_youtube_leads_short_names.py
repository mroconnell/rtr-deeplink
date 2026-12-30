"""WO-2078: a school channel that uses the short form of the district's name.
Names and channels are real ones from the Archive. No network."""

import pytest

from app.utils.gov_registry import tables
from app.utils.gov_registry.registry import government_for_id
from scripts.youtube_leads_judge import _norm_words, assess_identity
from scripts.youtube_leads_owner import channel_uses_short_school_name


def _gov(name, state):
    ids = [
        r.row_id
        for r in tables.us_school_districts().rows()
        if r.name == name and r.state == state
    ]
    assert len(ids) == 1, (name, state, ids)
    return government_for_id(f"us:sd:{ids[0]}")


@pytest.mark.parametrize(
    "name, state, channel",
    [
        ("Redondo Beach Unified School District", "CA", "Redondo Beach USD"),
        ("Jurupa Unified School District", "CA", "Jurupa USD Board Meetings"),
        ("Scottsdale Unified District", "AZ", "Scottsdale USD"),
        ("Dansville Central School District", "NY", "Dansville CSD"),
        ("Bremen Public Schools", "IN", "Bremen School Board"),
        ("Gary Community School Corporation", "IN", "Gary Schools"),
    ],
)
def test_the_short_form_is_recognised(name, state, channel):
    assert channel_uses_short_school_name(channel, _gov(name, state))


@pytest.mark.parametrize(
    "name, state, channel",
    [
        # The place name alone, or a town's own channel.
        ("Redondo Beach Unified School District", "CA", "Redondo Beach"),
        ("Redondo Beach Unified School District", "CA", "City of Redondo Beach"),
        # Letters that stand for another kind of district.
        ("Redondo Beach Unified School District", "CA", "Redondo Beach UHSD"),
        # Another district's longer name.
        ("Windsor School District", "CT", "East Windsor Schools"),
        ("Milford School District", "CT", "New Milford Public Schools"),
        ("Sierra Unified School District", "CA", "Sierra Sands USD"),
    ],
)
def test_another_body_is_not(name, state, channel):
    assert not channel_uses_short_school_name(channel, _gov(name, state))


def test_districts_that_share_a_place_name_need_their_own_letters():
    gov = _gov("Whitefish Elementary School District", "MT")
    assert not channel_uses_short_school_name("Whitefish Schools", gov)


def test_the_name_check_uses_it():
    gov = _gov("Redondo Beach Unified School District", "CA")
    v = assess_identity(
        channel_title="Redondo Beach USD",
        channel_description="",
        gov_name=gov.gov_name,
        gov_state="CA",
        gov_kind=gov.gov_type,
        linked_from_gov_site=False,
        kind="channel",
        gov=gov,
    )
    assert v.tier == "medium"


@pytest.mark.parametrize(
    "official, channel",
    [
        ("Plymouth charter township", "Plymouth Township"),
        ("St. Tammany Parish", "St Tammany"),
        ("Saint-Ferréol-les-Neiges", "Saint-Ferreol-les-Neiges"),
    ],
)
def test_accents_charter_and_parish_do_not_block_a_match(official, channel):
    assert _norm_words(official) <= _norm_words(channel)

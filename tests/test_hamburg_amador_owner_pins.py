"""Hamburg, NY and Amador, CA: two pins named the wrong same-named government.

Checked 2026-12-24 (evidence in the rows of `tenant_overrides.csv`). The Town of
Hamburg's Swagit and CivicPlus accounts were pinned to the Village of Hamburg,
and an Amador City council video was pinned to Amador County.
"""

import pytest

from app.utils.gov_registry.resolver import resolve_government

HAMBURG_TOWN = "us:cousub:3602931654"
HAMBURG_VILLAGE = "us:place:3631643"
AMADOR_CITY = "us:place:0601514"


@pytest.mark.parametrize("name", [None, "Hamburg, NY"])
@pytest.mark.parametrize(
    "host, path",
    [
        ("hamburgny.new.swagit.com", "/videos/1"),
        ("hamburgny.new.swagit.com", "/videos/398870"),
        ("ny-hamburg.civicplus.com", "/AgendaCenter"),
    ],
)
def test_hamburg_town_accounts_resolve_to_the_town(name, host, path):
    got = resolve_government(name, tenant_host=host, path=path)
    assert got.gov_id == HAMBURG_TOWN


def test_hamburg_village_site_still_resolves_to_the_village():
    got = resolve_government(
        "Hamburg, NY", tenant_host="villageofhamburgny.gov", path="/"
    )
    assert got.gov_id == HAMBURG_VILLAGE


@pytest.mark.parametrize("name", [None, "Amador City, CA"])
def test_amador_city_council_video_resolves_to_the_city(name):
    got = resolve_government(
        name, tenant_host="www.youtube.com", path="/watch?v=buPsnmbebnk"
    )
    assert got.gov_id == AMADOR_CITY

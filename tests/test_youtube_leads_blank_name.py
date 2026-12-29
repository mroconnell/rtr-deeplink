"""WO-2076: a lead without a government name uses the registry's name for its
gov_id. No network."""

import pytest

import scripts.youtube_leads_fetch as leads

TUPELO = "us:place:2874840"


def _read(monkeypatch, name, channel="City of Tupelo", gov_id=TUPELO):
    dump = {
        "channel": channel,
        "channel_id": "UC" + "a" * 22,
        "entries": [
            {
                "id": "abcdefghijk",
                "title": "Council Meeting December 1, 2026",
                "duration": 3600,
            }
        ],
    }
    monkeypatch.setattr(leads, "yt_dump", lambda *a, **k: (dump, None))
    row = {
        "channel_url": "https://www.youtube.com/@one",
        "gov_id": gov_id,
        "government": name,
        "kind": "channel",
        "source_wo": "meeting-finder-2026-09-24",
    }
    return leads.process_row(row)


@pytest.mark.parametrize("name", ["", "  ", None, "Tupelo city"])
def test_a_blank_name_reads_like_the_real_one(monkeypatch, name):
    v = _read(monkeypatch, name)
    assert (v.verdict, v.government.strip()) == ("pass", "Tupelo city")


def test_a_blank_name_does_not_let_another_channel_in(monkeypatch):
    assert _read(monkeypatch, "", channel="Visit Oxford").verdict == "needs-human"


def test_an_id_the_registry_does_not_know_still_needs_a_person(monkeypatch):
    v = _read(monkeypatch, "", gov_id="us:place:0000000")
    assert (v.verdict, v.government) == ("needs-human", "us:place:0000000")

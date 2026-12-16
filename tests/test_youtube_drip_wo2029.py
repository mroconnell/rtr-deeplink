"""WO-2029: a caption track in a language the government does not meet in
goes to the audio lane (Whisper), not onto the site.

On 2026-12-14 the captions lane saved 7 English meetings from YouTube
auto-captions that misheard the speech as Dutch, Spanish or Thai. Those 7
were marked garbled in the Archive on 2026-12-16, so they are wanted
again. The drip must queue them for Whisper on start without asking
YouTube for their captions a second time.

The details below are the drip's own real captions_detail strings for
those pages (~/.rtr/youtube_drip/state.json, 2026-12-16), and the gov_ids
are the pages' real values in the Archive. Page rows are synthetic in
shape only (the transcription-backlog fields the lane reads)."""

import asyncio
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import fetch_youtube_transcripts as fetch  # noqa: E402
from scripts import youtube_drip as yd  # noqa: E402

# slug -> (real gov_id, real captions_detail)
MISHEARD = {
    "fridley-mn": (
        "us:place:2722814",
        "218 segments (language=nl) -> /m/fridley-mn (promoted to default)",
    ),
    "reminderville-oh": (
        "us:place:3966152",
        "281 segments (language=es) -> /m/reminderville-oh (promoted to default)",
    ),
    "north-augusta-sc": (
        "us:place:4550695",
        "140 segments (language=es) -> /m/north-augusta-sc (promoted to default)",
    ),
    "lennox-sd": (
        "us:place:4636380",
        "265 segments (language=es) -> /m/lennox-sd (promoted to default)",
    ),
    "meeting-09f1d6": (
        "us:place:1315984",
        "17 segments (language=es) -> /m/meeting-09f1d6 (promoted to default)",
    ),
    "meeting-e9e55b": (
        "us:place:3819620",
        "6 segments (language=th) -> /m/meeting-e9e55b (promoted to default)",
    ),
    "schenectady-county-ny": (
        "us:county:36093",
        "24 segments (language=th) -> /m/schenectady-county-ny (promoted to default)",
    ),
}
# Real: French captions on a French-majority Ontario township. Must stay.
ALFRED = (
    "alfred-and-plantagenet-on",
    "ca:csd:3502023",
    "3169 segments (language=fr) -> /m/alfred-and-plantagenet-on (promoted to default)",
)


def _row(slug, gov_id, **kw):
    return {
        "slug": slug,
        "platform": "youtube",
        "external_id": None,
        "source_url_normalized": f"https://www.youtube.com/watch?v={slug}",
        "video_url": f"https://www.youtube.com/watch?v={slug}",
        "video_format": "youtube",
        "gov_id": gov_id,
        **kw,
    }


def _state_with_misheard():
    data = yd._empty_state()
    details = {}
    for slug, (_gov, detail) in MISHEARD.items():
        data["captions_done"][slug] = "ingested"
        details[slug] = detail
    data["captions_done"][ALFRED[0]] = "ingested"
    details[ALFRED[0]] = ALFRED[2]
    return data, details


def test_detail_text_is_pinned_to_the_drip_rule():
    rules = {
        text: (reason, to_audio) for text, reason, to_audio in yd.CAPTION_REASON_RULES
    }
    assert rules[fetch.UNEXPECTED_LANGUAGE_DETAIL] == (
        "unexpected_language_captions",
        True,
    )


def test_process_one_detail_classifies_for_whisper():
    # The f-string process_one() builds, with Fridley's real values.
    detail = (
        f"captions only in nl, {fetch.UNEXPECTED_LANGUAGE_DETAIL} "
        "(gov_id=us:place:2722814); left for the audio lane"
    )
    assert yd.classify_caption_detail(detail) == ("unexpected_language_captions", True)


def test_requeue_misheard_takes_the_seven_and_leaves_real_french_alone():
    data, details = _state_with_misheard()
    data["audio_queue"] = [_row("waiting-one", "us:place:2722814")]  # synthetic
    pages = [_row(s, g) for s, (g, _d) in MISHEARD.items()]
    pages.append(_row(ALFRED[0], ALFRED[1]))
    added = yd.requeue_misheard_for_audio(data, pages, details)
    assert added == [(s, "unexpected_language_captions") for s in MISHEARD]
    queued = data["audio_queue"]
    # at the front: they show junk text to readers today
    assert [p["slug"] for p in queued] == [*MISHEARD, "waiting-one"]
    assert queued[0]["gov_id"] == "us:place:2722814"
    # Still "ingested": the captions lane never picks them again, so there
    # is no second captions fetch.
    assert all(data["captions_done"][s] == "ingested" for s in MISHEARD)
    assert yd.pick_caption_page(pages, data["captions_done"], []) is None
    # Safe on every start.
    assert yd.requeue_misheard_for_audio(data, pages, details) == []


def test_requeue_misheard_skips_rows_it_cannot_judge_or_already_tried():
    data, details = _state_with_misheard()
    data["audio_done"]["fridley-mn"] = "ingested"  # Whisper already did it
    data["captions_done"]["lennox-sd"] = "skipped"  # not a saved track
    details["english-one"] = "500 segments (language=en-US) -> /m/english-one"
    data["captions_done"]["english-one"] = "ingested"
    pages = [
        _row("fridley-mn", "us:place:2722814"),
        _row("lennox-sd", "us:place:4636380"),
        _row("english-one", "us:place:2722814"),  # synthetic slug
        # a transcript-wanted row carries no gov_id key: not judged
        {
            k: v
            for k, v in _row("reminderville-oh", None).items()
            if k not in ("gov_id", "video_format")
        },
        # not a YouTube page
        _row("north-augusta-sc", "us:place:4550695", video_format="mp4"),
    ]
    assert yd.requeue_misheard_for_audio(data, pages, details) == []
    assert data["audio_queue"] == []


class _Resp:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self.body


class _Session:
    def __init__(self, body):
        self.body = body
        self.urls = []

    def get(self, url, **kw):
        self.urls.append(url)
        return _Resp(self.body)


def test_requeue_on_start_queues_the_marked_pages_without_youtube(
    tmp_path, monkeypatch
):
    state = yd.State(tmp_path / "state.json")
    data, details = _state_with_misheard()
    state.data["captions_done"].update(data["captions_done"])
    state.data["captions_detail"] = details

    async def wanted(session):
        # transcript-wanted's YouTube rows carry no gov_id
        return [
            {k: v for k, v in _row(s, None).items() if k != "gov_id"} for s in MISHEARD
        ]

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    session = _Session({"pages": [_row(s, g) for s, (g, _d) in MISHEARD.items()]})
    added, retry = asyncio.run(
        yd.requeue_stuck_audio_on_start(session, state, tmp_path)
    )
    assert added == [(s, "unexpected_language_captions") for s in MISHEARD]
    assert retry == []
    assert session.urls and all("youtube.com" not in u for u in session.urls)
    saved = yd.State(tmp_path / "state.json").data
    assert [p["slug"] for p in saved["audio_queue"]] == list(MISHEARD)


def test_lane_captions_sends_an_unexpected_language_to_audio(tmp_path, monkeypatch):
    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=True,
        lanes=("captions", "audio"),
        audio_per_day=3,
        spacing=100.0,
        model_size=None,
        cpu_threads=None,
    )
    page = _row("fridley-mn", "us:place:2722814")
    detail = (
        f"captions only in nl, {fetch.UNEXPECTED_LANGUAGE_DETAIL} "
        "(gov_id=us:place:2722814); left for the audio lane"
    )

    async def wanted(session):
        return [page]

    async def process_one(session, p, *, dry_run):
        return {"slug": p["slug"], "status": "skipped", "detail": detail}

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    monkeypatch.setattr(fetch, "process_one", process_one)
    asyncio.run(drip.lane_captions(None))
    data = drip.state.data
    assert [p["slug"] for p in data["audio_queue"]] == ["fridley-mn"]
    assert data["captions_done"]["fridley-mn"] == "skipped"

"""WO-2037: "dropped-covered" is a recognised audio_done value, and the YouTube
audio lane applies Ryan's coverage rule in code, as WO-2035 does for Vimeo:
"we only need one meeting per gov and only govs that aren't already in the
archive with at least one meeting".

The reporting bug: on 2026-12-17 WO-2036 dropped 22 YouTube audio pages by
hand (audio_done = "dropped-covered"). The dashboard's "YouTube pages stuck"
row then counted them as stuck and as "already tried by Whisper"; it went
from 14 to 40 between the 2026-12-17 and 2026-12-18 08:07 snapshots.

Real data: the 22 slugs and their captions results are the ones in
~/.rtr/youtube_drip/state.json on 2026-12-18 (21 "skipped", new-prague-mn
"failed"). The gov_ids are real: Springtown city TX (us:place:4869800) and
its covering page come from WO-2036's table (BACKLOG_DONE.md); Clinton NC
(us:place:3713240), St. Mary's County MD (us:county:24037) and the
rtr:unknown:www.youtube.com placeholders are real audio_queue entries of the
same day. Synthetic: the second Clinton NC page (no second real page of one
government was found in the queue), the Clinton covering page, and the
process_one() results (process_one()'s own result shape). The lane tests run
through tick(), as WO-2026 asks."""

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import drip_dashboard_snapshot as snap  # noqa: E402
from scripts import drip_diagnose as dx  # noqa: E402
from scripts import youtube_drip as yd  # noqa: E402

DROPPED_22 = [
    "2026-08-25-pittsfield-board-of-selectmen-meeting-august-25-2026",
    "clinton-township-2021-01-15-clinton-township-planning-commission-meeting-january",
    "middletown-oh-2024-01-23-citizen-advisory-board-01-17-2024",
    "rolling-meadows-il-2019-03-25-welcome-to-rolling-meadows-2019",
    "smyrna-de-2026-04-14-election-board-meeting",
    "oak-brook-il-2026-08-12-2026-08-11-village-board-of-trustees-meeting",
    "cottonwood-heights-ut-2026-04-23-2026-03-24-2nd-mayor-council-retreat",
    "richmond-village-oh-2026-02-10-city-of-richmond-heights-ohio-council-meeting-feb",
    "dacono-co-2026-04-27-dacono-city-council-mtg-april-27-2026",
    "stevens-county-mn-2026-08-18-stevens-county-board-of-commissioners-regular-meeti",
    "somerset-ma-2026-05-06-somerset-planning-board-may-6-2026",
    "monte-vista-co-2026-08-20-city-of-monte-vista-city-council-meeting-8-20-2026",
    "hollywood-park-tx-2026-01-28-01-28-2026-city-council-meeting",
    "roseville-mi-2026-08-11-roseville-city-council-meeting-august-11-2026",
    "dumont-nj-2012-01-02-2012-01-02-inauguration-of-newly-elected-mayor-and-council",
    "high-prairie-ab-2026-08-11-august-11-2026-regular-meeting-of-council-part-4-no-s",
    "new-prague-mn",
    "spring-town-2026-09-08-special-city-council-sep-08-2026",
    "salem-city-oh-2026-07-07-city-council-july-7-2026",
    "capitol-planning-region-ct-2026-06-24-policy-board-meeting-2026-06-24",
    "hanahan-sc-2025-08-18-hanahan-special-city-council-meeting-2025-08-18",
    "clemmons-nc-2022-10-24-village-of-clemmons-council-meeting-10-24-2022",
]
# The real detail text of the one dropped page that has one recorded.
DISABLED = (
    "recorded permanent failure via yt-dlp metadata (YouTube: captions are"
    " disabled by the channel) -- will never be retried"
)

SPRINGTOWN = "us:place:4869800"
SPRINGTOWN_PAGE = "spring-town-2026-09-08-special-city-council-sep-08-2026"
SPRINGTOWN_COVER = (
    "spring-town-2026-08-18-comprehensive-plan-advisory-committee-aug-18-2026"
)
CLINTON = "us:place:3713240"
CLINTON_PAGE = "clinton-nc-2026-08-04-clinton-city-council-meeting-august-4-2026"
CLINTON_TWO = "clinton-nc-2026-09-01-clinton-city-council-meeting"  # synthetic
CLINTON_COVER = "clinton-nc-2026-10-06-clinton-city-council-meeting"  # synthetic
ST_MARYS = "us:county:24037"
ST_MARYS_PAGE = "st-mary-s-county-md-2026-09-14-9-14-26-planning-commission"
UNKNOWN_PAGE = "meeting-969ed9"


def _item(slug, gov=None):
    item = {
        "slug": slug,
        "platform": "youtube",
        "external_id": "youtube:x",
        "source_url_normalized": "https://example.gov/meetings",
        "video_url": "https://www.youtube.com/watch?v=x",
        "video_format": "youtube",
    }
    if gov:
        item["gov_id"] = gov
    return item


def test_constant_is_shared_with_the_dashboard():
    assert yd.AUDIO_DROPPED_COVERED == "dropped-covered"
    assert snap.AUDIO_DROPPED_COVERED == yd.AUDIO_DROPPED_COVERED


# ---- the requeue functions still skip a dropped page ----------------------


def _real_state():
    """The 22 dropped pages as the state file holds them on 2026-12-18."""
    captions = {s: "skipped" for s in DROPPED_22}
    captions["new-prague-mn"] = "failed"
    return {
        "captions_done": captions,
        "captions_detail": {DROPPED_22[-1]: DISABLED},
        "audio_queue": [],
        "audio_done": {s: yd.AUDIO_DROPPED_COVERED for s in DROPPED_22},
    }


def test_requeues_never_add_a_dropped_page_back():
    data = _real_state()
    pages = [_item(s) for s in DROPPED_22]
    details = {s: DISABLED for s in DROPPED_22}
    assert yd.requeue_stuck_for_audio(data, pages, details) == []
    ingested = {
        "captions_done": {s: "ingested" for s in DROPPED_22},
        "audio_queue": [],
        "audio_done": dict(data["audio_done"]),
    }
    nl = {s: "218 segments (language=nl) -> ingested" for s in DROPPED_22}
    rows = [{**_item(s), "gov_id": SPRINGTOWN} for s in DROPPED_22]
    assert yd.requeue_misheard_for_audio(ingested, rows, nl) == []
    assert yd.reset_for_audio_retry(data, pages, details) == []
    assert data["audio_queue"] == []
    assert set(data["audio_done"].values()) == {yd.AUDIO_DROPPED_COVERED}


def test_a_held_page_is_not_queued_a_second_time():
    data = {
        "captions_done": {CLINTON_TWO: "skipped"},
        "audio_queue": [_item(CLINTON_PAGE)],
        "audio_held": [_item(CLINTON_TWO)],
        "audio_done": {},
    }
    added = yd.requeue_stuck_for_audio(
        data, [_item(CLINTON_TWO)], {CLINTON_TWO: DISABLED}
    )
    assert added == []
    assert [p["slug"] for p in data["audio_queue"]] == [CLINTON_PAGE]


# ---- the lane, through tick() ---------------------------------------------


class _Archive:
    """Stands in for fetch_covered_gov_pages(): `covered` and `gov_of` as
    the Archive would answer, or an outage. Counts its calls."""

    def __init__(self, covered, gov_of, down=False):
        self.covered, self.gov_of, self.down = covered, gov_of, down
        self.calls = 0

    async def __call__(self, session, *, gov_of=None, **kw):
        self.calls += 1
        if self.down:
            raise OSError("Archive down")
        assert gov_of is not None  # the YouTube lane asks for the gov_ids
        gov_of.update(self.gov_of)
        return {g: list(s) for g, s in self.covered.items()}


def _drip(tmp_path, monkeypatch, archive, results, lanes=("audio",)):
    from scripts import transcribe_backlog_locally as tbl

    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=False,
        lanes=lanes,
        audio_per_day=6,
        spacing=0.0,
        model_size=None,
        cpu_threads=None,
    )
    drip.jitter = 0.0
    drip.audio_request_slots = 0
    drip._get_engine = lambda: None
    drip.audio_coverage_path = tmp_path / "audio_coverage.json"
    calls = []

    async def process_one(session, engine, page, *, on_youtube_downloaded, **kw):
        calls.append(page["slug"])
        on_youtube_downloaded()
        await asyncio.sleep(0.01)
        return results.pop(0)

    monkeypatch.setattr(yd, "fetch_covered_gov_pages", archive)
    monkeypatch.setattr(tbl, "process_one", process_one)
    return drip, calls


def _ticks(drip, tmp_path, n=3):
    async def go():
        for _ in range(n):
            await drip.tick(None, tmp_path / "daily.csv")
            await asyncio.sleep(0.03)
        if drip._audio_task is not None:
            await asyncio.wait({drip._audio_task})
            drip._reap_audio()

    asyncio.run(go())


def _ok(slug):
    return {"slug": slug, "status": "ingested", "detail": "812 segments"}


def _skip(slug):
    return {"slug": slug, "status": "skipped", "detail": "no speech found"}


def test_covered_page_is_dropped_and_one_page_per_government_is_queued(
    tmp_path, monkeypatch
):
    # Only the Archive knows Springtown's and the second Clinton page's
    # government: their queue entries carry no gov_id, as 83 of 102 did.
    archive = _Archive(
        covered={SPRINGTOWN: [SPRINGTOWN_COVER]},
        gov_of={
            SPRINGTOWN_PAGE: SPRINGTOWN,
            CLINTON_TWO: CLINTON,
            UNKNOWN_PAGE: "rtr:unknown:www.youtube.com",
        },
    )
    drip, calls = _drip(
        tmp_path, monkeypatch, archive, [_ok(CLINTON_PAGE), _ok(UNKNOWN_PAGE)]
    )
    d = drip.state.data
    d["audio_queue"] = [
        _item(SPRINGTOWN_PAGE),
        _item(CLINTON_PAGE, CLINTON),
        _item(CLINTON_TWO),
        _item(UNKNOWN_PAGE, "rtr:unknown:www.youtube.com"),
        _item("no-gov-anywhere"),
    ]
    drip.audio_per_day = 1
    _ticks(drip, tmp_path)
    assert calls == [CLINTON_PAGE]
    assert d["audio_done"][SPRINGTOWN_PAGE] == yd.AUDIO_DROPPED_COVERED
    assert d["audio_done"][CLINTON_PAGE] == "ingested"
    # A page with no real gov_id is never dropped or held.
    assert [p["slug"] for p in d["audio_queue"]] == [UNKNOWN_PAGE, "no-gov-anywhere"]
    assert [p["slug"] for p in d["audio_held"]] == [CLINTON_TWO]
    assert d["today"]["audio_dropped_covered"] == 1
    # The read was saved for the next start.
    assert (tmp_path / "audio_coverage.json").exists()

    # Next pick: Clinton is now covered by the page just ingested, so its
    # held page leaves the lane without a download.
    drip.audio_per_day = 6
    _ticks(drip, tmp_path, n=1)
    assert d["audio_done"][CLINTON_TWO] == yd.AUDIO_DROPPED_COVERED
    assert d["audio_held"] == []
    assert calls == [CLINTON_PAGE, UNKNOWN_PAGE]
    assert archive.calls == 1  # cached; one Archive read in all


def test_held_page_is_released_when_its_government_s_page_fails(tmp_path, monkeypatch):
    archive = _Archive(covered={}, gov_of={CLINTON_TWO: CLINTON})
    drip, calls = _drip(
        tmp_path, monkeypatch, archive, [_skip(CLINTON_PAGE), _ok(CLINTON_TWO)]
    )
    d = drip.state.data
    d["audio_queue"] = [_item(CLINTON_PAGE, CLINTON), _item(CLINTON_TWO)]
    _ticks(drip, tmp_path, n=4)
    assert calls == [CLINTON_PAGE, CLINTON_TWO]
    assert d["audio_done"] == {CLINTON_PAGE: "skipped", CLINTON_TWO: "ingested"}
    assert d["audio_queue"] == [] and d["audio_held"] == []


def test_no_backlog_download_while_the_coverage_list_cannot_be_read(
    tmp_path, monkeypatch
):
    archive = _Archive({}, {}, down=True)
    drip, calls = _drip(tmp_path, monkeypatch, archive, [])
    drip.state.data["audio_queue"] = [_item(ST_MARYS_PAGE, ST_MARYS)]
    _ticks(drip, tmp_path, n=2)
    assert calls == []
    assert [p["slug"] for p in drip.state.data["audio_queue"]] == [ST_MARYS_PAGE]
    assert archive.calls == 1  # retried after 15 minutes, not every tick


def test_a_reader_request_for_a_dropped_page_is_still_downloaded(tmp_path, monkeypatch):
    archive = _Archive({SPRINGTOWN: [SPRINGTOWN_COVER]}, {})
    drip, calls = _drip(tmp_path, monkeypatch, archive, [_ok(SPRINGTOWN_PAGE)])
    drip.audio_request_slots = 1
    drip._audio_requests_cache = (time.time(), [_item(SPRINGTOWN_PAGE, SPRINGTOWN)])
    drip.state.data["audio_done"] = {SPRINGTOWN_PAGE: yd.AUDIO_DROPPED_COVERED}
    _ticks(drip, tmp_path)
    assert calls == [SPRINGTOWN_PAGE]
    assert drip.state.data["audio_done"][SPRINGTOWN_PAGE] == "ingested"


def test_captions_hand_off_drops_a_covered_government_at_once(tmp_path, monkeypatch):
    from scripts import fetch_youtube_transcripts as fetch

    archive = _Archive({SPRINGTOWN: [SPRINGTOWN_COVER]}, {SPRINGTOWN_PAGE: SPRINGTOWN})
    drip, calls = _drip(tmp_path, monkeypatch, archive, [], lanes=("captions", "audio"))
    drip.audio_per_day = 0  # this test watches only the hand-off

    async def wanted(session):
        return [_item(SPRINGTOWN_PAGE)]

    async def captions(session, page, *, dry_run):
        return {"slug": page["slug"], "status": "skipped", "detail": DISABLED}

    monkeypatch.setattr(fetch, "_get_wanted", wanted)
    monkeypatch.setattr(fetch, "process_one", captions)
    _ticks(drip, tmp_path, n=1)
    d = drip.state.data
    assert d["captions_done"][SPRINGTOWN_PAGE] == "skipped"
    assert d["audio_done"][SPRINGTOWN_PAGE] == yd.AUDIO_DROPPED_COVERED
    assert d["audio_queue"] == []
    assert calls == []


# ---- the dashboard and the diagnosis: the 14 -> 40 case --------------------

# 14 pages that are really stuck, with the reasons the 2026-12-17 snapshot
# gave them (synthetic slugs; the details are the drip's own rule texts).
STUCK_14 = (
    [(f"tried-{i}", "skipped", True) for i in range(9)]
    + [(f"gone-{i}", "VideoUnavailable: gone", False) for i in range(2)]
    + [(f"live-{i}", "VideoUnplayable: will begin", False) for i in range(2)]
    + [("timeout-0", "TimeoutError: read", False)]
)


def _snapshot_inputs():
    yt_state = _real_state()
    for slug, detail_or_status, tried in STUCK_14:
        yt_state["captions_done"][slug] = "skipped"
        if tried:
            yt_state["audio_done"][slug] = "skipped"
        else:
            yt_state["captions_detail"][slug] = detail_or_status
    backlog = [
        {"slug": s, "video_format": "youtube"}
        for s in DROPPED_22 + [s for s, _, _ in STUCK_14]
    ]
    return yt_state, backlog


def test_dropped_pages_are_neither_stuck_nor_tried_by_whisper():
    yt_state, backlog = _snapshot_inputs()
    dropped = {
        s for s, v in yt_state["audio_done"].items() if v == snap.AUDIO_DROPPED_COVERED
    }
    members, left_out = [], []
    for p in backlog[:11]:
        q = snap.classify_backlog_page(
            p,
            in_audio=set(),
            captions_tried=yt_state["captions_done"],
            vimeo_tried={},
            dropped=dropped,
        )
        if q is None:
            left_out.append(p["slug"])
        else:
            members.append((q, snap.page_identity(p["slug"]), p["slug"]))
    # The rest arrive through the transcript-wanted list instead.
    for q, ident, slug in snap.attribute_wanted(
        backlog[11:],
        "youtube",
        named=set(),
        in_audio=set(),
        captions_tried=yt_state["captions_done"],
        vimeo_tried={},
        dropped=dropped,
    ):
        if q is None:
            left_out.append(slug)
        else:
            members.append((q, ident, slug))
    assigned = snap.assign_once(members)
    assert assigned["queues"][snap.Q_YT_STUCK] == 14  # was 36 with them in
    assert sorted(left_out) == sorted(DROPPED_22)
    reasons = snap.stuck_reasons(
        assigned["kept"][snap.Q_YT_STUCK],
        yt_state,
        {},
        yd.classify_caption_detail,
    )
    assert reasons == {
        "whisper_already_tried": 9,
        "video_gone": 2,
        "video_unplayable": 2,
        "other": 1,
    }
    # Passed in anyway, a dropped page is not counted as tried by Whisper.
    assert snap.stuck_reasons(DROPPED_22[:3], yt_state, {}, None) == {
        "dropped_covered": 3
    }


def test_a_dropped_page_not_yet_tried_for_captions_is_still_captions_work():
    q = snap.classify_backlog_page(
        {"slug": "x", "video_format": "youtube"},
        in_audio=set(),
        captions_tried={},
        vimeo_tried={},
        dropped={"x"},
    )
    assert q == snap.Q_YT_NEW


def _stuck_row(n, reasons, dropped):
    return {
        "queue": snap.Q_YT_STUCK,
        "lane": snap.LANE_NONE,
        "unit": "meetings",
        "waiting_now": n,
        "waiting_24h_ago": n,
        "change": 0,
        "reasons": reasons,
        "dropped_covered": dropped,
    }


def test_diagnosis_reports_dropped_pages_apart():
    findings = []
    dx.check_youtube_stuck(
        [
            _stuck_row(
                14,
                {
                    "whisper_already_tried": 9,
                    "video_gone": 2,
                    "video_unplayable": 2,
                    "other": 1,
                },
                22,
            )
        ],
        findings,
    )
    by_check = {f["check"]: f for f in findings}
    dropped = by_check["YouTube pages dropped as covered"]
    assert dropped["suggested_action"].startswith(
        "22 dropped because the government is already covered."
    )
    assert dropped["kind"] == "reporting"
    stuck = by_check["YouTube pages no lane takes"]
    assert stuck["evidence"]["numbers"]["waiting_now"] == 14
    assert "9 were already tried by Whisper" in stuck["suggested_action"]
    assert "22" not in stuck["suggested_action"]


def test_diagnosis_reports_dropped_pages_when_nothing_is_stuck():
    findings = []
    dx.check_youtube_stuck([_stuck_row(0, {}, 22)], findings)
    assert [f["check"] for f in findings] == ["YouTube pages dropped as covered"]


def test_fetch_covered_gov_pages_also_reads_gov_ids_of_pages_with_no_transcript():
    # Synthetic rows in /internal/export/pages' shape (the WO-2035 test's).
    def page(slug, gov, segments=10):
        return {
            "slug": slug,
            "gov_id": gov,
            "versions": [
                {
                    "is_default": True,
                    "segment_count": segments,
                    "transcript_warnings": [],
                }
            ]
            if segments
            else [],
        }

    walks = {
        "true": [[page(SPRINGTOWN_COVER, SPRINGTOWN)]],
        "false": [[page(SPRINGTOWN_PAGE, SPRINGTOWN, 0)], [page("no-gov", None, 0)]],
    }

    class Resp:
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

    class Session:
        def __init__(self):
            self.params = []

        def get(self, url, params, headers, timeout):
            self.params.append(dict(params))
            rows = walks[params["has_transcript"]]
            i = 0 if params["after_id"] == 0 else 1
            more = i + 1 < len(rows)
            return Resp({"pages": rows[i], "next_after_id": 9 if more else None})

    s = Session()
    gov_of = {}
    govs = asyncio.run(yd.fetch_covered_gov_pages(s, gov_of=gov_of))
    assert govs == {SPRINGTOWN: [SPRINGTOWN_COVER]}
    assert gov_of == {SPRINGTOWN_COVER: SPRINGTOWN, SPRINGTOWN_PAGE: SPRINGTOWN}
    assert [p["has_transcript"] for p in s.params] == ["true", "false", "false"]
    # Without gov_of it is the WO-2035 read, unchanged: one walk.
    s = Session()
    asyncio.run(yd.fetch_covered_gov_pages(s))
    assert [p["has_transcript"] for p in s.params] == ["true"]

"""WO-2023: the Direct files lane reports what is really waiting for it.

Real data throughout. The queue lines are copied verbatim from
scripts/tier3_auto_transcription_queue.txt on origin/main (2026-12-15), the
deferral times from ~/.rtr/direct_drip/state.json at 10:06 that day, and the
"waiting" log line from ~/.rtr/direct_drip/drip.log (08:49:57). On that
morning the queue file held 312 lines: 209 already fed or parked, 36 Vimeo
lines (the Vimeo drip's feed lane had fed all of them), and 67 Google Drive
lines, all on a host the direct drip had set aside until 10:45. The
dashboard showed "Google Drive 58" and a gray light; the drip logged "no
lane said why".

Times are compared through the scripts' own clock helpers, so the tests
pass in any time zone.
"""

import asyncio
import time
from datetime import datetime, timedelta

from scripts import drip_dashboard_snapshot as snap
from scripts import drip_diagnose as dx
from scripts import youtube_drip as yd

# verbatim queue lines (tabs as in the file)
DRIVE_HOST_HELD = (
    "https://drive.google.com/file/d/1hkQKCDZnjE3yFRCyKKvZQjz42oJNtynv/view?usp=drive_link"
    "\thttps://www.mcisd.net/apps/pages/index.jsp?uREC_ID=217519&type=d&pREC_ID=526112"
    "\tus:sd:4831040"
)
DRIVE_LINE_HELD = (
    "https://drive.google.com/file/d/1gRPMRPTtWYtwI--i6AEjqtIqWiLsv1JH/view?usp=sharing"
    "\thttps://www.smasd.org/apps/pages/index.jsp?uREC_ID=450807&type=d&pREC_ID=972159"
    "\tus:sd:4220640"
)
DRIVE_USERCONTENT = (
    "https://drive.usercontent.google.com/download?id=116ru3koIoZQylHqODVdVoQmBj16tj1vi"
    "&export=download&confirm=t"
    "\thttps://drive.google.com/file/d/116ru3koIoZQylHqODVdVoQmBj16tj1vi/view?usp=sharing"
    "\tus:cousub:0911006260"
)
DRIVE_PARKED_BY_OLD_LANE = (
    "https://drive.google.com/file/d/1k6AmO8awLkiLtoYjbo3dfcOJYS6hII_8/preview"
    "\t\tus:sd:5004590"
)
FED = (
    "https://videoplayer.telvue.com/player/4y0ZeULE62_pQWmSNIW7pHr0dygnDXt1/media/1015680"
    "\t\tus:sd:2629940"
)
PARKED = (
    "https://www.townofcarberry.ca/media/oembed?url=https%3A//youtu.be/fU0Ig60bTM0"
    "&max_width=0&max_height=0&hash=xrj9a-fulnsQc7odoVg_rvR1SPFw5bWrSLkdXz178uU"
    "\t\tca:csd:4607068"
)
VIMEO = "https://vimeo.com/1223529996\t\tus:place:3644787"
QUEUE = [
    DRIVE_HOST_HELD,
    DRIVE_LINE_HELD,
    DRIVE_USERCONTENT,
    DRIVE_PARKED_BY_OLD_LANE,
    FED,
    PARKED,
    VIMEO,
]


def _url(line):
    return line.split("\t", 1)[0]


# ~/.rtr/direct_drip/state.json, 2026-12-15 10:06 (deferred_until verbatim)
HOST_UNTIL = 1797360338.692277  # 2026-12-15 10:45 PST
LINE_UNTIL = 1797371823.241338  # 2026-12-15 13:57 PST
NINE_AM = 1797354000.0  # 2026-12-15 09:00 PST
DIRECT_STATE = {
    "fed": {
        _url(FED): "[OK] "
        + _url(FED)
        + " -> /m/rochester-community-school-district-mi-2026-04-13-board-of-education-regular-mee"
    },
    "direct_parked": [_url(PARKED)],
    "deferred_until": {
        "direct|" + _url(DRIVE_LINE_HELD): LINE_UNTIL,
        "direct-host|google-drive": HOST_UNTIL,
        "direct|" + _url(DRIVE_HOST_HELD): 1797360338.692214,
    },
}
# the YouTube drip's own state: its old direct lane parked this line on
# 2026-10-01 ("[NO-OWNER] drive.google.com is a shared, multi-government
# host"); the direct drip's own state does not list it
YT_STATE = {"fed": {}, "direct_parked": [_url(DRIVE_PARKED_BY_OLD_LANE)]}
VIMEO_STATE = {
    "fed": {
        _url(VIMEO): "[OK] https://vimeo.com/1223529996 -> /m/malverne-ny-2026-09-02"
        "-village-of-malverne-meeting-of-the-board-of-trustees-sept"
    }
}
REAL_OLD_WAIT_LINE = (
    "[2026-12-15 08:49:57] waiting  no lane has work -- no lane said why;"
    " checking again every 15 min (next 2026-12-15 09:04)"
)


# ---- the drip's own "waiting" line -------------------------------------------


def test_direct_queue_summary_sorts_real_lines_like_lane_direct():
    s = yd.direct_queue_summary(
        QUEUE,
        fed=DIRECT_STATE["fed"],
        parked=set(DIRECT_STATE["direct_parked"]),
        deferred_until=DIRECT_STATE["deferred_until"],
        now=NINE_AM,
    )
    assert s["lines"] == 7
    assert s["done"] == 2  # the fed telvue line and the parked Carberry line
    assert s["feed_lane"] == 1  # the Vimeo line is the feed lane's
    # all four Drive shapes are one host; the old lane's parked line counts
    assert s["host_held"] == {"google-drive": 4}
    assert s["line_held"] == 0 and s["workable"] == 0
    note = yd.direct_wait_note(s, yd.DIRECT_HOST_BACKOFF_SECONDS)
    assert note == (
        f"4 waiting, all set aside: 4 on google-drive until {yd._clock(HOST_UNTIL)}"
        " (a host waits 4 h after it refuses a file)"
    )


def test_direct_wait_note_after_the_host_comes_back():
    # 11:00: the host is free again; one Drive line is still set aside alone
    s = yd.direct_queue_summary(
        QUEUE,
        fed=DIRECT_STATE["fed"],
        parked=set(DIRECT_STATE["direct_parked"]),
        deferred_until=DIRECT_STATE["deferred_until"],
        now=HOST_UNTIL + 900,
    )
    assert s["host_held"] == {} and s["line_held"] == 1 and s["workable"] == 3
    assert yd.direct_wait_note(s, yd.DIRECT_HOST_BACKOFF_SECONDS).startswith(
        f"1 waiting, all set aside: 1 set aside one by one (first back at"
        f" {yd._clock(LINE_UNTIL)}); 3 it could try now"
    )


def test_direct_wait_note_when_nothing_waits():
    s = yd.direct_queue_summary(
        [FED, PARKED, VIMEO],
        fed=DIRECT_STATE["fed"],
        parked=set(DIRECT_STATE["direct_parked"]),
        deferred_until={},
        now=NINE_AM,
    )
    assert yd.direct_wait_note(s, yd.DIRECT_HOST_BACKOFF_SECONDS) == (
        "nothing waiting: 3 queue lines, 2 already fed or parked,"
        " 1 for the feed lane (YouTube or Vimeo)"
    )


def _direct_drip(tmp_path, monkeypatch, render_count=0):
    queue = tmp_path / "queue.txt"
    queue.write_text("\n".join(QUEUE) + "\n")
    monkeypatch.setattr(yd, "QUEUE_FILE", queue)
    drip = yd.Drip(
        yd.State(tmp_path / "state.json"),
        dry_run=True,
        lanes=("direct",),
        audio_per_day=3,
        spacing=100.0,
        model_size=None,
        cpu_threads=None,
    )
    d = drip.state.data
    d["fed"].update(DIRECT_STATE["fed"])
    d["direct_parked"].extend(DIRECT_STATE["direct_parked"])
    # the real deferrals, moved to now so the test runs on any day
    d["deferred_until"]["direct-host|google-drive"] = time.time() + 6000

    async def count(session):
        return render_count

    monkeypatch.setattr(drip, "_direct_backlog_count", count)
    return drip


def test_waiting_line_names_the_host_the_direct_lane_waits_on(
    tmp_path, monkeypatch, caplog
):
    drip = _direct_drip(tmp_path, monkeypatch)
    assert asyncio.run(drip.lane_direct(None)) == (False, None)
    note = drip._wait_notes["direct"]
    assert note.startswith("4 waiting, all set aside: 4 on google-drive until ")
    with caplog.at_level("INFO"):
        drip._log_wait(yd.IDLE_SLEEP_SECONDS)
    line = [r.getMessage() for r in caplog.records if "waiting" in r.getMessage()]
    assert line and "no lane said why" not in line[0]
    assert "direct: 4 waiting, all set aside" in line[0]


def test_waiting_line_names_the_render_gate(tmp_path, monkeypatch):
    drip = _direct_drip(tmp_path, monkeypatch, render_count=12)
    assert asyncio.run(drip.lane_direct(None)) == (False, None)
    assert drip._wait_notes["direct"].startswith(
        "Render has 12 non-YouTube, non-Vimeo pages to do"
        " (this lane waits at 10 or more;"
    )


# ---- the dashboard snapshot ----------------------------------------------------


def test_drive_usercontent_links_are_google_drive_lines():
    assert (
        snap.classify_queue_line(
            _url(DRIVE_USERCONTENT), yd._classify_queue_url, handed=set(), parked=set()
        )
        == snap.Q_T3_DRIVE
    )


def test_only_the_direct_drip_s_own_parked_list_parks_a_line():
    fed, parked = snap.tier3_done_sets(YT_STATE, VIMEO_STATE, DIRECT_STATE)
    assert _url(VIMEO) in fed and _url(FED) in fed
    assert parked == {_url(PARKED)}
    rows = {}
    for line in QUEUE:
        url = _url(line)
        if url in fed:
            continue  # done; `advance` drops it
        q = snap.classify_queue_line(
            url, yd._classify_queue_url, handed=set(), parked=parked
        )
        rows[q] = rows.get(q, 0) + 1
    # the four Drive lines wait for the direct lane, the Vimeo line (fed) is
    # gone, and only the direct drip's own parked line is parked
    assert rows == {snap.Q_T3_DRIVE: 4, snap.Q_T3_PARKED: 1}


def _drive_urls():
    return [
        _url(x)
        for x in (
            DRIVE_HOST_HELD,
            DRIVE_LINE_HELD,
            DRIVE_USERCONTENT,
            DRIVE_PARKED_BY_OLD_LANE,
        )
    ]


def test_direct_waiting_counts_lines_by_host_and_until():
    w = snap.direct_waiting(_drive_urls(), DIRECT_STATE, yd.direct_host_key, NINE_AM)
    assert w["workable"] == 0 and w["lines_held"] == 0
    assert w["hosts"] == {"google-drive": {"lines": 4, "until": HOST_UNTIL}}
    sentence = snap.direct_wait_sentence(w, yd.DIRECT_HOST_BACKOFF_SECONDS)
    assert sentence == (
        "All 4 waiting lines are set aside now: 4 on Google Drive until"
        f" {datetime.fromtimestamp(HOST_UNTIL):%H:%M}. The drip waits 4 hours"
        " on a host after it refuses a file."
    )


def _used(eff, idle=7):
    return {"eff": eff, "idle": idle}


def test_light_keeps_the_grade_of_the_hours_it_worked():
    # 2026-12-15 10:08: 211 files in 17 hours it could work (72%), then
    # every line on Google Drive set aside. Before WO-2023: gray, "Every
    # waiting line, or its host, is deferred for now."
    w = snap.direct_waiting(_drive_urls(), DIRECT_STATE, yd.direct_host_key, NINE_AM)
    colour, reason = snap.direct_light(
        "yellow",
        "Graded on the last 24 hours. Working at 72% of its pace in the hours"
        " it could work.",
        used=_used(0.72),
        waiting=4,
        direct_now=w,
        backoff_seconds=yd.DIRECT_HOST_BACKOFF_SECONDS,
    )
    assert colour == "yellow"
    assert "72%" in reason
    assert "7 hour(s) with no turn are left out" in reason
    assert "Now: All 4 waiting lines are set aside now: 4 on Google Drive" in reason


def test_light_is_gray_only_with_no_hour_to_grade():
    w = snap.direct_waiting(_drive_urls(), DIRECT_STATE, yd.direct_host_key, NINE_AM)
    colour, reason = snap.direct_light(
        "red",
        "It had work but less than one free hour to do it in.",
        used=_used(None, idle=0),
        waiting=4,
        direct_now=w,
        backoff_seconds=yd.DIRECT_HOST_BACKOFF_SECONDS,
    )
    assert colour == "gray"
    assert reason.startswith("All 4 waiting lines are set aside now")


def test_light_untouched_when_a_line_is_workable():
    w = snap.direct_waiting(
        _drive_urls(), DIRECT_STATE, yd.direct_host_key, HOST_UNTIL + 900
    )
    assert w["workable"] == 3
    assert snap.direct_light(
        "green",
        "Working at 90%.",
        used=_used(0.9, idle=0),
        waiting=4,
        direct_now=w,
        backoff_seconds=yd.DIRECT_HOST_BACKOFF_SECONDS,
    ) == ("green", "Working at 90%.")


# ---- drip_diagnose -------------------------------------------------------------


def _direct_row():
    return {
        "lane": snap.LANE_DIRECT,
        "status": "running",
        "waiting": 67,
        "light": "yellow",
        "light_reason": "",
        "last_log_line": "2026-12-15 08:49:57",
        "workable_now": 0,
        "deferred_hosts_now": {
            "google-drive": {"lines": 67, "until": "2026-12-15 10:45"}
        },
        "lines_set_aside_now": 0,
        "parked_in_queue": 1,
    }


def test_stale_log_reads_the_deferral_and_the_real_waiting_line():
    findings = []
    drip = {
        "lines": [
            "[2026-12-15 08:49:57] drip start: lanes=direct spacing=180s"
            " audio/day=3 dry_run=False state=/Users/x/.rtr/direct_drip",
            REAL_OLD_WAIT_LINE,
        ],
        "state": {"direct_backlog_count": 1, "direct_backlog_checked_at": NINE_AM},
        "alerts": [],
    }
    dx.check_running(_direct_row(), drip, datetime(2026, 12, 15, 10, 8), findings)
    assert len(findings) == 1 and findings[0]["check"] == "stale log"
    action = findings[0]["suggested_action"]
    assert action.startswith(
        "The direct drip is waiting on purpose: all 67 waiting lines are set"
        " aside (67 on Google Drive until 10:45)."
    )
    assert REAL_OLD_WAIT_LINE in action
    assert "waits for Render" not in action
    assert findings[0]["evidence"]["numbers"]["waiting_now"] == 67


def test_host_deferral_finding_uses_the_dashboard_s_numbers():
    now = datetime(2026, 12, 15, 10, 8)
    state = {
        "deferred_until": {
            "direct-host|google-drive": (now + timedelta(minutes=37)).timestamp()
        },
        "strikes": {},
        # every URL it ever parked; most are long gone from the queue
        "direct_parked": [f"https://example.invalid/{i}" for i in range(118)],
        "direct_backlog_count": 1,
    }
    findings = []
    dx.check_idle(
        _direct_row(),
        [],
        [],
        {"lines": [], "state": state, "alerts": []},
        None,
        now - timedelta(hours=24),
        now,
        findings,
    )
    f = [x for x in findings if x["check"] == "idle with work: host deferral"]
    assert len(f) == 1
    n = f[0]["evidence"]["numbers"]
    assert n["waiting_now"] == 67
    assert n["lines_parked"] == 1
    assert n["queue_lines_on_deferred_hosts"] == {"google-drive": 67}
    assert "Now all 67 waiting lines are set aside" in f[0]["suggested_action"]

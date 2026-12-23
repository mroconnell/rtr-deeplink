"""WO-2047: the drips keep their worktree caught up to origin/main.

Every git test runs against a temporary origin (bare repo), a clone and a
worktree on a `drip-local` branch: the same shape as the drip Mac's
`~/rtr-deeplink-drip-worktree`. The file names are the real ones; their
contents are synthetic. The probe CSV rows reuse the real sidecar header
(app/platforms/queue_probe.py SIDECAR_CSV_HEADER's columns); the Yazoo City
line is the real queue line #2325 re-added (see BACKLOG_DONE.md's WO-2047
entry), the other URLs are placeholders. os.execv is always mocked."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import drip_dashboard_snapshot as snap  # noqa: E402
from scripts import drip_diagnose as dx  # noqa: E402
from scripts import drip_self_update as su  # noqa: E402
from scripts import youtube_drip as yd  # noqa: E402

PROBE = su.PROBE_REL
QUEUE = "scripts/tier3_auto_transcription_queue.txt"
HEADER = (
    b"url,platform,probe_method,duration_seconds,date,size_bytes,"
    b"over_nine_minutes,verdict,reason,probe_seconds,probed_at\n"
)
ROW_A = b"https://a.example/1,granicus,ffprobe,3600.00,,,1,accept,,1.00,2026-12-01\r\n"
ROW_B = b"https://b.example/2,swagit,ffprobe,1800.00,,,1,accept,,1.00,2026-12-02\n"
ROW_LOCAL = (
    b"https://c.example/3,cablecast,ffprobe,900.00,,,1,accept,,1.00,2026-12-20\n"
)
ROW_MAIN = b"https://d.example/4,granicus,ffprobe,700.00,,,1,accept,,1.00,2026-12-21\n"
YAZOO = "https://yazoo.granicus.com/MediaPlayer.php?view_id=1&clip_id=238\n"

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def run(cwd, *args):
    r = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, **ENV},
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def commit(repo: Path, files: dict, msg: str, push: bool = True) -> str:
    for rel, data in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if data is None:
            p.unlink()
        else:
            p.write_bytes(data if isinstance(data, bytes) else data.encode())
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", msg)
    if push:
        run(repo, "push", "-q", "origin", "HEAD:main")
    return run(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    origin = tmp_path / "origin.git"
    run(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    run(tmp_path, "clone", "-q", str(origin), str(seed))
    run(seed, "checkout", "-q", "-b", "main")
    commit(
        seed,
        {
            PROBE: HEADER + ROW_A + ROW_B,
            QUEUE: "https://q.example/1\n",
            "scripts/youtube_drip.py": "X = 1\n",
            "app/mod.py": "Y = 1\n",
            "README.md": "hi\n",
        },
        "start",
    )
    main_checkout = tmp_path / "main_checkout"
    run(tmp_path, "clone", "-q", str(origin), str(main_checkout))
    wt = tmp_path / "drip-worktree"
    run(
        main_checkout,
        "worktree",
        "add",
        "-q",
        "-b",
        "drip-local",
        str(wt),
        "origin/main",
    )
    return {"seed": seed, "wt": wt, "main": main_checkout, "tmp": tmp_path}


def fetch(wt):
    run(wt, "fetch", "-q", "origin", "main")


def test_fast_forward_brings_in_a_queue_line_main_re_added(repos):
    seed, wt = repos["seed"], repos["wt"]
    new = commit(seed, {QUEUE: "https://q.example/1\n" + YAZOO}, "re-add Yazoo")
    fetch(wt)
    res = su.update_worktree(wt)
    assert res.status == "updated"
    assert run(wt, "rev-parse", "HEAD") == new
    assert YAZOO.strip() in (wt / QUEUE).read_text()
    assert run(wt, "branch", "--show-current") == "drip-local"
    # the main checkout's working tree and branch are untouched
    assert run(repos["main"], "status", "--porcelain") == ""


def test_already_current_does_nothing(repos):
    fetch(repos["wt"])
    assert su.update_worktree(repos["wt"]).status == "current"


def test_probe_csv_keeps_mains_lines_first_then_local_only_lines(repos):
    seed, wt = repos["seed"], repos["wt"]
    # the drip Mac's copy: every line rewritten with LF endings, plus a row
    (wt / PROBE).write_bytes(HEADER + ROW_A.replace(b"\r\n", b"\n") + ROW_B + ROW_LOCAL)
    # main drops ROW_B on purpose and adds its own row
    commit(seed, {PROBE: HEADER + ROW_A + ROW_MAIN}, "main probe rows")
    fetch(wt)
    backups = repos["tmp"] / "backups"
    res = su.update_worktree(wt, backup_dir=backups)
    assert res.status == "updated"
    assert res.probe_lines_kept == 1
    got = (wt / PROBE).read_bytes()
    # main's bytes unchanged (its CRLF row too), then the local-only row
    assert got == HEADER + ROW_A + ROW_MAIN + ROW_LOCAL
    # main's removal of ROW_B stands
    assert ROW_B not in got
    # git sees only the added line
    diff = run(wt, "diff", "--numstat", "--", PROBE)
    assert diff.split()[:2] == ["1", "0"]
    # the local file was backed up first
    (backup,) = backups.iterdir()
    assert ROW_LOCAL in backup.read_bytes()


def test_merge_probe_lines_ignores_line_endings_and_repeats():
    main = HEADER + ROW_A
    local = HEADER + ROW_A.replace(b"\r\n", b"\n") + ROW_LOCAL + ROW_LOCAL
    assert su.merge_probe_lines(main, main, local) == main + ROW_LOCAL
    # main without a final newline
    assert su.merge_probe_lines(b"h", b"h", b"h\nx") == b"h\nx\n"


def test_refuses_another_local_edit_and_changes_nothing(repos):
    seed, wt = repos["seed"], repos["wt"]
    (wt / QUEUE).write_text("https://q.example/1\nhttps://local-only.example/\n")
    (wt / PROBE).write_bytes(HEADER + ROW_A + ROW_B + ROW_LOCAL)
    old = run(wt, "rev-parse", "HEAD")
    commit(seed, {QUEUE: "https://q.example/1\n" + YAZOO}, "main queue")
    fetch(wt)
    res = su.update_worktree(wt)
    assert res.refused
    assert QUEUE in res.reason
    assert run(wt, "rev-parse", "HEAD") == old
    assert "local-only.example" in (wt / QUEUE).read_text()
    assert (wt / PROBE).read_bytes() == HEADER + ROW_A + ROW_B + ROW_LOCAL


def test_a_local_edit_identical_to_main_is_fine(repos):
    seed, wt = repos["seed"], repos["wt"]
    body = "https://q.example/1\n" + YAZOO
    (wt / QUEUE).write_text(body)  # e.g. an `advance` whose PR merged
    commit(seed, {QUEUE: body}, "advance PR")
    fetch(wt)
    res = su.update_worktree(wt)
    assert res.status == "updated"
    assert res.discarded_same_as_main == [QUEUE]


def test_refuses_a_staged_change(repos):
    seed, wt = repos["seed"], repos["wt"]
    (wt / PROBE).write_bytes(HEADER + ROW_A + ROW_B + ROW_LOCAL)
    run(wt, "add", PROBE)
    commit(seed, {"README.md": "two\n"}, "docs")
    fetch(wt)
    assert su.update_worktree(wt).refused


def test_refuses_a_diverged_drip_local_branch(repos):
    seed, wt = repos["seed"], repos["wt"]
    commit(wt, {"README.md": "local commit\n"}, "local", push=False)
    commit(seed, {"app/mod.py": "Y = 2\n"}, "main")
    fetch(wt)
    old = run(wt, "rev-parse", "HEAD")
    res = su.update_worktree(wt)
    assert res.refused and "1 commit(s)" in res.reason
    assert run(wt, "rev-parse", "HEAD") == old


def test_refused_fast_forward_puts_the_probe_file_back(repos):
    seed, wt = repos["seed"], repos["wt"]
    local = HEADER + ROW_A + ROW_B + ROW_LOCAL
    (wt / PROBE).write_bytes(local)
    (wt / "scripts" / "new_file.py").write_text("untracked here\n")
    commit(seed, {"scripts/new_file.py": "tracked on main\n"}, "new file")
    fetch(wt)
    old = run(wt, "rev-parse", "HEAD")
    res = su.update_worktree(wt)
    assert res.refused and "fast-forward failed" in res.reason
    assert run(wt, "rev-parse", "HEAD") == old
    assert (wt / PROBE).read_bytes() == local


def _updater(repos, name="a", **kw):
    logs, alerts = [], []
    tmp = repos["tmp"]
    u = su.SelfUpdater(
        repos["wt"],
        log=logs.append,
        alert=alerts.append,
        lock_path=tmp / "rtr" / "drip_update.lock",
        status_path=tmp / "rtr" / "drip_update.json",
        backup_dir=tmp / "rtr" / "backups",
        stamp_path=tmp / "rtr" / name / "code.json",
        **kw,
    )
    return u, logs, alerts


def test_only_the_lock_holder_fetches_and_the_others_notice_head(repos, monkeypatch):
    seed = repos["seed"]
    u1, logs1, _ = _updater(repos, "youtube")
    u2, logs2, _ = _updater(repos, "direct")
    new = commit(seed, {"scripts/youtube_drip.py": "X = 2\n"}, "code")
    loaded = {"scripts/youtube_drip.py"}
    monkeypatch.setattr(su, "loaded_repo_files", lambda repo, modules=None: loaded)

    # another drip holds the lock: no fetch, no update
    with su.UpdateLock(repos["tmp"] / "rtr" / "drip_update.lock") as got:
        assert got
        r = u1.check()
    assert r.update is None and r.restart == []
    assert run(repos["wt"], "rev-parse", "HEAD") != new

    r1 = u1.check()
    assert r1.update is not None and r1.update.status == "updated"
    assert r1.restart == ["scripts/youtube_drip.py"]
    assert any("updating the worktree" in line for line in logs1)

    # the second drip does not fetch (within the hour), but sees HEAD moved
    monkeypatch.setattr(
        su, "git", _no_fetch(su.git)
    )  # a fetch here would fail the test
    r2 = u2.check()
    assert r2.update is None
    assert r2.restart == ["scripts/youtube_drip.py"]
    stamp = su.read_status(repos["tmp"] / "rtr" / "direct" / "code.json")
    assert stamp["restart_pending"] is True
    assert stamp["worktree_head"] == new


def _no_fetch(real):
    def wrapped(repo, *args, **kw):
        assert args[0] != "fetch", "only one drip fetches per hour"
        return real(repo, *args, **kw)

    return wrapped


def test_a_queue_only_change_needs_no_restart(repos, monkeypatch):
    u, _logs, _ = _updater(repos)
    commit(repos["seed"], {QUEUE: "https://q.example/1\n" + YAZOO}, "queue")
    monkeypatch.setattr(
        su, "loaded_repo_files", lambda repo, modules=None: {"scripts/youtube_drip.py"}
    )
    r = u.check()
    assert r.update.status == "updated"
    assert r.restart == []


def test_restart_reasons():
    loaded = {"scripts/youtube_drip.py", "app/platforms/vimeo.py"}
    changed = [
        "scripts/youtube_drip.py",
        "scripts/other_tool.py",
        "scripts/tier3_auto_transcription_queue.txt",
        "app/utils/jurisdiction_data/governments.csv",
        "docs/YOUTUBE_DRIP_RUNBOOK.md",
    ]
    assert su.restart_reasons(changed, loaded) == [
        "scripts/youtube_drip.py",
        "app/utils/jurisdiction_data/governments.csv",
    ]
    # the dashboard has no sys.modules: any code file counts
    assert "scripts/other_tool.py" in su.restart_reasons(changed, None)


def test_refusal_raises_one_alert_a_day(repos):
    seed, wt = repos["seed"], repos["wt"]
    (wt / QUEUE).write_text("edited by hand\n")
    commit(seed, {"README.md": "x\n"}, "docs")
    u, logs, alerts = _updater(repos, interval=0)
    u.check(now=1000.0)
    u.check(now=2000.0)
    assert len(alerts) == 1 and "self-update refused" in alerts[0]
    assert QUEUE in alerts[0]
    assert any("ALERT (repeat" in line for line in logs)
    u.check(now=1000.0 + su.ALERT_REPEAT_SECONDS + 1)
    assert len(alerts) == 2


def test_restart_uses_execv_with_the_original_flags(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "execv", lambda exe, argv: calls.append((exe, argv)))
    monkeypatch.setattr(
        sys,
        "orig_argv",
        ["/x/Python", "-u", "scripts/youtube_drip.py", "--lanes", "direct"],
        raising=False,
    )
    su.restart_process()
    assert calls == [
        (
            sys.executable,
            [sys.executable, "-u", "scripts/youtube_drip.py", "--lanes", "direct"],
        )
    ]


class _FakeUpdater:
    def __init__(self, restart):
        self._restart = restart
        self.restarted = 0

    def check(self):
        return su.CheckResult(restart=self._restart, head="abcdef123456")

    def restart(self, reason=""):
        self.restarted += 1


def _drip(tmp_path):
    state = yd.State(tmp_path / "state.json")
    return yd.Drip(
        state,
        dry_run=True,
        lanes=("direct",),
        audio_per_day=3,
        spacing=1.0,
        model_size=None,
        cpu_threads=None,
    )


def test_no_restart_while_a_whisper_job_runs(tmp_path):
    drip = _drip(tmp_path)

    async def go():
        drip._audio_task = asyncio.get_running_loop().create_future()
        up = _FakeUpdater(["scripts/youtube_drip.py"])
        await yd.between_turns(up, drip)
        assert up.restarted == 0 and drip.hold_new_jobs
        # the job ends; no new Whisper job may start (lane_audio and
        # lane_vimeo_audio both ask this first)
        drip._audio_task = None
        assert drip._holding_for_restart("audio")
        assert "restarts on new code" in drip._wait_notes["audio"]
        await yd.between_turns(up, drip)
        assert up.restarted == 1

    asyncio.run(go())
    assert (tmp_path / "state.json").exists()  # saved before the restart


def test_no_restart_needed_clears_the_hold(tmp_path):
    drip = _drip(tmp_path)
    drip.hold_new_jobs = True
    up = _FakeUpdater([])
    asyncio.run(yd.between_turns(up, drip))
    assert not drip.hold_new_jobs and up.restarted == 0


def test_flag_turns_it_off():
    args = yd.build_parser().parse_args(["--lanes", "direct", "--no-self-update"])
    assert args.no_self_update
    assert yd.make_self_updater(args, None, Path("/nonexistent")) is None
    assert not yd.build_parser().parse_args([]).no_self_update


# ---- dashboard and diagnose -------------------------------------------------


NOW = time.mktime((2026, 12, 23, 12, 0, 0, 0, 0, -1))


def test_dashboard_flags_a_worktree_four_days_behind():
    lag = {"head": "a" * 40, "behind": 37, "behind_hours": 96.0}
    found = snap.code_findings(lag, {}, None, NOW)
    assert [f["check"] for f in found] == ["worktree behind main"]
    assert snap.code_light("green", "Working.", found)[0] == "yellow"
    red = snap.code_light("red", "Blocked.", found)
    assert red[0] == "red" and red[1].startswith("Blocked. The drip worktree")
    # under a day behind is normal between hourly updates
    assert snap.code_findings({"behind": 2, "behind_hours": 3.0}, {}, None, NOW) == []


def test_dashboard_flags_a_process_older_than_the_last_code_change():
    changed = NOW - 3600
    lag = {"behind": 0, "behind_hours": None, "last_code_change_at": changed}
    found = snap.code_findings(lag, {}, "2026-12-19 13:15", NOW)
    assert [f["check"] for f in found] == ["old code running"]
    # a self-updating drip's own stamp is trusted over `ps` (execv keeps
    # the start time): loaded after the process start, no pending restart
    stamp = {"loaded_at": changed + 60, "code_commit": "b" * 40}
    assert snap.code_findings(lag, stamp, "2026-12-19 13:15", NOW) == []
    stamp.update(restart_pending=True, pending_since=NOW - 7 * 3600)
    (f,) = snap.code_findings(lag, stamp, "2026-12-19 13:15", NOW)
    assert "waited 7 hours" in f["reason"]


def test_diagnose_says_how_to_fix_it():
    row = {
        "lane": snap.LANE_DIRECT,
        "light": "yellow",
        "code_checks": [
            {
                "check": "worktree behind main",
                "reason": "The drip worktree is 37 commits behind origin/main.",
                "commits_behind": 37,
                "behind_hours": 96.0,
            }
        ],
    }
    findings = []
    dx.check_code(row, findings)
    (f,) = findings
    assert f["kind"] == "one-off" and f["severity"] == "yellow"
    assert "rule 3" in f["suggested_action"]
    assert f["evidence"]["numbers"]["commits_behind"] == 37

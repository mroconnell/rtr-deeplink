"""WO-2047: keep the drip worktree caught up to `origin/main` by itself.

The three drips (YouTube, Vimeo, direct) all run scripts/youtube_drip.py
from one git worktree on this Mac (`~/rtr-deeplink-drip-worktree`, branch
`drip-local`). Before this, a person pulled `main` into it by hand. On
2026-12-23 it was found 4 days behind: a queue line re-added on `main`
(#2325, a Yazoo City MS Granicus line) was invisible to the direct drip,
and all three processes ran code that was days older than the fixes
merged for them.

What this module does, between two drip turns:

1. At most once an hour across all three processes (the time of the last
   fetch is shared in ``~/.rtr/drip_update.json``), and only by the
   process that holds ``~/.rtr/drip_update.lock`` (fcntl, non-blocking:
   the other two simply skip), it runs ``git fetch origin main`` in the
   worktree this script lives in. No other checkout is touched. (The
   worktree shares its ``.git`` with the main checkout, so the fetch moves
   the shared ``origin/main`` ref, the same as any fetch; no other working
   tree or branch changes.)
2. If ``origin/main`` moved, it fast-forwards the worktree to it. The one
   local edit it handles is the probe CSV
   (``scripts/tier3_auto_transcription_queue_probe.csv``), which the drip
   Mac rewrites locally: the result is main's lines first, then every line
   the local copy added (a line in the local file that was in neither the
   old commit's copy nor main's). A row main removed on purpose stays
   removed. A tracked file whose local copy is byte-for-byte the same as
   main's (say a queue file after its `advance` PR merged) is also fine:
   nothing is lost.
3. Anything else -- another local edit, a staged change, a ``drip-local``
   that has commits ``origin/main`` lacks, a fast-forward git refuses --
   changes nothing and returns an ALERT reason. Nothing is ever forced.
4. Every process then compares the worktree's HEAD with the commit its own
   code was loaded from. If a ``*.py`` file it has imported changed, or a
   data file under ``app/`` (reference data some modules read once and
   cache), it asks to restart. The drip restarts only at a safe point (no
   Whisper job, no download, no ingest running) with ``os.execv``, so the
   pid stays the same and ``caffeinate -is`` keeps its assertion (on macOS
   caffeinate runs as a *child* of the pid it asserts for, confirmed
   2026-12-23 with ``pmset -g assertions`` across an execv).

Pure functions take the repo and file paths as arguments, so
tests/test_drip_self_update.py runs them against a temporary origin plus
worktree. Makes no network request other than the git fetch.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set

PROBE_REL = "scripts/tier3_auto_transcription_queue_probe.csv"
RTR_ROOT = Path.home() / ".rtr"
LOCK_PATH = RTR_ROOT / "drip_update.lock"
STATUS_PATH = RTR_ROOT / "drip_update.json"
BACKUP_DIR = RTR_ROOT / "drip_update_backups"
# One fetch an hour for the three processes together.
FETCH_INTERVAL_SECONDS = 3600.0
GIT_TIMEOUT_SECONDS = 120.0
# The same ALERT (same reason) is raised again at most this often; the log
# still gets a plain warning line each hour.
ALERT_REPEAT_SECONDS = 24 * 3600.0
# Code paths whose change makes a process restart even when the file is
# not one it has imported yet (the dashboard has no sys.modules to read).
CODE_DIRS = ("scripts/", "app/", "archive/", "worker/")


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True, timeout: float = 30.0) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def git_bytes(repo: Path, *args: str) -> Optional[bytes]:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def is_worktree_root(repo: Path) -> bool:
    try:
        top = git(repo, "rev-parse", "--show-toplevel").strip()
    except (GitError, OSError, subprocess.TimeoutExpired):
        return False
    return Path(top).resolve() == Path(repo).resolve()


def changed_paths(repo: Path, old: str, new: str) -> List[str]:
    if old == new:
        return []
    out = git(repo, "diff", "--name-only", old, new)
    return [p for p in out.splitlines() if p]


# ---- the probe CSV ---------------------------------------------------------


def _key(line: bytes) -> bytes:
    return line.rstrip(b"\r\n")


def merge_probe_lines(main: bytes, base: Optional[bytes], local: bytes) -> bytes:
    """Main's file unchanged, then each line `local` added: a line (line
    endings ignored) that is in neither `base` (the copy at the commit the
    worktree was on) nor `main`. Order is kept and an added line is written
    once. Each line keeps its own bytes, so `git diff` afterwards shows only
    the added lines."""
    main_keys = {_key(x) for x in main.splitlines(keepends=True)}
    base_keys = (
        {_key(x) for x in base.splitlines(keepends=True)} if base is not None else set()
    )
    added: List[bytes] = []
    seen: Set[bytes] = set()
    for line in local.splitlines(keepends=True):
        k = _key(line)
        if not k or k in main_keys or k in base_keys or k in seen:
            continue
        seen.add(k)
        added.append(line if line.endswith(b"\n") else line + b"\n")
    if not added:
        return main
    out = main
    if out and not out.endswith(b"\n"):
        out += b"\n"
    return out + b"".join(added)


def write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".wo2047.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---- one update ------------------------------------------------------------


@dataclass
class UpdateResult:
    status: str  # "current" | "updated" | "refused"
    old: str = ""
    new: str = ""
    reason: str = ""
    probe_lines_kept: int = 0
    discarded_same_as_main: List[str] = field(default_factory=list)

    @property
    def refused(self) -> bool:
        return self.status == "refused"


def local_changes(repo: Path) -> List[tuple]:
    """(XY status, path) for every tracked file that differs from HEAD
    (index or working tree). Untracked files are left alone: git itself
    refuses a fast-forward that would overwrite one."""
    out = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    items, parts, i = [], out.split("\0"), 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if not entry:
            continue
        xy, path = entry[:2], entry[3:]
        if xy[0] in "RC":
            i += 1  # the rename's source path follows
        items.append((xy, path))
    return items


def update_worktree(
    repo: Path,
    target: str = "origin/main",
    *,
    probe_rel: str = PROBE_REL,
    backup_dir: Optional[Path] = None,
) -> UpdateResult:
    """Fast-forward `repo` to `target` (already fetched), keeping the probe
    CSV's local-only lines. Refuses, changing nothing, in every other case."""
    old = head(repo)
    new = git(repo, "rev-parse", target).strip()
    if old == new:
        return UpdateResult("current", old, new)
    ancestor = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", old, new],
        capture_output=True,
    )
    if ancestor.returncode != 0:
        ahead = git(repo, "rev-list", "--count", f"{new}..{old}").strip()
        return UpdateResult(
            "refused",
            old,
            new,
            f"the worktree's branch has {ahead} commit(s) {target} does not;"
            " it cannot be fast-forwarded",
        )
    probe_dirty = False
    same_as_main: List[str] = []
    for xy, path in local_changes(repo):
        if xy[0] not in " ?":
            return UpdateResult(
                "refused", old, new, f"a staged change in {path} ({xy.strip()})"
            )
        if path == probe_rel and xy[1] == "M":
            probe_dirty = True
            continue
        local_file = repo / path
        theirs = git_bytes(repo, "show", f"{new}:{path}")
        if (
            xy[1] == "M"
            and theirs is not None
            and local_file.is_file()
            and local_file.read_bytes() == theirs
        ):
            same_as_main.append(path)
            continue
        return UpdateResult(
            "refused", old, new, f"a local edit in {path} ({xy.strip()})"
        )

    probe_path = repo / probe_rel
    local_probe = probe_path.read_bytes() if probe_dirty else None
    base_probe = git_bytes(repo, "show", f"{old}:{probe_rel}") if probe_dirty else None
    if local_probe is not None and backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (backup_dir / f"probe_csv.bak-{stamp}-{old[:8]}").write_bytes(local_probe)

    restore = ([probe_rel] if probe_dirty else []) + same_as_main
    if restore:
        git(repo, "checkout", "--", *restore)
    try:
        git(repo, "merge", "--ff-only", "--quiet", new, timeout=GIT_TIMEOUT_SECONDS)
    except (GitError, subprocess.TimeoutExpired) as e:
        # Put the local probe file back exactly as it was. The other
        # restored files were identical to main's, so nothing else changed.
        if local_probe is not None and head(repo) == old:
            write_atomic(probe_path, local_probe)
        return UpdateResult("refused", old, new, f"the fast-forward failed: {e}")

    kept = 0
    if local_probe is not None:
        main_probe = probe_path.read_bytes() if probe_path.exists() else b""
        merged = merge_probe_lines(main_probe, base_probe, local_probe)
        if merged != main_probe:
            write_atomic(probe_path, merged)
            kept = len(merged.splitlines()) - len(main_probe.splitlines())
    return UpdateResult(
        "updated",
        old,
        new,
        probe_lines_kept=kept,
        discarded_same_as_main=same_as_main,
    )


# ---- what changed means a restart -------------------------------------------


def loaded_repo_files(repo: Path, modules: Optional[Iterable] = None) -> Set[str]:
    """Repo-relative paths of the .py files this process has imported."""
    root = Path(repo).resolve()
    out: Set[str] = set()
    for mod in list(modules if modules is not None else sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if not f:
            continue
        try:
            rel = Path(f).resolve().relative_to(root)
        except (ValueError, OSError):
            continue
        out.add(rel.as_posix())
    return out


def restart_reasons(changed: Iterable[str], loaded: Optional[Set[str]]) -> List[str]:
    """Changed paths that need a fresh process: a .py file it imported (or,
    with `loaded` None, any .py under CODE_DIRS), or a data file under app/
    (reference data read once and cached in memory). Queue files under
    scripts/ are re-read every turn, so they never need one."""
    out = []
    for p in changed:
        if p.endswith(".py"):
            if (loaded is None and p.startswith(CODE_DIRS)) or (
                loaded is not None and p in loaded
            ):
                out.append(p)
        elif p.startswith("app/"):
            out.append(p)
    return out


# ---- shared status file and lock -------------------------------------------


def read_status(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_status(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, (json.dumps(data, indent=1) + "\n").encode())


class UpdateLock:
    """Non-blocking fcntl lock: `with UpdateLock(p) as got:` -- `got` is
    False when another drip holds it."""

    def __init__(self, path: Path):
        self.path = path
        self._f = None

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, "w")
        try:
            fcntl.flock(self._f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._f.close()
            self._f = None
            return False
        return True

    def __exit__(self, *exc) -> None:
        if self._f is not None:
            fcntl.flock(self._f, fcntl.LOCK_UN)
            self._f.close()
            self._f = None


# ---- the per-process driver ------------------------------------------------


@dataclass
class CheckResult:
    restart: List[str] = field(default_factory=list)  # paths that need one
    head: str = ""
    update: Optional[UpdateResult] = None


class SelfUpdater:
    """One per drip process. `check()` is called between turns (from a
    thread: the fetch may take a few seconds); `restart()` execs."""

    def __init__(
        self,
        repo: Path,
        *,
        log: Callable[[str], None],
        alert: Callable[[str], None],
        lock_path: Path = LOCK_PATH,
        status_path: Path = STATUS_PATH,
        backup_dir: Optional[Path] = BACKUP_DIR,
        stamp_path: Optional[Path] = None,
        interval: float = FETCH_INTERVAL_SECONDS,
        probe_rel: str = PROBE_REL,
    ):
        self.repo = Path(repo)
        self.log = log
        self.alert = alert
        self.lock_path = lock_path
        self.status_path = status_path
        self.backup_dir = backup_dir
        self.stamp_path = stamp_path
        self.interval = interval
        self.probe_rel = probe_rel
        self.code_commit = head(self.repo)
        self.started_at = time.time()
        self._seen_head = self.code_commit
        self._restart: List[str] = []
        self.pending_since: Optional[float] = None
        self.write_stamp()

    # the stamp the dashboard reads (its `ps` start time does not change on
    # an execv, so it cannot tell when the code was loaded)
    def write_stamp(self, now: Optional[float] = None) -> None:
        if self.stamp_path is None:
            return
        data = {
            "pid": os.getpid(),
            "code_commit": self.code_commit,
            "loaded_at": self.started_at,
            "worktree_head": self._seen_head,
            "restart_pending": bool(self._restart),
            "pending_since": self.pending_since,
            "pending_paths": self._restart[:10],
            "checked_at": now or time.time(),
        }
        try:
            write_status(self.stamp_path, data)
        except OSError:
            pass

    def maybe_update(self, now: Optional[float] = None) -> Optional[UpdateResult]:
        """Fetch + fast-forward, if this process holds the lock and the last
        fetch (by any drip) is over `interval` old. Never raises."""
        now = now or time.time()
        status = read_status(self.status_path)
        if now - float(status.get("last_fetch_at") or 0) < self.interval:
            return None
        with UpdateLock(self.lock_path) as got:
            if not got:
                return None
            status = read_status(self.status_path)  # re-read under the lock
            if now - float(status.get("last_fetch_at") or 0) < self.interval:
                return None
            status["last_fetch_at"] = now
            result: Optional[UpdateResult] = None
            try:
                git(
                    self.repo,
                    "fetch",
                    "--quiet",
                    "origin",
                    "main",
                    timeout=GIT_TIMEOUT_SECONDS,
                )
                behind = git(self.repo, "rev-list", "--count", "HEAD..origin/main")
                if behind.strip() != "0":
                    self.log(
                        f"self-update: origin/main moved; updating the worktree"
                        f" {head(self.repo)[:8]} -> "
                        f"{git(self.repo, 'rev-parse', 'origin/main').strip()[:8]}"
                        f" ({behind.strip()} commit(s))"
                    )
                result = update_worktree(
                    self.repo, probe_rel=self.probe_rel, backup_dir=self.backup_dir
                )
            except (GitError, OSError, subprocess.TimeoutExpired) as e:
                status["last_error"] = str(e)[:300]
                status["last_error_at"] = now
                write_status(self.status_path, status)
                self.log(f"self-update: could not fetch or update: {e}")
                return None
            status["last_result"] = result.status
            status["last_result_at"] = now
            if result.status == "updated":
                status["last_update_at"] = now
                status["last_update"] = f"{result.old[:8]} -> {result.new[:8]}"
                status.pop("alert", None)
                extra = (
                    f"; kept {result.probe_lines_kept} local-only probe CSV line(s)"
                    if result.probe_lines_kept
                    else ""
                )
                self.log(
                    f"self-update: worktree updated {result.old[:8]} ->"
                    f" {result.new[:8]}{extra}"
                )
            elif result.refused:
                message = (
                    f"self-update refused: {result.reason}. The worktree is still"
                    f" on {result.old[:8]}, origin/main is {result.new[:8]}. Fix it"
                    " by hand (docs/YOUTUBE_DRIP_RUNBOOK.md, rule 3)."
                )
                prev = status.get("alert") or {}
                if (
                    prev.get("reason") != result.reason
                    or now - float(prev.get("at") or 0) >= ALERT_REPEAT_SECONDS
                ):
                    self.alert(message)
                    status["alert"] = {"reason": result.reason, "at": now}
                else:
                    self.log(f"ALERT (repeat, already raised) {message}")
            write_status(self.status_path, status)
            return result

    def check(self, now: Optional[float] = None) -> CheckResult:
        """Between two turns. Returns the paths that need a restart (empty
        when none is needed). Never raises."""
        now = now or time.time()
        update = self.maybe_update(now)
        try:
            current = head(self.repo)
        except (GitError, OSError, subprocess.TimeoutExpired):
            return CheckResult(self._restart, self._seen_head, update)
        if current != self._seen_head:
            self._seen_head = current
            try:
                changed = changed_paths(self.repo, self.code_commit, current)
            except (GitError, OSError, subprocess.TimeoutExpired):
                changed = []
            self._restart = restart_reasons(changed, loaded_repo_files(self.repo))
            if self._restart and self.pending_since is None:
                self.pending_since = now
            if not self._restart:
                self.pending_since = None
            if "requirements.txt" in changed:
                self.log(
                    "self-update: requirements.txt changed; a new package needs"
                    " `.venv/bin/pip install -r requirements.txt` by hand"
                )
        self.write_stamp(now)
        return CheckResult(self._restart, current, update)

    def restart(self, reason: str = "") -> None:
        """Replace this process with a fresh one, same arguments, same pid."""
        self.log(
            f"self-update: restarting on new code {self.code_commit[:8]} ->"
            f" {self._seen_head[:8]} ({reason or ', '.join(self._restart[:5])})"
        )
        restart_process()


def restart_argv() -> List[str]:
    """The interpreter (the venv's python) plus the original flags (-u) and
    arguments. sys.orig_argv keeps the flags that sys.argv drops."""
    rest = getattr(sys, "orig_argv", None)
    rest = list(rest[1:]) if rest else list(sys.argv)
    return [sys.executable] + rest


def restart_process() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    import logging

    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass
    os.execv(sys.executable, restart_argv())


# ---- for the dashboard ------------------------------------------------------


def worktree_lag(repo: Path, now: Optional[float] = None) -> dict:
    """How far the worktree is behind the local origin/main ref (no fetch):
    commits behind and the age in hours of the oldest commit it lacks, plus
    the time of the newest commit in HEAD that changed code."""
    now = now or time.time()
    out: dict = {"behind": None, "behind_hours": None, "last_code_change_at": None}
    try:
        out["head"] = head(repo)
        missing = git(
            repo, "rev-list", "--reverse", "--format=%ct", "HEAD..origin/main"
        )
        times = [int(x) for x in missing.split() if x.isdigit()]
        out["behind"] = len(times)
        if times:
            out["behind_hours"] = round((now - min(times)) / 3600, 1)
        last = git(
            repo,
            "log",
            "-1",
            "--format=%ct",
            "HEAD",
            "--",
            *[f"{d}*.py" for d in CODE_DIRS],
            "app/",
        ).strip()
        out["last_code_change_at"] = int(last) if last else None
    except (GitError, OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return out

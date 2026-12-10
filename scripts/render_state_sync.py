#!/usr/bin/env python3
"""Sync ``~/.nanobot`` with a private git repo (Render free-tier state).

Render's free web services have an ephemeral filesystem and no persistent
disks, so nanobot's config/sessions/memory would vanish on every restart.
This script keeps a dedicated *state repo* whose contents mirror the data
directory:

* ``restore`` -- clone/pull the state repo, then copy it into the data dir
  (called from entrypoint.sh on boot, before the template config is created).
* ``push``    -- mirror the data dir back into the state repo, sanitizing
  ``config.json`` (env-secret values become ``${VAR}`` placeholders, which
  nanobot's config loader re-expands at boot), commit and push.
* ``watch``   -- ``push`` every ``NANOBOT_STATE_SYNC_INTERVAL`` seconds, plus
  one final push on SIGTERM/SIGINT. Pushed by a background process because a
  hard-killed container never runs shutdown hooks.

Configuration (environment):
    NANOBOT_STATE_REPO_URL   https URL of the *private* state repo (required)
    NANOBOT_STATE_TOKEN      fine-grained PAT, Contents read/write on that
                             repo only (falls back to GITHUB_TOKEN)
    NANOBOT_STATE_BRANCH     default: main
    NANOBOT_STATE_SYNC_INTERVAL  watch interval in seconds, default: 180
    NANOBOT_DATA_DIR         default: ~/.nanobot (mainly for tests)
    NANOBOT_STATE_DIR        clone location, default: ~/state-repo

Secrets are never printed. A failed restore/push logs loudly but, except for
restore's exit code, never crashes the gateway.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

EXCLUDE_DIRS = {".git", "logs", "run", "updates", "__pycache__", ".cache"}
PROTECTED_FILES = {".gitignore"}
GITIGNORE = ".git\nlogs/\nrun/\nupdates/\n__pycache__/\n*.sqlite3-wal\n*.sqlite3-shm\n"


def log(message: str) -> None:
    print(f"[state-sync] {message}", flush=True)


def redact(text: str) -> str:
    token = token_value()
    return text.replace(token, "***") if token else text


def token_value() -> str:
    return os.environ.get("NANOBOT_STATE_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def data_dir() -> Path:
    override = os.environ.get("NANOBOT_DATA_DIR")
    return Path(override).expanduser() if override else Path.home() / ".nanobot"


def state_dir() -> Path:
    override = os.environ.get("NANOBOT_STATE_DIR")
    return Path(override).expanduser() if override else Path.home() / "state-repo"


def repo_url() -> str:
    return os.environ.get("NANOBOT_STATE_REPO_URL", "").strip()


def branch() -> str:
    return os.environ.get("NANOBOT_STATE_BRANCH", "main").strip() or "main"


def sync_interval() -> int:
    try:
        return max(10, int(os.environ.get("NANOBOT_STATE_SYNC_INTERVAL", "180")))
    except ValueError:
        return 180


def authed_url(url: str) -> str:
    """Embed the token for https clones; leave file:// and ssh URLs alone."""
    token = token_value()
    if not token or not url.startswith(("https://", "http://")):
        return url
    parsed = urllib.parse.urlparse(url)
    if "@" in parsed.netloc:
        return url
    user = urllib.parse.quote("x-access-token", safe="")
    password = urllib.parse.quote(token, safe="")
    return parsed._replace(netloc=f"{user}:{password}@{parsed.netloc}").geturl()


def run_git(args: list[str], cwd: Path | None = None, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout
    )


def remote_branch_exists(repo: Path) -> bool:
    result = run_git(["ls-remote", "--heads", "origin", branch()], cwd=repo)
    return result.returncode == 0 and bool(result.stdout.strip())


def ensure_repo() -> bool:
    """Clone the state repo into state_dir() (or reuse the existing clone)."""
    if not repo_url():
        log("NANOBOT_STATE_REPO_URL is not set — state sync disabled")
        return False
    workdir = state_dir()
    if (workdir / ".git").is_dir():
        return True
    if workdir.exists() and any(workdir.iterdir()):
        log(f"error: {workdir} exists but is not a git clone — refusing to use it")
        return False
    workdir.parent.mkdir(parents=True, exist_ok=True)
    log("cloning state repo…")
    result = run_git(["clone", "--quiet", authed_url(repo_url()), str(workdir)])
    if result.returncode != 0:
        log(f"error: clone failed: {redact(result.stderr.strip())}")
        return False
    run_git(["config", "user.name", "nanobot-render"], cwd=workdir)
    run_git(["config", "user.email", "nanobot-render@localhost"], cwd=workdir)
    if remote_branch_exists(workdir):
        result = run_git(["checkout", "--quiet", branch()], cwd=workdir)
        if result.returncode != 0:
            log(f"error: checkout {branch()} failed: {redact(result.stderr.strip())}")
            return False
    else:
        # Empty repo (first boot) or branch not created yet: start it locally.
        run_git(["checkout", "--quiet", "-b", branch()], cwd=workdir)
    gitignore = workdir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(GITIGNORE)
    return True


def secret_placeholders() -> list[tuple[str, str]]:
    """(value, VAR) pairs for env secrets with length >= 8, longest first.

    A variable counts as a secret when its name looks credential-bearing
    (``_KEY``/``_TOKEN``/``_SECRET``/``_PASSWORD``/``_URI``/``CONNECTION``)
    or when its value is a URI with embedded credentials
    (``scheme://user:password@host``), whatever its name — e.g. a MongoDB
    ``MDB_MCP_CONNECTION_STRING`` pasted literally into the MCP config.
    """
    credentialed_uri = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
    pairs: list[tuple[str, str]] = []
    for name, value in os.environ.items():
        if len(value) < 8:
            continue
        if any(
            marker in name
            for marker in ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_URI", "CONNECTION")
        ) or credentialed_uri.search(value):
            pairs.append((value, name))
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def sanitize_value(value: object, placeholders: list[tuple[str, str]]) -> object:
    if isinstance(value, str):
        for secret, name in placeholders:
            if secret in value:
                value = value.replace(secret, f"${{{name}}}")
        return value
    if isinstance(value, dict):
        return {key: sanitize_value(item, placeholders) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_value(item, placeholders) for item in value]
    return value


def write_sanitized_config(src: Path, dst: Path) -> None:
    try:
        data = json.loads(src.read_text())
    except (OSError, ValueError) as error:
        log(f"warning: cannot sanitize {src} ({error}); copying as-is")
        shutil.copy2(src, dst)
        return
    sanitized = sanitize_value(data, secret_placeholders())
    dst.write_text(json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n")


def backup_sqlite(src: Path, dst: Path) -> bool:
    """Consistent copy of a live sqlite DB via the backup API."""
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    try:
        source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(tmp)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        tmp.replace(dst)
        return True
    except sqlite3.Error:
        tmp.unlink(missing_ok=True)
        return False


def is_excluded(relative: Path) -> bool:
    if any(part in EXCLUDE_DIRS for part in relative.parts):
        return True
    name = relative.name
    return name in PROTECTED_FILES or name.endswith(("-wal", "-shm"))


def sync_tree(src: Path, dst: Path, *, sanitize_config: bool, delete_extra: bool) -> None:
    src_files: set[Path] = set()
    if not src.is_dir():
        return
    for path in sorted(src.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(src)
        if is_excluded(relative):
            continue
        src_files.add(relative)
        target = dst / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative == Path("config.json") and sanitize_config:
            write_sanitized_config(path, target)
        elif path.suffix == ".sqlite3" and not backup_sqlite(path, target):
            shutil.copy2(path, target)
        elif not target.exists() or target.stat().st_size != path.stat().st_size or (
            target.stat().st_mtime < path.stat().st_mtime
        ):
            shutil.copy2(path, target)
    if delete_extra and dst.is_dir():
        for path in sorted(dst.rglob("*"), reverse=True):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(dst)
            if not is_excluded(relative) and relative not in src_files:
                path.unlink()


def pull_latest(repo: Path) -> bool:
    """Bring the local branch up to date; False on conflict (skipped cycle)."""
    has_commits = run_git(["rev-parse", "--verify", "HEAD"], cwd=repo).returncode == 0
    if not remote_branch_exists(repo):
        return True
    fetched = run_git(["fetch", "--quiet", "origin", branch()], cwd=repo)
    if fetched.returncode != 0:
        log(f"warning: fetch failed: {redact(fetched.stderr.strip())}")
        return False
    if not has_commits:
        result = run_git(["checkout", "--quiet", branch()], cwd=repo)
        return result.returncode == 0
    dirty = run_git(["status", "--porcelain"], cwd=repo).stdout.strip()
    if dirty:
        run_git(["add", "-A"], cwd=repo)
        run_git(["commit", "--quiet", "-m", "nanobot state (pre-rebase)"], cwd=repo)
    result = run_git(["rebase", f"origin/{branch()}"], cwd=repo)
    if result.returncode != 0:
        run_git(["rebase", "--abort"], cwd=repo)
        log("warning: rebase conflict with remote state — skipping this sync cycle")
        return False
    return True


def restore() -> int:
    if not repo_url():
        return 0
    if not ensure_repo():
        return 1
    repo = state_dir()
    if not pull_latest(repo):
        log("warning: proceeding with a possibly stale local state clone")
    sync_tree(repo, data_dir(), sanitize_config=False, delete_extra=False)
    log(f"restored state into {data_dir()}")
    return 0


def push_once() -> bool:
    if not repo_url():
        return False
    try:
        if not ensure_repo() or not pull_latest(state_dir()):
            return False
        repo = state_dir()
        sync_tree(data_dir(), repo, sanitize_config=True, delete_extra=True)
        run_git(["add", "-A"], cwd=repo)
        dirty = run_git(["status", "--porcelain"], cwd=repo).stdout.strip()
        if dirty:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            run_git(["commit", "--quiet", "-m", f"nanobot state {stamp}"], cwd=repo)
        elif remote_branch_exists(repo):
            return True  # nothing changed and nothing waiting to push
        pushed = run_git(["push", "--quiet", "origin", f"HEAD:{branch()}"], cwd=repo)
        if pushed.returncode == 0:
            log("state pushed")
            return True
        log(f"warning: push rejected ({redact(pushed.stderr.strip())}); rebasing and retrying")
        if not pull_latest(repo):
            return False
        pushed = run_git(["push", "--quiet", "origin", f"HEAD:{branch()}"], cwd=repo)
        if pushed.returncode != 0:
            log(f"error: push failed: {redact(pushed.stderr.strip())}")
            return False
        log("state pushed after rebase")
        return True
    except Exception as error:  # a sync failure must never crash the gateway
        log(f"error: push failed: {error}")
        return False


def watch() -> int:
    stopping = False

    def handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    interval = sync_interval()
    log(f"watching every {interval}s (branch={branch()})")
    while not stopping:
        push_once()
        deadline = time.monotonic() + interval
        while not stopping and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    log("shutdown signal received — final push")
    push_once()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("restore", "push", "watch"):
        subparsers.add_parser(command)
    args = parser.parse_args(argv)
    if args.command == "restore":
        return restore()
    if args.command == "push":
        return 0 if push_once() else 1
    return watch()


if __name__ == "__main__":
    sys.exit(main())

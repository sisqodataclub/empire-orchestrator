# orchestration/git_workspace.py
"""
Per-workspace git versioning + pre-destructive checkpoints.

Each agent workspace gets its own git repository. A background
snapshotter commits whenever the working tree is dirty. Destructive
shell commands and direct deletes take an extra checkpoint with a
descriptive commit message so the recovery target is easy to find.

Why this exists
───────────────
The workspace is a shared filesystem between the CEO, every worker,
the debug terminal, and the user (via the dashboard). Any of them
can overwrite or delete files. Versioning every state change means
"roll back to before the accident" is a single `git checkout`.

Design notes
────────────
• ensure_repo() is idempotent. It runs on every GitWorkspace
  construction and exits fast if .git already exists, so multiple
  callers (worker, debug terminal, tests) never race to init.

• Rollback is additive. We snapshot the current state first, then
  rewrite the working tree to match the target commit and commit
  that as a new HEAD. History is never rewritten, so any rollback
  can itself be undone by rolling back to the pre-rollback
  snapshot.

• We shell out to git. It's the same binary on every machine, and
  reimplementing its object store would be a distraction.

• .gitignore is written once on first init and never touched again.
  Edit it by hand if you want a different set of tracked files.

• Index.lock contention. Two processes (a worker and the debug
  terminal, for example) can run git against the same repo. Git's
  own lockfile makes the losing side fail with
  "Unable to create index.lock". _run() retries once after a short
  sleep — the operation is always safe to retry.

• Fail safe for the checkpoint helpers. A broken git install, a
  locked repo, or a full disk must never block the operation the
  caller was about to perform. The checkpoint functions return None
  on failure and log the traceback; the caller proceeds.
"""

import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════
# What we refuse to version
# ══════════════════════════════════════════════════════════════════════
# These are large, binary, or change on every message. Versioning them
# would bloat the repo and make every diff unreadable.
GITIGNORE_CONTENT = """\
# ── Python ────────────────────────────────────────────────────────────
__pycache__/
*.py[cod]
*.egg-info/
.venv/
venv/

# ── Node ──────────────────────────────────────────────────────────────
node_modules/

# ── Secrets & env ─────────────────────────────────────────────────────
.env
.env.*

# ── Runtime state (binary / large / high-churn) ───────────────────────
ai_civilization/inbox.db
ai_civilization/inbox.db-*
ai_civilization/scheduler.db
ai_civilization/scheduler.db-*
ai_civilization/*.sqlite3
ai_civilization/chroma_db/
ai_civilization/scratch/
ai_civilization/mission_logs/
inbox_attachments/

# ── Logs ──────────────────────────────────────────────────────────────
*.log
logs/

# ── OS cruft ──────────────────────────────────────────────────────────
.DS_Store
Thumbs.db
"""


# ══════════════════════════════════════════════════════════════════════
# Destructive-command detection
# ══════════════════════════════════════════════════════════════════════
# Shell patterns that indicate a destructive command is about to run.
# Deliberately over-trigger — a spurious checkpoint costs a few KB,
# a missed one costs files.
_DESTRUCTIVE_SHELL_PATTERNS = [
    (re.compile(r"\brm\b"),                    "rm"),
    (re.compile(r"\brmdir\b"),                 "rmdir"),
    (re.compile(r"\bmv\b"),                    "mv"),
    (re.compile(r"\btruncate\b"),              "truncate"),
    (re.compile(r"\bshred\b"),                 "shred"),
    (re.compile(r"\bdd\b"),                    "dd"),
    (re.compile(r"(^|[^>])>\s*[^\s|&;>]+"),    "shell redirection"),
    (re.compile(r"\bfind\b[^|;&]*-delete\b"),  "find -delete"),
    (re.compile(r"\bgit\s+clean\b"),           "git clean"),
    (re.compile(r"\bgit\s+reset\s+--hard\b"),  "git reset --hard"),
    (re.compile(r"\bgit\s+checkout\s+--\s"),   "git checkout --"),
]


def looks_destructive(command: str) -> Optional[str]:
    """
    Return a short label if the shell command looks destructive, else None.
    The label is embedded in the checkpoint's commit message.
    """
    if not command:
        return None
    for pattern, label in _DESTRUCTIVE_SHELL_PATTERNS:
        if pattern.search(command):
            return label
    return None


# ══════════════════════════════════════════════════════════════════════
# GitWorkspace
# ══════════════════════════════════════════════════════════════════════
class GitWorkspace:
    def __init__(
        self,
        workspace,
        author_name: str = "empire-bot",
        author_email: str = "bot@empire.local",
    ):
        self.workspace = Path(workspace).resolve()
        self.author_name = author_name
        self.author_email = author_email
        self._env = {
            **os.environ,
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
        self._lock = threading.Lock()

    # ── plumbing ──────────────────────────────────────────────────────
    def _run(self, *args, check: bool = True, timeout: int = 30):
        """
        Run a git command. Retries once on index.lock contention.

        Called from worker threads and, potentially, from a debug
        subprocess (spawned by the dashboard's debug terminal). Two
        processes acting on the same .git directory can collide on
        the index lock. The retry is safe — every command we run is
        idempotent or atomic at the git layer.
        """
        for attempt in (1, 2):
            try:
                return subprocess.run(
                    ["git", *args],
                    cwd=str(self.workspace),
                    env=self._env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=check,
                )
            except FileNotFoundError:
                raise RuntimeError(
                    "git is not installed in this image. "
                    "Add `git` to the Dockerfile's apt-get line and rebuild."
                )
            except subprocess.CalledProcessError as e:
                stderr = e.stderr or ""
                if attempt == 1 and "index.lock" in stderr:
                    logger.info("git index.lock contention, retrying in 0.5s")
                    time.sleep(0.5)
                    continue
                logger.error(
                    "git %s failed: rc=%s stdout=%r stderr=%r",
                    " ".join(args), e.returncode, e.stdout, stderr,
                )
                raise

    def _has_staged_changes(self) -> bool:
        # `git diff --cached --quiet` → rc 0 if no diff, 1 if diff.
        r = self._run("diff", "--cached", "--quiet", check=False)
        return r.returncode != 0

    # ── public API ────────────────────────────────────────────────────
    def ensure_repo(self) -> None:
        """Initialise the repo if it doesn't exist. Idempotent."""
        if (self.workspace / ".git").exists():
            return
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._run("init", "-q", "-b", "main")

        gi = self.workspace / ".gitignore"
        if not gi.exists():
            gi.write_text(GITIGNORE_CONTENT, encoding="utf-8")

        # Per-repo identity so we don't depend on a global git config.
        self._run("config", "user.name", self.author_name)
        self._run("config", "user.email", self.author_email)

        self._run("add", "-A")
        self._run("commit", "-q", "-m", "initial snapshot", "--allow-empty")

    def is_dirty(self) -> bool:
        r = self._run("status", "--porcelain")
        return bool(r.stdout.strip())

    def head(self) -> str:
        return self._run("rev-parse", "HEAD").stdout.strip()

    def snapshot(self, message: str, allow_empty: bool = False) -> Optional[str]:
        """
        Stage everything and commit. Returns the new HEAD sha, or None
        if there was nothing to commit and allow_empty is False.
        """
        with self._lock:
            self._run("add", "-A")
            if not allow_empty and not self._has_staged_changes():
                return None
            args = ["commit", "-q", "-m", (message or "auto snapshot").strip()]
            if allow_empty:
                args.append("--allow-empty")
            self._run(*args)
            return self.head()

    def snapshot_before(self, operation: str, targets=None) -> Optional[str]:
        """
        Checkpoint before a destructive operation.

        Returns the sha of the pre-state commit. If the tree was
        already clean (HEAD already reflects reality), the existing
        HEAD is returned and no commit is made — so a no-op delete
        doesn't leave a dangling empty commit behind.

        `targets` can be a str, a list of str, or None. It's embedded
        in the commit message so history reads naturally:
            "pre-delete: src/db.py"
            "pre-shell: rm: rm -rf node_modules"
        """
        if targets is None:
            summary = ""
        elif isinstance(targets, str):
            summary = targets.strip()
        else:
            summary = ", ".join(str(t) for t in targets if t)
        msg = (
            f"pre-{operation}: {summary[:120]}"
            if summary
            else f"pre-{operation}"
        )
        new_sha = self.snapshot(msg)
        return new_sha if new_sha else self.head()

    def log(self, limit: int = 50, path: Optional[str] = None) -> List[dict]:
        fmt = "%H%x1f%h%x1f%an%x1f%aI%x1f%s%x1e"
        args = ["log", f"-n{limit}", f"--pretty=format:{fmt}"]
        if path:
            args += ["--", path]
        out = self._run(*args, check=False).stdout
        commits = []
        for entry in out.split("\x1e"):
            entry = entry.strip()
            if not entry:
                continue
            try:
                sha, short, author, iso, subject = entry.split("\x1f", 4)
            except ValueError:
                continue
            commits.append({
                "sha": sha, "short": short, "author": author,
                "date": iso, "subject": subject,
            })
        return commits

    def diff(self, base: str, target: str = "HEAD",
             path: Optional[str] = None) -> str:
        args = ["diff", "--no-color", base, target]
        if path:
            args += ["--", path]
        return self._run(*args, check=False).stdout

    def show_file(self, sha: str, path: str) -> Optional[str]:
        r = self._run("show", f"{sha}:{path}", check=False)
        return r.stdout if r.returncode == 0 else None

    def rollback(self, sha: str, message_prefix: str = "rollback to") -> str:
        """
        Restore the entire workspace to `sha` as a NEW commit on top of
        the current HEAD. The prior state is snapshotted first so nothing
        is lost — you can undo a rollback by rolling back to the snapshot.

        Uses the same tree manipulation as `git reset --hard <sha>`, but
        without moving HEAD backwards. Untracked/ignored files (caches,
        SQLite DBs) are left alone.
        """
        with self._lock:
            # 1. Snapshot current state (works even if dirty).
            self._run("add", "-A")
            if self._has_staged_changes():
                self._run(
                    "commit", "-q", "-m",
                    f"pre-rollback snapshot before {sha[:8]}",
                )
            pre = self.head()

            # 2. Reset index + working tree to match `sha`.
            self._run("read-tree", "--reset", "-u", sha)

            # 3. Commit the restored tree as a new HEAD.
            self._run("add", "-A")
            if not self._has_staged_changes():
                # Target tree == current tree; nothing to do.
                return pre
            self._run("commit", "-q", "-m", f"{message_prefix} {sha[:8]}")
            return self.head()


# ══════════════════════════════════════════════════════════════════════
# Background snapshotter
# ══════════════════════════════════════════════════════════════════════
def start_snapshotter(
    workspace,
    interval_seconds: int = 60,
    author_name: str = "empire-bot",
) -> GitWorkspace:
    """
    Spawn a daemon thread that commits whenever the tree is dirty.
    Returns the GitWorkspace it's using so callers can reuse it.
    """
    gw = GitWorkspace(workspace, author_name=author_name)
    gw.ensure_repo()

    def _loop():
        while True:
            time.sleep(interval_seconds)
            try:
                if gw.is_dirty():
                    sha = gw.snapshot("auto snapshot")
                    if sha:
                        logger.info("git auto-snapshot %s", sha[:8])
            except Exception:
                # Never let the snapshotter kill the process.
                logger.exception("snapshot iteration failed")

    threading.Thread(
        target=_loop, daemon=True, name="git-snapshotter",
    ).start()
    logger.info(
        "git snapshotter started (interval=%ss, workspace=%s)",
        interval_seconds, workspace,
    )
    return gw


# ══════════════════════════════════════════════════════════════════════
# Module-level singleton + checkpoint helpers
# ══════════════════════════════════════════════════════════════════════
# gm.py calls register_git(GIT_WORKSPACE) once at boot. Everything else
# (empire_tools.execute_terminal, future file_manager hooks) calls the
# checkpoint_* functions below, which resolve the singleton and either
# take a checkpoint or return None without raising.
_git_singleton: Optional[GitWorkspace] = None


def register_git(gw: GitWorkspace) -> None:
    """Called once by gm.py after creating GIT_WORKSPACE."""
    global _git_singleton
    _git_singleton = gw


def _get_git() -> Optional[GitWorkspace]:
    """Return the registered GitWorkspace, or None if never registered."""
    return _git_singleton


def checkpoint_before_shell(command: str) -> Optional[str]:
    """
    If the shell command looks destructive, checkpoint first.

    Returns the pre-state sha if a checkpoint was made, None
    otherwise. Never raises — a git failure must not block the
    command the caller was about to run.
    """
    kind = looks_destructive(command)
    if not kind:
        return None
    gw = _get_git()
    if gw is None:
        return None
    try:
        return gw.snapshot_before("shell", f"{kind}: {command[:80]}")
    except Exception:
        logger.exception("checkpoint before shell failed for %r", command)
        return None


def checkpoint_before_delete(paths) -> Optional[str]:
    """
    Checkpoint before a direct file/folder delete.

    `paths` can be a str (single path) or a list of str. Returns the
    pre-state sha if a checkpoint was made, None otherwise. Never
    raises.
    """
    gw = _get_git()
    if gw is None:
        return None
    try:
        return gw.snapshot_before("delete", paths)
    except Exception:
        logger.exception("checkpoint before delete failed for %r", paths)
        return None

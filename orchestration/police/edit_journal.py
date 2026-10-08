# orchestration/police/edit_journal.py
"""
Per-turn edit journal + verify-before-report gate.

Records every file_manager write/patch/append a worker makes during
a turn, so SEND_REPLY can be blocked until the worker reviews the
unified diffs of its own edits.

The failure this catches
────────────────────────
An LLM using `action="write"` replaces the whole file. If it forgets
to include a section, or reformats something outside its task, the
loss is silent. A sloppy `patch` can do the same. The verify gate
forces the worker to look at the diff before claiming success.

Data model
──────────
One EditJournal per agent (keyed by agent_name). Each journal holds
zero or more EditRecords for the current turn, plus a `pending` flag.

  pending=True   → the agent has edits it hasn't acknowledged via
                   verify_diff(). SEND_REPLY is blocked.

  pending=False  → no edits, or edits already reviewed.

Every record() sets pending=True. mark_verified() sets it False.
Any new edit after a verify re-sets it, so the worker must verify
again after fixing something.

Thread safety
─────────────
Each agent's dispatcher runs in its own thread and processes one
message at a time, so per-agent state is effectively single-threaded.
A lock is still held on the shared dict for safety during
registration and lookup.
"""
import difflib
import logging
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════
# Tuning constants
# ══════════════════════════════════════════════════════════════════════
# When constitution.py lands inside this folder, these move there.
# Until then, they live here.
_MAX_DIFF_CHARS_PER_FILE = 3000   # cap per-file diff output
_DIFF_CONTEXT_LINES      = 3      # unified diff context lines


# ══════════════════════════════════════════════════════════════════════
# Records
# ══════════════════════════════════════════════════════════════════════
@dataclass
class EditRecord:
    path: str
    action: str               # "write" | "patch" | "append"
    before: str               # original content ("" if file didn't exist)
    after: str                # new content
    existed_before: bool


@dataclass
class EditJournal:
    records: List[EditRecord] = field(default_factory=list)
    pending: bool = False

    def record(
        self,
        path: str,
        action: str,
        before: str,
        after: str,
        existed_before: bool,
    ) -> None:
        self.records.append(EditRecord(
            path=path,
            action=action,
            before=before,
            after=after,
            existed_before=existed_before,
        ))
        self.pending = True

    def mark_verified(self) -> None:
        self.pending = False

    def reset(self) -> None:
        self.records.clear()
        self.pending = False


# ══════════════════════════════════════════════════════════════════════
# Module-level registry
# ══════════════════════════════════════════════════════════════════════
_journals: Dict[str, EditJournal] = {}
_lock = threading.Lock()


def _get(agent_name: str) -> EditJournal:
    with _lock:
        j = _journals.get(agent_name)
        if j is None:
            j = EditJournal()
            _journals[agent_name] = j
        return j


# ── Public API (called by agent_loop and verify_diff) ──────────────
def begin_turn(agent_name: str) -> None:
    """Clear the journal at the start of a new turn."""
    _get(agent_name).reset()


def record(
    agent_name: str,
    path: str,
    action: str,
    before: str,
    after: str,
    existed_before: bool,
) -> None:
    _get(agent_name).record(
        path=path,
        action=action,
        before=before,
        after=after,
        existed_before=existed_before,
    )


def has_pending(agent_name: str) -> bool:
    return _get(agent_name).pending


def pending_paths(agent_name: str) -> List[str]:
    """De-duplicated list of file paths with unverified edits."""
    j = _get(agent_name)
    seen = set()
    out = []
    for r in j.records:
        if r.path not in seen:
            seen.add(r.path)
            out.append(r.path)
    return out


def mark_verified(agent_name: str) -> None:
    _get(agent_name).mark_verified()


# ══════════════════════════════════════════════════════════════════════
# Diff rendering
# ══════════════════════════════════════════════════════════════════════
def render_diffs(
    agent_name: str,
    path_filter: Optional[str] = None,
    context_lines: int = _DIFF_CONTEXT_LINES,
    max_chars_per_file: int = _MAX_DIFF_CHARS_PER_FILE,
) -> str:
    """
    Unified diffs of every edit this turn. Optionally filtered to one
    path. Truncates each file's diff to max_chars_per_file.

    Emits a per-file summary line so a shrinking file is obvious
    even when the diff itself is truncated.
    """
    j = _get(agent_name)
    if not j.records:
        return "(no edits recorded this turn)"

    # Group by path. If the same file was edited multiple times, diff
    # first-before against last-after so the worker sees the net change.
    grouped: Dict[str, dict] = {}
    for r in j.records:
        if path_filter and r.path != path_filter:
            continue
        g = grouped.get(r.path)
        if g is None:
            grouped[r.path] = {
                "path": r.path,
                "actions": [r.action],
                "first_before": r.before,
                "last_after": r.after,
                "existed_before": r.existed_before,
            }
        else:
            g["actions"].append(r.action)
            g["last_after"] = r.after
            if not r.existed_before:
                g["existed_before"] = False

    if not grouped:
        if path_filter:
            return f"(no edits to {path_filter} recorded this turn)"
        return "(no edits recorded this turn)"

    parts = []
    for path, g in grouped.items():
        before = g["first_before"] or ""
        after = g["last_after"] or ""

        before_lines = before.splitlines(keepends=True)
        after_lines = after.splitlines(keepends=True)

        n_before = len(before_lines)
        n_after = len(after_lines)
        delta = n_after - n_before

        header = f"=== {path} ==="
        meta = (
            f"  action(s): {' → '.join(g['actions'])}\n"
            f"  before: {n_before} lines   after: {n_after} lines   "
            f"delta: {delta:+d}"
        )
        if not g["existed_before"]:
            meta += "\n  (file did not exist before — this is a creation)"
        elif g["actions"][-1] == "write":
            warn = "  ⚠️  FULL-FILE WRITE"
            if delta < 0:
                warn += f" — file SHRANK by {abs(delta)} lines"
            meta += f"\n{warn}"

        diff_text = "".join(difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=context_lines,
        ))
        if not diff_text.strip():
            diff_text = (
                "  (no textual change — action reported success "
                "but content is identical)"
            )
        elif len(diff_text) > max_chars_per_file:
            diff_text = (
                diff_text[:max_chars_per_file]
                + f"\n... [diff truncated at {max_chars_per_file} chars]"
            )

        parts.append(header + "\n" + meta + "\n\n" + diff_text)

    return "\n\n".join(parts)


# ══════════════════════════════════════════════════════════════════════
# verify_diff tool — bundled here so no separate verify_tools.py is
# needed yet. When the folder grows, this moves to police/verify_tools.py.
# ══════════════════════════════════════════════════════════════════════
class _Tool:
    def __init__(self, name: str, description: str, func):
        self.name = name
        self.description = description
        self.func = func

    def run(self, **kwargs):
        return self.func(**kwargs)


def _current_agent() -> Optional[str]:
    """Read the calling agent from messenger's thread-local context."""
    try:
        from orchestration import messenger
        name, _ = messenger._get_context()
        return name
    except Exception:
        return None


def _verify_diff(path: Optional[str] = None) -> str:
    """
    Show the diffs of files you've edited this turn but not yet
    reviewed. Clears the pending-edits state so SEND_REPLY is allowed.

    Review the output before sending your report. If a change is
    NOT part of your task — a deleted section, a reformat, a
    partially-rewritten block — fix it first, then call this again.
    """
    agent_name = _current_agent()
    if not agent_name:
        return "verify_diff: no active agent context."

    if not has_pending(agent_name):
        return "(no edits pending verification)"

    body = render_diffs(agent_name, path_filter=path)
    mark_verified(agent_name)

    logger.info(f"[{agent_name}] verify_diff reviewed (path={path or 'all'})")

    return (
        "DIFF REVIEW — your edits this turn:\n\n"
        f"{body}\n\n"
        "─" * 50 + "\n"
        "Confirm every line above is part of your task. If any change "
        "was NOT asked for — a deleted section, a reformat, an unrelated "
        "edit — fix it now with file_manager, then call verify_diff "
        "again. Otherwise proceed with SEND_REPLY."
    )


verify_diff_tool = _Tool(
    name="verify_diff",
    description=(
        "Show unified diffs of every file you have edited this turn. "
        "Clears the pending-edits gate so SEND_REPLY becomes available. "
        "REQUIRED before SEND_REPLY if you made any write/patch/append "
        "this turn. Read the diffs carefully — if any change is not "
        "part of your task, fix it and call this again."
    ),
    func=_verify_diff,
)

EDIT_JOURNAL_TOOLS = [verify_diff_tool]

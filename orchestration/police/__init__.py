# orchestration/police/__init__.py
"""
The oversight layer.

Every guard system that enforces invariants on the agents lives here.

Currently:

  edit_journal   — per-turn record of every file a worker edited
                   via file_manager. Powers the verify-before-report
                   gate in agent_loop, and bundles the verify_diff
                   tool that clears the pending-edits flag.

Adding a new guard
──────────────────
1. Put the enforcement logic in its own module inside this folder.
2. Export any public symbols from this __init__ so callers use
   `from orchestration.police import X` rather than reaching into
   the submodule.
3. Wire the guard into the agent turn in agent_loop.py.

Design rules
────────────
• Deterministic. No LLM in the guard path. Guards enforce; they do
  not judge.
• Fail open. If a guard raises, the action proceeds. A broken guard
  must not silence the system.
• Bounded. Every guard has a cooldown or a size cap. Guards must
  never themselves become a resource sink.
"""

from orchestration.police import edit_journal
from orchestration.police.edit_journal import (
    EDIT_JOURNAL_TOOLS,
    verify_diff_tool,
    begin_turn,
    record,
    has_pending,
    pending_paths,
    mark_verified,
    render_diffs,
)


__all__ = [
    "edit_journal",
    "EDIT_JOURNAL_TOOLS",
    "verify_diff_tool",
    "begin_turn",
    "record",
    "has_pending",
    "pending_paths",
    "mark_verified",
    "render_diffs",
]

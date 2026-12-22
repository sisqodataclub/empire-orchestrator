# orchestration/session_summary.py
"""
Cumulative session summary — the CEO's long-term working memory.

Sits alongside the 12-message inbox window and the conversation graph.
Covers turns that have aged out of both. Updated by a background
summariser call after every completed turn.

Design
──────
- CUMULATIVE. Facts and decisions accumulate. Only contradiction
  replaces. The 20-message window is the summariser's INPUT, not a
  replacement for the summary.

- TASK WORKING SET. While a task is active, its Attempts, Findings,
  and Dead Ends are preserved verbatim. This is what stops the CEO
  from re-trying approaches already tried in a 30-turn bug hunt.

- ONE-PASS COMPRESSION. When a task ends, the entire Active Task
  section collapses to a single bullet in the next output. No
  two-phase commit — the summariser does not remember promises made
  in previous cycles.

- ATTEMPTS ARE PROTECTED. If the summary would exceed
  MAX_SUMMARY_CHARS, compression happens in a fixed order that never
  drops attempts while the task is live.

- NO SILENT TASK CLOSURE. A task is only closed on explicit signals
  (user says done, user changes subject, next_step executed). Silence
  is not abandonment — tasks taking 40 turns are the reason this
  exists.

Read path (every CEO turn):
    render_for_prompt(agent_name) → markdown string, or ""

Write path (after every turn, background thread):
    maybe_update(agent_name) → fires the summariser if enough new
    messages have accumulated.

Storage:
    <org_workspace>/ai_civilization/agents/<name>/session_summary.md
    <org_workspace>/ai_civilization/agents/<name>/session_summary_meta.json
"""
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# ── Tunables ─────────────────────────────────────────────────────────
WINDOW_MESSAGES = 20          # how many recent messages feed the summariser
MIN_NEW_SINCE_UPDATE = 6      # don't fire below this many new messages
MAX_SUMMARY_CHARS = 6000      # soft cap — attempts can override
SUMMARY_HEADER = "# Session Summary"

# Where the summariser's LLM comes from. Defaults to the deepseek key
# the rest of the system uses. Change to a cheaper model if you like.
_SUMMARISER_API_KEY_ENV = "deepseek"

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(agent_name: str) -> threading.Lock:
    with _locks_guard:
        if agent_name not in _locks:
            _locks[agent_name] = threading.Lock()
        return _locks[agent_name]


# ── Paths ────────────────────────────────────────────────────────────
def _agent_dir(agent_name: str) -> Path:
    d = Path.cwd() / "ai_civilization" / "agents" / agent_name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _summary_path(agent_name: str) -> Path:
    return _agent_dir(agent_name) / "session_summary.md"


def _meta_path(agent_name: str) -> Path:
    return _agent_dir(agent_name) / "session_summary_meta.json"


def _archive_dir(agent_name: str) -> Path:
    d = _agent_dir(agent_name) / "session_summary_archive"
    d.mkdir(parents=True, exist_ok=True)
    return d

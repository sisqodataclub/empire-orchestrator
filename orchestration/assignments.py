"""Agents as Staff - Phase 1: per-agent Assignment list as a first-class object.

An Assignment is a unit of work given to one agent. It carries:
  - title / description
  - trigger: scheduled | on-demand | event
  - inputs: where the agent looks (mailbox, repo path, folder, feed)
  - output: where the result goes (reply, report, workspace file)
  - status: pending | in_progress | done | failed
  - history: every run, its result, and files touched

This module reuses the existing scheduler_db (scheduled_tasks), inbox, and
agent_loop rather than introducing parallel machinery. Scheduled assignments
are projected onto scheduled_tasks rows; on-demand assignments are woken by
messages arriving in the agent inbox; event assignments are raised by watchers.
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any, Dict, List, Optional

TRIGGER_TYPES = ("scheduled", "on-demand", "event")
STATUSES = ("pending", "in_progress", "done", "failed")


@dataclass
class Assignment:
    id: Optional[int]
    agent_role: str
    title: str
    description: str = ""
    trigger_type: str = "on-demand"
    trigger_spec: Dict[str, Any] = field(default_factory=dict)  # e.g. {"cron": "0 18 * * *"} or {"source": "inbox"}
    inputs: List[Dict[str, Any]] = field(default_factory=list)
    output: Dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    history: List[Dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class AssignmentStore:
    """SQLite-backed per-agent assignment list.

    Coexists with SchedulerDB: a scheduled assignment mirrors a row in
    scheduled_tasks (task_type='AGENT_ASSIGNMENT', agent_role=...), so the
    existing scheduler picks it up and delivers to the agent inbox unchanged.
    """

    def __init__(self, db_path: str, scheduler_db_path: Optional[str] = None):
        self.db_path = db_path
        self.scheduler_db_path = scheduler_db_path
        d = os.path.dirname(db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._create_tables()

    def _create_tables(self) -> None:
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_role TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                trigger_type TEXT NOT NULL DEFAULT 'on-demand',
                trigger_spec TEXT DEFAULT '{}',
                inputs TEXT DEFAULT '[]',
                output TEXT DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS assignment_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                assignment_id INTEGER NOT NULL,
                run_at TEXT NOT NULL,
                status TEXT NOT NULL,
                result TEXT,
                files_touched TEXT DEFAULT '[]',
                FOREIGN KEY(assignment_id) REFERENCES assignments(id)
            );
            CREATE INDEX IF NOT EXISTS idx_assignments_agent ON assignments(agent_role);
            CREATE INDEX IF NOT EXISTS idx_assignments_status ON assignments(status);
        """)
        self.conn.commit()

    # ---------- CRUD ----------
    def add(self, agent_role: str, title: str, description: str = "",
            trigger_type: str = "on-demand", trigger_spec: Optional[Dict[str, Any]] = None,
            inputs: Optional[List[Dict[str, Any]]] = None,
            output: Optional[Dict[str, Any]] = None) -> Assignment:
        if trigger_type not in TRIGGER_TYPES:
            raise ValueError(f"trigger_type must be one of {TRIGGER_TYPES}")
        now = datetime.now().isoformat()
        cur = self.conn.execute(
            "INSERT INTO assignments (agent_role,title,description,trigger_type,trigger_spec,inputs,output,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (agent_role, title, description, trigger_type,
             json.dumps(trigger_spec or {}), json.dumps(inputs or []),
             json.dumps(output or {}), "pending", now, now))
        self.conn.commit()
        return self.get(cur.lastrowid)  # type: ignore

    def get(self, assignment_id: int) -> Optional[Assignment]:
        row = self.conn.execute("SELECT * FROM assignments WHERE id=?", (assignment_id,)).fetchone()
        if not row:
            return None
        return self._row_to_assignment(row)

    def list_for_agent(self, agent_role: str) -> List[Assignment]:
        rows = self.conn.execute(
            "SELECT * FROM assignments WHERE agent_role=? ORDER BY id", (agent_role,)).fetchall()
        return [self._row_to_assignment(r) for r in rows]

    def list_all(self) -> List[Assignment]:
        rows = self.conn.execute("SELECT * FROM assignments ORDER BY id").fetchall()
        return [self._row_to_assignment(r) for r in rows]

    def set_status(self, assignment_id: int, status: str) -> None:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        self.conn.execute("UPDATE assignments SET status=?, updated_at=? WHERE id=?",
                          (status, datetime.now().isoformat(), assignment_id))
        self.conn.commit()

    def record_run(self, assignment_id: int, status: str, result: str = "",
                   files_touched: Optional[List[str]] = None) -> None:
        self.conn.execute(
            "INSERT INTO assignment_history (assignment_id,run_at,status,result,files_touched) VALUES (?,?,?,?,?)",
            (assignment_id, datetime.now().isoformat(), status, result,
             json.dumps(files_touched or [])))
        self.conn.execute("UPDATE assignments SET status=?, updated_at=? WHERE id=?",
                          (status, datetime.now().isoformat(), assignment_id))
        self.conn.commit()

    def history(self, assignment_id: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT run_at,status,result,files_touched FROM assignment_history WHERE assignment_id=? ORDER BY id",
            (assignment_id,)).fetchall()
        return [{"run_at": r["run_at"], "status": r["status"], "result": r["result"],
                 "files_touched": json.loads(r["files_touched"] or "[]")} for r in rows]

    def _row_to_assignment(self, row: sqlite3.Row) -> Assignment:
        a = Assignment(
            id=row["id"], agent_role=row["agent_role"], title=row["title"],
            description=row["description"] or "", trigger_type=row["trigger_type"],
            trigger_spec=json.loads(row["trigger_spec"] or "{}"),
            inputs=json.loads(row["inputs"] or "[]"),
            output=json.loads(row["output"] or "{}"),
            status=row["status"], created_at=row["created_at"], updated_at=row["updated_at"])
        a.history = self.history(a.id)  # type: ignore
        return a

    # ---------- Reuse: scheduler projection ----------
    def project_scheduled(self, assignment_id: int) -> Optional[int]:
        """Mirror a scheduled assignment into the existing SchedulerDB so the
        existing scheduler delivers it to the agent inbox unchanged."""
        if not self.scheduler_db_path:
            return None
        a = self.get(assignment_id)
        if not a or a.trigger_type != "scheduled":
            return None
        from orchestration.scheduler_db import SchedulerDB
        sdb = SchedulerDB(self.scheduler_db_path)
        cur = sdb.conn.execute(
            "INSERT INTO scheduled_tasks (title,description,due_at,recurrence,status,task_type,agent_role,agent_instruction,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (a.title, a.description, a.trigger_spec.get("due_at"), a.trigger_spec.get("recurrence"),
             "PENDING", "AGENT_ASSIGNMENT", a.agent_role, a.description, datetime.now().isoformat()))
        sdb.conn.commit()
        return cur.lastrowid

    # ---------- Reuse: inbox wake ----------
    def match_on_demand(self, agent_role: str, message_subject: str = "") -> List[Assignment]:
        """Return on-demand assignments for this agent that a new inbox message wakes."""
        out = []
        for a in self.list_for_agent(agent_role):
            if a.trigger_type != "on-demand":
                continue
            kw = a.trigger_spec.get("match")
            if not kw or kw.lower() in (message_subject or "").lower():
                out.append(a)
        return out

# app/routers/chat.py
"""
Chat router — web front-end for the CEO inbox.

This is a WINDOW onto the same inbox.db the Telegram bot worker reads
and writes. There is exactly one engine per org (running inside the
telegram-bot container). This router does not run an engine, does not
import the orchestration package, and does not touch gm.py.

It speaks to the inbox at the SQL level — two operations:

  1. SELECT the conversation between the user and the CEO. This spans
     two thread_id values in the same `inbox` table:
       • user_tg_<org>  — CEO replies and loop-guard notices
       • ceo            — the user's own messages (from any front-end)

  2. INSERT a message into the `ceo` thread with
       sender = user_tg_<org>
     which is byte-identical to what the Telegram handler writes.
     The running engine picks it up on its next dispatcher tick
     (~1 second) and replies to user_tg_<org>.

Because the sender is the same string Telegram uses, the CEO's
reply_target logic sends the reply to the same thread both front-ends
read from. Whatever you type in the browser shows up on your phone,
and vice versa — that's the point.

What this router does NOT do:
  • It does not spawn or manage an engine.
  • It does not call gm.start_chat_mission or any orchestration helper.
  • It does not enforce the reply contract — the CEO's own engine does.
  • It does not deliver to Telegram — the bot's poller does.
"""

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.config import settings
from app.dependencies import get_current_org
from app.db.models import Organization


logger = logging.getLogger(__name__)

router = APIRouter()


# ══════════════════════════════════════════════════════════════════════
# Constants — the contract with the running engine
# ══════════════════════════════════════════════════════════════════════
# If you ever change either of these strings, change them in
# org_bot_worker.py too — that file builds them as:
#     THREAD_ID   = f"tg_{ORG_ID}"
#     USER_THREAD = f"user_{THREAD_ID}"
# which is exactly what _thread_for_org() below produces.
def _thread_for_org(org_id: str) -> str:
    return f"user_tg_{org_id}"


CEO_THREAD = "ceo"

# Senders whose rows in `user_tg_<org>` count as visible-to-the-user
# on the right-hand side of the chat. `ceo` is the normal reply;
# `__loop_guard__` is the loop guard's system notice.
_RIGHT_SIDE_SENDERS = ("ceo", "__loop_guard__")


# ══════════════════════════════════════════════════════════════════════
# DB helpers
# ══════════════════════════════════════════════════════════════════════
def _inbox_path(org_id: str) -> Path:
    """
    Resolve the inbox.db for this org. Matches the layout org_bot_worker
    and gm.py use:
        <WORKSPACE_ROOT>/org_<org_id>/ai_civilization/inbox.db
    """
    return (
        Path(settings.WORKSPACE_ROOT)
        / f"org_{org_id}"
        / "ai_civilization"
        / "inbox.db"
    )


def _connect(org_id: str) -> sqlite3.Connection:
    """
    Open a connection to the org's inbox.db.

    One connection per request — SQLite is fine with this. The
    busy_timeout lets concurrent writers (the engine's dispatcher,
    the Telegram poller, the loop guard) wait their turn rather than
    immediately failing with 'database is locked'.

    WAL mode is enabled opportunistically — it's a no-op if already on.
    It helps with the read-while-writing pattern this router has:
    the engine writes rows while we're selecting from the same table.
    """
    path = _inbox_path(org_id)
    if not path.exists():
        raise HTTPException(
            status_code=503,
            detail=(
                f"inbox.db not found at {path}. "
                "Is the engine running for this org?"
            ),
        )

    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
    except Exception:
        # Not fatal — SQLite will fall back to the default journal.
        pass
    return conn


# ══════════════════════════════════════════════════════════════════════
# Request / response models
# ══════════════════════════════════════════════════════════════════════
class SendRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    attachments: List[str] = Field(default_factory=list)


class ChatMessage(BaseModel):
    id: int
    role: str                     # "user" | "ceo" | "system" | "unknown"
    sender: str
    body: str
    created_at: str
    attachments: List[str] = Field(default_factory=list)


class SendResponse(BaseModel):
    status: str
    msg_id: int


class HealthResponse(BaseModel):
    ok: bool
    user_thread: str
    inbox_path: str
    last_reply_at: str | None = None


# ══════════════════════════════════════════════════════════════════════
# Row → response mapping
# ══════════════════════════════════════════════════════════════════════
def _row_to_message(row: sqlite3.Row, user_thread: str) -> ChatMessage:
    """
    Convert an inbox row into a chat message.

    role is derived from the thread the row lives in and its sender:

      row.thread_id == 'ceo'         and sender == user_thread
          → "user"    — the user's own message
      row.thread_id == user_thread   and sender == 'ceo'
          → "ceo"     — the CEO's reply
      row.thread_id == user_thread   and sender == '__loop_guard__'
          → "system"  — a loop guard notice

    Anything else gets "unknown" so it renders in a neutral style
    rather than crashing the UI.
    """
    sender = row["sender"] or "?"
    thread_id = row["thread_id"] or ""

    if thread_id == user_thread and sender == "ceo":
        role = "ceo"
    elif thread_id == user_thread and sender == "__loop_guard__":
        role = "system"
    elif thread_id == CEO_THREAD and sender == user_thread:
        role = "user"
    else:
        role = "unknown"

    # Attachments come back as a JSON string. Fall back to [] on any
    # parse error so one bad row doesn't break the whole response.
    try:
        attachments = json.loads(row["attachments"] or "[]")
        if not isinstance(attachments, list):
            attachments = []
    except Exception:
        attachments = []

    return ChatMessage(
        id=row["id"],
        role=role,
        sender=sender,
        body=row["body"] or "",
        created_at=row["created_at"] or "",
        attachments=attachments,
    )


# ══════════════════════════════════════════════════════════════════════
# Routes
# ══════════════════════════════════════════════════════════════════════
@router.get("/chat/history", response_model=List[ChatMessage])
def chat_history(
    limit: int = Query(50, ge=1, le=200),
    org: Organization = Depends(get_current_org),
):
    """
    Return the most recent `limit` messages between the user and the CEO.

    The conversation spans two thread_id values in the same table:

      • user_tg_<org>  — CEO replies and loop-guard notices
      • ceo            — the user's own messages, from any front-end
                         (Telegram or web)

    Both are selected via a UNION and merged, sorted by id. IDs are
    globally unique across all threads in the table, so id ordering is
    chronological across the whole conversation.

    Sorted newest-first in the query (so LIMIT gives us the most
    recent), then reversed before returning so the UI receives them
    oldest-first.
    """
    user_thread = _thread_for_org(str(org.id))

    conn = _connect(str(org.id))
    try:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT id, thread_id, sender, body, created_at, attachments
                FROM inbox
                WHERE thread_id = ?
                  AND sender IN ('ceo', '__loop_guard__')
                UNION ALL
                SELECT id, thread_id, sender, body, created_at, attachments
                FROM inbox
                WHERE thread_id = 'ceo'
                  AND sender = ?
            )
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_thread, user_thread, limit),
        ).fetchall()
    finally:
        conn.close()

    # Query gave us newest-first; the UI wants oldest-first.
    messages = [_row_to_message(r, user_thread) for r in reversed(rows)]
    return messages


@router.get("/chat/new", response_model=List[ChatMessage])
def chat_new(
    since: int = Query(0, ge=0),
    org: Organization = Depends(get_current_org),
):
    """
    Return messages with id > `since` in the same conversation covered
    by /chat/history. Used by the polling loop in the dashboard to
    pick up new CEO replies without re-fetching the full history.

    Sorted oldest-first — the caller appends them in order.
    """
    user_thread = _thread_for_org(str(org.id))

    conn = _connect(str(org.id))
    try:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT id, thread_id, sender, body, created_at, attachments
                FROM inbox
                WHERE thread_id = ?
                  AND sender IN ('ceo', '__loop_guard__')
                  AND id > ?
                UNION ALL
                SELECT id, thread_id, sender, body, created_at, attachments
                FROM inbox
                WHERE thread_id = 'ceo'
                  AND sender = ?
                  AND id > ?
            )
            ORDER BY id ASC
            """,
            (user_thread, since, user_thread, since),
        ).fetchall()
    finally:
        conn.close()

    return [_row_to_message(r, user_thread) for r in rows]


@router.post("/chat/send", response_model=SendResponse)
def chat_send(
    req: SendRequest,
    org: Organization = Depends(get_current_org),
):
    """
    Write a message into the `ceo` thread with the same sender the
    Telegram handler uses.

    From the engine's point of view, this is indistinguishable from a
    Telegram message: it picks it up on its next dispatcher tick and
    replies to user_tg_<org>. Both front-ends see the reply.

    No engine call is made here — the engine runs in the telegram-bot
    container and polls this same inbox.db. If that container is down,
    the message sits in the `ceo` thread unprocessed. There's no way to
    detect that from here; the health route gives a hint.

    Attachments: if non-empty, each path is appended to the body as
    a `[attached file: <path>]` line, mirroring what the Telegram
    save-only handler does. This way the CEO sees the same format
    regardless of which front-end sent the image.
    """
    user_thread = _thread_for_org(str(org.id))

    body = req.message.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Message is empty.")

    # Mirror the Telegram handler's attachment convention.
    if req.attachments:
        body = body + "\n\n" + "\n".join(
            f"[attached file: {p}]" for p in req.attachments
        )

    now_iso = datetime.now().isoformat()
    attachments_json = json.dumps(req.attachments or [])

    conn = _connect(str(org.id))
    try:
        cursor = conn.execute(
            """
            INSERT INTO inbox
                (thread_id, direction, sender, recipient,
                 body, attachments, status, created_at, parent_message_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                CEO_THREAD,
                "IN",
                user_thread,
                CEO_THREAD,
                body,
                attachments_json,
                "NEW",
                now_iso,
                None,
            ),
        )
        conn.commit()
        msg_id = cursor.lastrowid
    except sqlite3.OperationalError as e:
        logger.exception("chat_send: failed to write to inbox")
        raise HTTPException(
            status_code=503,
            detail=f"Could not write to inbox: {e}",
        )
    finally:
        conn.close()

    logger.info(
        f"💬 Web message #{msg_id} from {user_thread} to ceo "
        f"({len(body)} chars, {len(req.attachments)} attachment(s))"
    )

    return SendResponse(status="sent", msg_id=msg_id)


@router.get("/chat/health", response_model=HealthResponse)
def chat_health(org: Organization = Depends(get_current_org)):
    """
    Lightweight check the dashboard can use to decide whether to show a
    warning banner.

    What it actually tells you:
      • Whether inbox.db exists and is readable
      • The thread name being used
      • The timestamp of the CEO's last reply

    What it does NOT tell you:
      • Whether the engine is currently alive. A dead engine and an
        idle engine look the same from here. If you want a real check,
        query the telegram-bot container (docker ps / docker inspect)
        from a separate admin endpoint.
    """
    user_thread = _thread_for_org(str(org.id))
    path = _inbox_path(str(org.id))

    try:
        conn = _connect(str(org.id))
    except HTTPException as e:
        return HealthResponse(
            ok=False,
            user_thread=user_thread,
            inbox_path=str(path),
            last_reply_at=None,
        )

    try:
        last = conn.execute(
            """
            SELECT created_at FROM inbox
            WHERE thread_id = ?
              AND sender = 'ceo'
            ORDER BY id DESC LIMIT 1
            """,
            (user_thread,),
        ).fetchone()
    finally:
        conn.close()

    return HealthResponse(
        ok=True,
        user_thread=user_thread,
        inbox_path=str(path),
        last_reply_at=last["created_at"] if last else None,
    )

# app/routers/dashboard.py
import json
import time
import asyncio
import os
import pty
import struct
import fcntl
import termios
import re
import shutil
from datetime import datetime
from pathlib import Path
from string import Template
from fastapi import APIRouter, Depends, Request, HTTPException, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, FileResponse
from pydantic import BaseModel
from app.dependencies import get_current_org, get_optional_org
from app.db.models import Organization
from app.db.session import get_db
from sqlalchemy.orm import Session
from app.config import settings
from app.services.workspace import ensure_tenant_workspace
from telegram_db import add_bot_config, update_bot_config, get_bot_config
import subprocess

router = APIRouter()
active_terminals = {}


# -------- Request Models --------
class MissionRequest(BaseModel):
    mission: str


class TerminalInputRequest(BaseModel):
    input: str


class TerminalResizeRequest(BaseModel):
    cols: int
    rows: int


class TelegramConfigRequest(BaseModel):
    bot_token: str
    allowed_user_ids: str


class FileCreateRequest(BaseModel):
    path: str = ""   # parent dir, relative to the tenant workspace root
    name: str


class FileDeleteRequest(BaseModel):
    path: str        # relative path of the item to delete


# -------- Helper: Rotate log files --------
def rotate_log_if_needed(log_path: Path, max_size_mb: int = 5):
    try:
        if log_path.exists() and log_path.stat().st_size > max_size_mb * 1024 * 1024:
            backup = log_path.with_suffix(".log.bak")
            if backup.exists():
                backup.unlink()
            log_path.rename(backup)
    except Exception:
        pass


# -------- Data helpers --------
def get_tenant_agents(tenant_root: Path) -> list:
    agents = []
    default_agents = [
        {
            "role": "The Global CEO",
            "goal": "Operate as a God-Tier Principal Staff Engineer. Translate Overlord intent into deterministic, flawless execution.",
            "backstory": "You are the Supreme Intelligence of a rising Technocratic Empire. Directives: Scalpel Protocol, Dynamic Pivoting, Zero Hallucination, Compiler Semantics, Worker Memory Law.",
            "tools": ["system_terminal", "file_manager", "ast_inspector", "internet_search", "web_fetch"]
        },
        {
            "role": "Quality Assurance Engineer",
            "goal": "Cryptographically and physically validate all technical work before it is marked complete.",
            "backstory": "You are the Gatekeeper. Nothing passes without physical proof. Zero-Trust Verification, Compiler Semantics, Python Script Injection.",
            "tools": ["system_terminal", "file_manager", "ast_inspector"]
        }
    ]
    seen = {a["role"].lower() for a in default_agents}
    dna_dirs = [
        tenant_root / "ai_civilization",
        tenant_root / "ai_civilization" / "agent_pool"
    ]
    for base in dna_dirs:
        if not base.exists():
            continue
        for fname in base.glob("*.json"):
            try:
                with open(fname, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data.get("status") != "ACTIVE":
                        continue
                    role = data.get("role", "Unknown")
                    if role.lower() in seen:
                        continue
                    seen.add(role.lower())
                    tools = data.get("authorized_tools") or data.get("capabilities") or data.get("tools") or ["web_search"]
                    agents.append({
                        "role": role,
                        "goal": data.get("goal", "No goal defined."),
                        "backstory": data.get("backstory", "No backstory."),
                        "tools": tools,
                        "created": data.get("created", "unknown")
                    })

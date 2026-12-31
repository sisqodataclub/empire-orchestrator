# app/routers/dashboard.py
import json
import logging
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
from app.db.models import Organization, SessionCookie
from sqlalchemy.orm import Session
from app.db.session import get_db
from typing import Optional
from datetime import datetime
from app.config import settings
from app.services.workspace import ensure_tenant_workspace
from telegram_db import add_bot_config, update_bot_config, get_bot_config
import subprocess
from services import server_browser
from app.services.cookie_store import upsert_session_cookies, parse_cookie_expiry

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
            except Exception:
                continue
    return default_agents + agents


def get_tenant_missions(tenant_root: Path) -> list:
    missions = []
    log_dir = tenant_root / "ai_civilization" / "mission_logs"
    if not log_dir.exists():
        return missions
    for fname in log_dir.glob("*.json"):
        try:
            with open(fname, "r", encoding="utf-8") as f:
                data = json.load(f)
                mission_id = fname.stem.split("_")[-1]
                mission_text = "Unknown mission"
                status = "COMPLETED"
                if data and isinstance(data, list) and len(data) > 0:
                    first = data[0]
                    mission_text = first.get("instruction_text", "").split("\n")[0][:100]
                    last = data[-1] if data else {}
                    if "ASYNC-INTERRUPT" in last.get("step", "") and "completed" not in last.get("result", "").lower():
                        status = "RUNNING"
                timestamp = datetime.fromtimestamp(fname.stat().st_mtime).strftime("%H:%M")
                missions.append({
                    "id": mission_id,
                    "mission": mission_text,
                    "status": status,
                    "timestamp": timestamp
                })
        except Exception:
            continue
    missions.sort(key=lambda x: int(x["id"]) if x["id"].isdigit() else 0, reverse=True)
    return missions


def get_chroma_collections(tenant_root: Path) -> int:
    chroma_path = tenant_root / "ai_civilization" / "chroma_db"
    if not chroma_path.exists():
        return 0
    try:
        import chromadb
        client = chromadb.PersistentClient(path=str(chroma_path))
        return len(client.list_collections())
    except Exception:
        return 0


def get_manifest_content(tenant_root: Path) -> str:
    manifest_path = tenant_root / "domain_manifest.md"
    if manifest_path.exists():
        return manifest_path.read_text(encoding="utf-8")
    return "# Domain Manifest\n\nNo manifest found."


# -------- Core Engine Bootstrapper (opt-in, debug only) --------
def boot_engine(org_id: str) -> None:
    """
    Boot gm.py in a PTY for the debug terminal.

    WARNING: This spawns a SECOND engine on the same inbox.db. The
    primary engine runs in the telegram-bot container. Do NOT call
    this from page-load handlers — only from explicit user actions
    (Start Mission button) when you actually want the debug view.

    Single-engine contract: the dashboard chat (app/routers/chat.py)
    talks to the SAME inbox.db the Telegram bot worker polls, so both
    channels share one dispatcher loop and one message store. This
    function is never called on page load — only from the explicit
    debug-terminal endpoints below.
    """
    tenant_root = ensure_tenant_workspace(org_id)
    gm_path = Path(__file__).parent.parent.parent / "gm.py"

    old_scratch = tenant_root / "ai_civilization" / "scratch" / "mission_1"
    old_log = tenant_root / "ai_civilization" / "mission_logs" / "mission_1.json"
    old_plan = tenant_root / "ai_civilization" / "plan.md"

    if old_scratch.exists() or old_log.exists():
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        new_scratch = tenant_root / "ai_civilization" / "scratch" / f"mission_{timestamp}"
        if old_scratch.exists():
            shutil.move(str(old_scratch), str(new_scratch))
        else:
            new_scratch.mkdir(parents=True, exist_ok=True)
        if old_log.exists():
            new_log = tenant_root / "ai_civilization" / "mission_logs" / f"mission_{timestamp}.json"
            shutil.move(str(old_log), str(new_log))
        if old_plan.exists():
            shutil.move(str(old_plan), str(new_scratch / "plan.md"))

    if org_id in active_terminals:
        try:
            os.close(active_terminals[org_id]["master_fd"])
            active_terminals[org_id]["process"].terminate()
        except Exception:
            pass

    master_fd, slave_fd = pty.openpty()
    winsize = struct.pack("HHHH", 40, 120, 0, 0)
    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)

    env = os.environ.copy()
    env["FORCE_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    env["PYTHONWARNINGS"] = "ignore"

    process = subprocess.Popen(
        ["python", str(gm_path)],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        cwd=str(tenant_root),
        env=env
    )
    os.close(slave_fd)

    active_terminals[org_id] = {
        "master_fd": master_fd,
        "process": process,
        "view_sent": False,
        "task_id": None
    }


# -------- Dashboard endpoint --------
@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, org: Organization = Depends(get_optional_org)):
    if not org:
        return RedirectResponse(url="/login", status_code=302)

    # NOTE: the engine for this org is provided by the telegram-bot
    # container, which polls the same inbox.db the chat router writes to.
    # We deliberately do NOT boot a second engine here. If you need the
    # debug terminal, it starts on demand when you click "Start Mission"
    # below — that endpoint calls boot_engine() itself.

    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    if not tenant_root.exists():
        agents = get_tenant_agents(tenant_root)
        missions = []
        dna_files = 0
        collections = 0
        manifest_content = "# No manifest yet."
    else:
        agents = get_tenant_agents(tenant_root)
        missions = get_tenant_missions(tenant_root)
        dna_files = len(list((tenant_root / "ai_civilization").glob("*.json"))) + len(list((tenant_root / "ai_civilization" / "agent_pool").glob("*.json")))
        collections = get_chroma_collections(tenant_root)
        manifest_content = get_manifest_content(tenant_root)

    agent_rows = ""
    for a in agents:
        tools = " ".join([f'<span class="tool-tag">{t}</span>' for t in a["tools"][:5]])
        if len(a["tools"]) > 5:
            tools += f' <span class="tool-tag">+{len(a["tools"])-5}</span>'
        agent_rows += f"""
        <tr class="clickable" data-role="{a['role']}">
            <td><strong>{a["role"]}</strong></td>
            <td>{a["goal"][:80] + ("…" if len(a["goal"]) > 80 else "")}</td>
            <td><span class="backstory-preview" title="{a["backstory"]}">{a["backstory"][:80] + ("…" if len(a["backstory"]) > 80 else "")}</span></td>
            <td><div class="tools-list">{tools}</div></td>
        </tr>
        """

    mission_rows = ""
    for m in missions[-10:][::-1]:
        mission_rows += f"""
        <tr>
            <td><strong><a href="#" onclick="showMissionLog('{m['id']}'); return false;">#{m['id']}</a></strong></td>
            <td>{m["mission"][:80] + ("…" if len(m["mission"]) > 80 else "")}</td>
            <td><span class="status-badge status-{m["status"].lower()}">{m["status"]}</span></td>
            <td>{m["timestamp"]}</td>
            <td>
                <button class="btn btn-secondary btn-sm" onclick="showArtifacts('{m['id']}')">📁 Files</button>
                <button class="btn btn-danger btn-sm" onclick="resetMission('{m['id']}')">🔄 Reset</button>
            </td>
        </tr>
        """
    if not mission_rows:
        mission_rows = '<tr><td colspan="5" style="text-align:center; color:#8b949e;">No missions yet</td></tr>'

    html = HTML_TEMPLATE.safe_substitute(
        org_name=org.name,
        ceo_name=(getattr(org, "ceo_name", None) or getattr(settings, "CEO_NAME", "")),
        agent_name=(getattr(org, "ceo_name", None) or getattr(settings, "CEO_NAME", "")),
        now=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        agents_count=len(agents),
        missions_count=len(missions),
        lessons=0,
        docs=0,
        agent_dna_files=dna_files,
        collections=collections,
        agent_rows=agent_rows,
        mission_rows=mission_rows,
        manifest_content=manifest_content
    )
    return HTMLResponse(html)


# -------- Rename Agent (CEO name) --------
class RenameAgentRequest(BaseModel):
    name: str


@router.post("/rename_agent")
async def rename_agent(req: RenameAgentRequest, org: Organization = Depends(get_current_org)):
    """Persist the editable Agent Name (CEO_NAME) for the dashboard header."""
    new_name = (req.name or "").strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="Agent name cannot be empty")
    try:
        org.ceo_name = new_name
        from app.db.session import SessionLocal
        _s = SessionLocal()
        try:
            _s.merge(org)
            _s.commit()
        finally:
            _s.close()
    except Exception as exc:
        logging.getLogger(__name__).exception("Failed to persist ceo_name for org %s", getattr(org, "id", "?"))
        raise HTTPException(status_code=500, detail=f"Failed to save agent name: {exc}")
    return {"status": "ok", "ceo_name": new_name}


# -------- PTY Endpoints (debug terminal — opt-in) --------
@router.post("/start_mission")
async def start_mission_api(
    req: MissionRequest,
    org: Organization = Depends(get_current_org),
):
    org_id = str(org.id)

    if org_id not in active_terminals or active_terminals[org_id]["process"].poll() is not None:
        boot_engine(org_id)
        time.sleep(0.5)

    master_fd = active_terminals[org_id]["master_fd"]
    active_terminals[org_id]["view_sent"] = False
    clean_mission = req.mission.replace('\n', ' ')
    os.write(master_fd, f"{clean_mission}\n".encode("utf-8"))
    return {"status": "started", "organization": org.name}


@router.get("/stream_terminal")
async def stream_terminal(request: Request, org: Organization = Depends(get_current_org)):
    org_id = str(org.id)

    # Read-only view of an already-started debug terminal. Do NOT boot a
    # second engine here: the dashboard must never start a gm.py engine
    # implicitly, or it would race the Telegram-bot engine on inbox.db
    # and produce duplicate replies. The debug terminal is started only
    # by an explicit POST /start_mission.
    if org_id not in active_terminals or active_terminals[org_id]["process"].poll() is not None:
        raise HTTPException(
            status_code=409,
            detail="No debug terminal running. Click 'Start Debug Terminal' to start one.",
        )

    async def event_generator():
        while org_id not in active_terminals:
            await asyncio.sleep(0.1)

        term_info = active_terminals[org_id]
        master_fd = term_info["master_fd"]
        process = term_info["process"]

        loop = asyncio.get_running_loop()
        buffer = ""

        skip_patterns = [
            "HTTP Request:", "INFO     HTTP", "WARNING  Warning:", "ERROR    ",
            "Loading SentenceTransformer", "Loading weights:", "model.safetensors",
            "config_sentence_transformers", "README.md", "modules.json", "vocab.txt",
            "tokenizer", "special_tokens", "1_Pooling", "adapter_config",
            "preprocessor_config", "video_preprocessor_config", "added_tokens",
            "chat_template", "agent-harnesses", "Batches:", "100%", "it/s",
            "Device provided", "Use pytorch device", "Materializing param",
            "BertModel LOAD REPORT", "UNEXPECTED", "telemetry", "capture()"
        ]

        while process.poll() is None:
            try:
                data = await loop.run_in_executor(None, os.read, master_fd, 1024)
                if data:
                    decoded = data.decode("utf-8", errors="ignore")
                    lines = decoded.splitlines(keepends=True)
                    filtered_lines = [line for line in lines if not any(p in line for p in skip_patterns)]
                    filtered_decoded = "".join(filtered_lines)

                    if not filtered_decoded:
                        continue

                    payload = json.dumps({'log': filtered_decoded})
                    yield f"data: {payload}\n\n"

                    if not term_info.get("view_sent"):
                        buffer += filtered_decoded
                        match = re.search(r"(?:Task ID:|mission_|#)(\d+)", buffer)
                        if match:
                            tid = match.group(1)
                            term_info["task_id"] = tid
                            time.sleep(0.3)
                            os.write(master_fd, f"view {tid}\n".encode())
                            term_info["view_sent"] = True
                            buffer = ""
            except OSError:
                break
            await asyncio.sleep(0.05)

        msg = json.dumps({'log': '\r\n[Engine Terminated. Refresh page to reboot.]\r\n'})
        yield f"data: {msg}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/terminal_input")
async def terminal_input(req: TerminalInputRequest, org: Organization = Depends(get_current_org)):
    if str(org.id) not in active_terminals:
        raise HTTPException(status_code=404, detail="No active terminal session.")
    master_fd = active_terminals[str(org.id)]["master_fd"]
    try:
        os.write(master_fd, req.input.encode("utf-8"))
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/terminal_resize")
async def terminal_resize(req: TerminalResizeRequest, org: Organization = Depends(get_current_org)):
    if str(org.id) not in active_terminals:
        raise HTTPException(status_code=404, detail="No active terminal session.")
    master_fd = active_terminals[str(org.id)]["master_fd"]
    try:
        winsize = struct.pack("HHHH", req.rows, req.cols, 0, 0)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/stop_mission")
async def stop_mission(org: Organization = Depends(get_current_org)):
    org_id = str(org.id)
    if org_id in active_terminals:
        try:
            process = active_terminals[org_id]["process"]
            process.terminate()
            process.wait(timeout=2)
            os.close(active_terminals[org_id]["master_fd"])
        except Exception:
            pass
        del active_terminals[org_id]
        return {"status": "stopped"}
    return {"status": "no_active_session"}


@router.post("/update_manifest")
async def update_manifest(request: Request, org: Organization = Depends(get_current_org)):
    data = await request.json()
    new_content = data.get("manifest", "")
    tenant_root = ensure_tenant_workspace(str(org.id))
    manifest_path = tenant_root / "domain_manifest.md"
    manifest_path.write_text(new_content, encoding="utf-8")
    return {"status": "updated"}


# -------- Telegram Configuration Endpoints --------
@router.get("/telegram/config")
async def get_telegram_config(org: Organization = Depends(get_current_org)):
    config = get_bot_config(str(org.id))
    if not config:
        return {"bot_token": "", "allowed_user_ids": ""}
    return {
        "bot_token": config["bot_token"],
        "allowed_user_ids": config["allowed_user_ids"]
    }


@router.post("/telegram/config")
async def save_telegram_config(
    req: TelegramConfigRequest,
    org: Organization = Depends(get_current_org)
):
    existing = get_bot_config(str(org.id))
    if existing:
        updated = update_bot_config(
            str(org.id),
            bot_token=req.bot_token,
            allowed_user_ids=req.allowed_user_ids,
            api_key=org.api_key
        )
        if not updated:
            raise HTTPException(status_code=500, detail="Failed to update config")
    else:
        add_bot_config(
            str(org.id),
            req.bot_token,
            req.allowed_user_ids,
            org.api_key
        )
    return {"status": "saved"}


# -------- Mission Management Endpoints --------
@router.get("/mission/{task_id}/logs")
async def get_mission_logs(task_id: str, org: Organization = Depends(get_current_org)):
    tenant_root = ensure_tenant_workspace(str(org.id))
    log_path = tenant_root / "ai_civilization" / "mission_logs" / f"mission_{task_id}.json"
    if not log_path.exists():
        raise HTTPException(status_code=404, detail="Mission log not found")
    with open(log_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data


@router.get("/mission/{task_id}/artifacts")
async def list_artifacts(task_id: str, org: Organization = Depends(get_current_org)):
    tenant_root = ensure_tenant_workspace(str(org.id))
    scratch_dir = tenant_root / "ai_civilization" / "scratch" / f"mission_{task_id}"
    if not scratch_dir.exists():
        raise HTTPException(status_code=404, detail="Mission scratch directory not found")
    files = []
    for f in scratch_dir.rglob("*"):
        if f.is_file():
            rel_path = str(f.relative_to(scratch_dir))
            files.append({
                "name": f.name,
                "path": rel_path,
                "size": f.stat().st_size,
                "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat()
            })
    return {"files": files}


@router.get("/mission/{task_id}/artifacts/{file_path:path}")
async def download_artifact(task_id: str, file_path: str, org: Organization = Depends(get_current_org)):
    tenant_root = ensure_tenant_workspace(str(org.id))
    scratch_dir = tenant_root / "ai_civilization" / "scratch" / f"mission_{task_id}"
    file_full_path = (scratch_dir / file_path).resolve()
    if not str(file_full_path).startswith(str(scratch_dir.resolve())) or not file_full_path.exists():
        raise HTTPException(status_code=404, detail="Artifact file not found")
    return FileResponse(path=str(file_full_path))


@router.post("/mission/{task_id}/reset")
async def reset_mission(task_id: str, org: Organization = Depends(get_current_org)):
    tenant_root = ensure_tenant_workspace(str(org.id))
    scratch_dir = tenant_root / "ai_civilization" / "scratch" / f"mission_{task_id}"
    log_path = tenant_root / "ai_civilization" / "mission_logs" / f"mission_{task_id}.json"
    plan_path = tenant_root / "ai_civilization" / "plan.md"
    if scratch_dir.exists():
        shutil.rmtree(scratch_dir)
    if log_path.exists():
        os.remove(log_path)
    if plan_path.exists():
        os.remove(plan_path)
    return {"status": "reset"}


# ══════════════════════════════════════════════════════════════════════
# Workspace File Manager
#
# All operations are constrained to <WORKSPACE_ROOT>/org_<id>. Every
# user-supplied path goes through _safe_resolve(), which resolves the
# final path (following symlinks) and rejects anything that lands
# outside the workspace root. There is no way to reach the repo root,
# /etc, or another tenant's workspace through these endpoints.
# ══════════════════════════════════════════════════════════════════════

def _safe_resolve(tenant_root: Path, rel_path: str) -> Path:
    """
    Resolve a user-supplied relative path inside tenant_root.
    Raises HTTPException(400) if the path escapes the workspace.
    """
    root = tenant_root.resolve()
    rel = (rel_path or "").replace("\\", "/").lstrip("/")
    candidate = (root / rel).resolve()
    if candidate != root and root not in candidate.parents:
        raise HTTPException(status_code=400, detail="Path escapes workspace")
    return candidate


def _validate_entry_name(name: str) -> str:
    """Reject names that would let a single create call escape the folder."""
    clean = (name or "").strip()
    if not clean or clean in (".", "..") or "/" in clean or "\\" in clean:
        raise HTTPException(status_code=400, detail="Invalid name")
    if "\x00" in clean:
        raise HTTPException(status_code=400, detail="Invalid name")
    return clean


@router.get("/files/list")
async def files_list(path: str = "", org: Organization = Depends(get_current_org)):
    """List the contents of a directory inside the tenant workspace."""
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    tenant_root.mkdir(parents=True, exist_ok=True)

    target = _safe_resolve(tenant_root, path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Path not found")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail="Not a directory")

    entries = []
    try:
        for child in sorted(
            target.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        ):
            try:
                st = child.stat()
                entries.append({
                    "name": child.name,
                    "type": "dir" if child.is_dir() else "file",
                    "size": 0 if child.is_dir() else st.st_size,
                    "modified": datetime.fromtimestamp(st.st_mtime).isoformat(),
                })
            except OSError:
                # Broken symlink, permission denied on stat, etc. — skip.
                continue
    except PermissionError:
        raise HTTPException(status_code=403, detail="Permission denied")

    rel_out = (
        str(target.relative_to(tenant_root.resolve())).replace("\\", "/")
        if target != tenant_root.resolve()
        else ""
    )
    return {"path": rel_out, "entries": entries}


@router.get("/files/download")
async def files_download(path: str, org: Organization = Depends(get_current_org)):
    """Stream a single file out of the tenant workspace."""
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    target = _safe_resolve(tenant_root, path)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=str(target), filename=target.name)


@router.post("/files/mkdir")
async def files_mkdir(req: FileCreateRequest, org: Organization = Depends(get_current_org)):
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    parent = _safe_resolve(tenant_root, req.path)
    if not parent.exists() or not parent.is_dir():
        raise HTTPException(status_code=400, detail="Parent directory does not exist")

    name = _validate_entry_name(req.name)
    target = parent / name
    if target.exists():
        raise HTTPException(status_code=409, detail="Already exists")

    try:
        target.mkdir(parents=False)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "created", "name": name}


@router.post("/files/newfile")
async def files_newfile(req: FileCreateRequest, org: Organization = Depends(get_current_org)):
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    parent = _safe_resolve(tenant_root, req.path)
    if not parent.exists() or not parent.is_dir():
        raise HTTPException(status_code=400, detail="Parent directory does not exist")

    name = _validate_entry_name(req.name)
    target = parent / name
    if target.exists():
        raise HTTPException(status_code=409, detail="Already exists")

    try:
        target.write_text("", encoding="utf-8")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "created", "name": name}


@router.post("/files/upload")
async def files_upload(
    path: str = Form(""),
    file: UploadFile = File(...),
    org: Organization = Depends(get_current_org),
):
    """
    Upload a single file into the tenant workspace.

    Form fields:
      path — relative path of the destination directory (default: root)
      file — the file payload

    The uploaded filename has any directory components stripped. If a
    file with the same name already exists, a numeric suffix is added
    (name_1.ext, name_2.ext, …) rather than overwriting.
    """
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    parent = _safe_resolve(tenant_root, path)
    if not parent.exists() or not parent.is_dir():
        raise HTTPException(status_code=400, detail="Parent directory does not exist")

    # Drop any directory components the client sent.
    safe_name = os.path.basename(file.filename or "").strip()
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Missing filename")

    target = parent / safe_name
    if target.exists():
        stem, suffix = target.stem, target.suffix
        counter = 1
        while target.exists():
            target = parent / f"{stem}_{counter}{suffix}"
            counter += 1

    try:
        with open(target, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)  # 1 MB chunks
                if not chunk:
                    break
                out.write(chunk)
    except Exception as e:
        # Clean up a partial write.
        try:
            if target.exists() and target.is_file():
                target.unlink()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "uploaded", "name": target.name}


@router.post("/files/delete")
async def files_delete(req: FileDeleteRequest, org: Organization = Depends(get_current_org)):
    """
    Delete a file or directory (recursively). Refuses to delete the
    workspace root itself.
    """
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    root = tenant_root.resolve()
    target = _safe_resolve(tenant_root, req.path)

    if target == root:
        raise HTTPException(status_code=400, detail="Refusing to delete workspace root")
    if not target.exists():
        raise HTTPException(status_code=404, detail="Path not found")

    try:
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "deleted"}


# -------- Session Cookies (per-org cookie store) --------
class CookieUploadRequest(BaseModel):
    name: str
    domain: str
    path: str = "/"
    value: str
    httpOnly: bool = False
    secure: bool = False
    sameSite: Optional[str] = None
    expirationDate: Optional[float] = None
    account_label: Optional[str] = None


class CookieDeleteRequest(BaseModel):
    id: str


class CookieImportRequest(BaseModel):
    cookies: list
    account_label: str


class ServerBrowserStartRequest(BaseModel):
    site_url: str
    account_label: str


class ServerBrowserActionRequest(BaseModel):
    action: str
    selector: Optional[str] = None
    text: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    url: Optional[str] = None


class ServerBrowserFinishRequest(BaseModel):
    session_id: str
    account_label: Optional[str] = None


def _cookie_to_dict(c: SessionCookie) -> dict:
    exp = c.expiration_date
    if exp is None:
        status = "session"
    elif exp < datetime.utcnow():
        status = "expired"
    else:
        status = "valid"
    return {
        "id": c.id,
        "name": c.name,
        "domain": c.domain,
        "path": c.path,
        "httpOnly": c.http_only,
        "secure": c.secure,
        "sameSite": c.same_site,
        "expirationDate": exp.timestamp() if exp else None,
        "expiry_status": status,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "account_label": getattr(c, "account_label", None),
    }


@router.get("/session-cookies")
async def list_session_cookies(org: Organization = Depends(get_current_org), db: Session = Depends(get_db)):
    rows = db.query(SessionCookie).filter(SessionCookie.org_id == org.id).order_by(SessionCookie.created_at.desc()).all()
    return {"cookies": [_cookie_to_dict(c) for c in rows]}


@router.get("/session-cookies/grouped")
async def list_session_cookies_grouped(org: Organization = Depends(get_current_org), db: Session = Depends(get_db)):
    """Group the org's session cookies by domain (website)."""
    rows = db.query(SessionCookie).filter(SessionCookie.org_id == org.id).order_by(SessionCookie.domain.asc(), SessionCookie.name.asc()).all()
    groups = {}
    for c in rows:
        dom = (c.domain or "(unknown)").strip() or "(unknown)"
        groups.setdefault(dom, []).append(_cookie_to_dict(c))
    domains = []
    for d, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0].lower())):
        accts = {}
        for it in items:
            lab = it.get("account_label") or "(unlabelled)"
            accts[lab] = accts.get(lab, 0) + 1
        domains.append({"domain": d, "count": len(items), "accounts": [{"account_label": k, "count": v} for k, v in sorted(accts.items())], "cookies": items})
    return {"domains": domains, "total": len(rows)}


@router.post("/session-cookies")
async def upload_session_cookie(req: CookieUploadRequest, org: Organization = Depends(get_current_org), db: Session = Depends(get_db)):
    exp = None
    if req.expirationDate is not None:
        try:
            exp = datetime.utcfromtimestamp(float(req.expirationDate))
        except Exception:
            exp = None
    c = SessionCookie(
        org_id=org.id,
        name=req.name,
        domain=req.domain,
        path=req.path or "/",
        value=req.value,
        http_only=bool(req.httpOnly),
        secure=bool(req.secure),
        same_site=req.sameSite,
        expiration_date=exp,
        account_label=req.account_label,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return {"status": "created", "cookie": _cookie_to_dict(c)}


def _parse_cookie_expiry(raw):
    if raw is None:
        return None
    try:
        val = float(raw)
    except Exception:
        return None
    if val <= 0:
        return None
    try:
        return datetime.utcfromtimestamp(val)
    except Exception:
        return None


@router.post("/dashboard/cookies/import")
async def import_session_cookies(req: CookieImportRequest, org: Organization = Depends(get_current_org), db: Session = Depends(get_db)):
    """Bulk-import cookies exported by the guided login helper.

    Upserts into session_cookies keyed by (org_id, domain, name, path) and
    tags every imported row with the supplied account_label.
    """
    label = (req.account_label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="account_label is required")
    if not isinstance(req.cookies, list) or not req.cookies:
        raise HTTPException(status_code=400, detail="cookies must be a non-empty list")
    saved = upsert_session_cookies(org.id, req.cookies, label, db=db)
    return {"status": "imported", "count": saved, "account_label": label}


@router.post("/session-cookies/delete")
async def delete_session_cookie(req: CookieDeleteRequest, org: Organization = Depends(get_current_org), db: Session = Depends(get_db)):
    c = db.query(SessionCookie).filter(SessionCookie.id == req.id, SessionCookie.org_id == org.id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Cookie not found")
    db.delete(c)
    db.commit()
    return {"status": "deleted"}


# -------- Server-side browser login (real Chromium in the container) --------
@router.post("/dashboard/browser/start")
async def server_browser_start(req: ServerBrowserStartRequest, org: Organization = Depends(get_current_org)):
    site_url = (req.site_url or "").strip()
    label = (req.account_label or "").strip()
    if not site_url:
        raise HTTPException(status_code=400, detail="site_url is required")
    if not label:
        raise HTTPException(status_code=400, detail="account_label is required")
    server_browser.cleanup_old_sessions()
    sess = server_browser.create_session(site_url, label, org_id=org.id)
    lv = sess.live_view() if hasattr(sess, "live_view") else {}
    return {
        "session_id": sess.id,
        "status": sess.status,
        "account_label": label,
        "debug_url": lv.get("debug_url"),
        "session_viewer_url": lv.get("session_viewer_url"),
        "interactive": lv.get("interactive", False),
    }


@router.get("/dashboard/browser/{session_id}/state")
async def server_browser_state(session_id: str, org: Organization = Depends(get_current_org)):
    sess = server_browser.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Browser session not found")
    png, err = sess.screenshot()
    lv = sess.live_view() if hasattr(sess, "live_view") else {}
    return {
        "session_id": sess.id,
        "status": sess.status,
        "error": sess.error or err,
        "url": sess.current_url(),
        "account_label": sess.account_label,
        "screenshot": png,
        "debug_url": lv.get("debug_url"),
        "session_viewer_url": lv.get("session_viewer_url"),
        "interactive": lv.get("interactive", False),
    }


@router.post("/dashboard/browser/{session_id}/action")
async def server_browser_action(session_id: str, req: ServerBrowserActionRequest, org: Organization = Depends(get_current_org)):
    sess = server_browser.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Browser session not found")
    res = sess.interact(req.action, selector=req.selector, text=req.text, x=req.x, y=req.y, url=req.url)
    png, err = sess.screenshot()
    res["screenshot"] = png
    res["url"] = sess.current_url()
    res["status"] = sess.status
    if err and not res.get("error"):
        res["error"] = err
    return res


@router.post("/dashboard/browser/finish")
async def server_browser_finish(req: ServerBrowserFinishRequest, org: Organization = Depends(get_current_org), db: Session = Depends(get_db)):
    """Capture the live browser's cookies and upsert them into session_cookies."""
    sess = server_browser.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Browser session not found")
    label = (req.account_label or sess.account_label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="account_label is required")
    cookies = sess.get_cookies() or []
    saved = upsert_session_cookies(org.id, cookies, label, db=db)
    server_browser.close_session(req.session_id)
    return {"status": "captured", "count": saved, "account_label": label}


@router.post("/dashboard/browser/{session_id}/close")
async def server_browser_close(session_id: str, org: Organization = Depends(get_current_org)):
    ok = server_browser.close_session(session_id)
    return {"status": "closed" if ok else "not_found"}


# -------- Steel live-view proxy (rewrites hardcoded ws://localhost:3000) --------
@router.get("/dashboard/browser/viewer")
async def server_browser_viewer_proxy():
    """Fetch Steel's debug viewer HTML and rewrite the hardcoded cast websocket URL
    to the browser-reachable public Steel host, and inject the active live session
    ID into the cast path (/v1/sessions/{id}/cast)."""
    import urllib.request as _urlreq
    import json as _json
    base = (server_browser.STEEL_BASE_URL or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Steel not configured")
    # Discover the first live Steel session so we can inject its ID into the cast WS path.
    live_session_id = None
    try:
        with _urlreq.urlopen(base + "/v1/sessions", timeout=30) as resp:
            sessions_raw = resp.read().decode("utf-8", "replace")
        sessions = _json.loads(sessions_raw or "[]")
        if isinstance(sessions, dict):
            sessions = sessions.get("sessions") or sessions.get("data") or []
        for sess in sessions or []:
            if isinstance(sess, dict) and sess.get("status") == "live" and sess.get("id"):
                live_session_id = sess["id"]
                break
    except Exception:
        live_session_id = None
    try:
        with _urlreq.urlopen(base + "/v1/sessions/debug", timeout=30) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Steel debug page fetch failed: {exc}")
    from urllib.parse import urlparse
    pub = urlparse(server_browser.STEEL_PUBLIC_URL)
    host = pub.hostname or "153.92.208.112"
    port = pub.port or 3000
    ws_host = f"ws://{host}:{port}"
    html = html.replace("ws://localhost:3000", ws_host)
    html = html.replace("ws://127.0.0.1:3000", ws_host)

    return HTMLResponse(content=html)


# -------- Mail credentials (encrypted store) --------
import base64 as _b64
import hashlib as _hashlib
import importlib as _importlib


def _get_secrets_manager(tenant_root: Path):
    """Return the shared SecretsManager for a tenant workspace.

    Reuses orchestration/secrets_manager.py (Fernet-encrypted JSON at
    <tenant_root>/secrets.enc.json). The key is derived from ORG_API_KEY
    the same way orchestration/active_task.py does it, so the dashboard
    and the agent runtime read/write the same encrypted file.
    """
    from cryptography.fernet import Fernet  # noqa: F401 (ensures dep present)
    sm_mod = _importlib.import_module("orchestration.secrets_manager")
    org_api_key = os.getenv("ORG_API_KEY")
    if org_api_key:
        key = _b64.urlsafe_b64encode(
            _hashlib.sha256(org_api_key.encode()).digest()
        )
    else:
        # Fallback: derive from a stable per-tenant secret so we don't
        # generate a fresh key on every request (which would make the
        # encrypted file unreadable across restarts).
        key = _b64.urlsafe_b64encode(
            _hashlib.sha256(f"sisqodataclub:{tenant_root}".encode()).digest()
        )
    return sm_mod.SecretsManager(str(tenant_root), key.decode())


# Keys we manage for mail login. Aliases map to the env-var naming
# convention already used by tools/gmail_tools.py (MAIL_<ALIAS>_EMAIL /
# MAIL_<ALIAS>_PASSWORD, plus the default SMTP_EMAIL / SMTP_PASSWORD).
_MAIL_KEY_DEFAULT_EMAIL = "SMTP_EMAIL"
_MAIL_KEY_DEFAULT_PASSWORD = "SMTP_PASSWORD"


def _mask_secret(value: str) -> str:
    """Never return a password in plaintext."""
    if not value:
        return ""
    if len(value) <= 4:
        return "*" * len(value)
    return value[:2] + ("*" * (len(value) - 4)) + value[-2:]


def _migrate_env_mail_credentials(sm) -> None:
    """On first run, copy mail credentials from env into the store.

    Idempotent: only fills keys that are not already present in the
    encrypted store, so a value updated via the dashboard is never
    overwritten by a stale env var on restart.
    """
    existing = sm.load() or {}
    candidates = {
        _MAIL_KEY_DEFAULT_EMAIL: os.getenv("SMTP_EMAIL"),
        _MAIL_KEY_DEFAULT_PASSWORD: os.getenv("SMTP_PASSWORD"),
        "SMTP_SERVER": os.getenv("SMTP_SERVER"),
        "SMTP_PORT": os.getenv("SMTP_PORT"),
        "DEFAULT_FROM_EMAIL": os.getenv("DEFAULT_FROM_EMAIL"),
    }
    # Also migrate any MAIL_<ALIAS>_EMAIL / MAIL_<ALIAS>_PASSWORD pairs.
    for env_key, env_val in os.environ.items():
        if env_key.startswith("MAIL_") and (
            env_key.endswith("_EMAIL") or env_key.endswith("_PASSWORD")
        ):
            candidates[env_key] = env_val
    changed = False
    for k, v in candidates.items():
        if v and k not in existing:
            existing[k] = v
            changed = True
    if changed:
        sm.save(existing)


def _mail_credentials_snapshot(sm) -> dict:
    """Build the GET response — password always masked."""
    data = sm.load() or {}
    email = data.get(_MAIL_KEY_DEFAULT_EMAIL, "")
    password = data.get(_MAIL_KEY_DEFAULT_PASSWORD, "")
    aliases = []
    seen = set()
    for k in data:
        if k.startswith("MAIL_") and k.endswith("_EMAIL"):
            alias = k[len("MAIL_"):-len("_EMAIL")].lower()
            if alias in seen:
                continue
            seen.add(alias)
            aliases.append({
                "alias": alias,
                "email": data.get(k, ""),
                "password_masked": _mask_secret(
                    data.get(f"MAIL_{alias.upper()}_PASSWORD", "")
                ),
                "has_password": bool(
                    data.get(f"MAIL_{alias.upper()}_PASSWORD", "")
                ),
            })
    return {
        "email": email,
        "password_masked": _mask_secret(password),
        "has_password": bool(password),
        "smtp_server": data.get("SMTP_SERVER", ""),
        "smtp_port": data.get("SMTP_PORT", ""),
        "default_from_email": data.get("DEFAULT_FROM_EMAIL", ""),
        "aliases": aliases,
        "store": "secrets.enc.json",
    }


@router.get("/dashboard/mail-credentials/list")
async def list_mail_credentials(org: Organization = Depends(get_current_org)):
    """Return a JSON array of saved mail accounts (no passwords)."""
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    sm = _get_secrets_manager(tenant_root)
    _migrate_env_mail_credentials(sm)
    data = sm.load() or {}
    accounts = []
    default_email = data.get(_MAIL_KEY_DEFAULT_EMAIL, "")
    if default_email:
        accounts.append({
            "email": default_email,
            "smtp_server": data.get("SMTP_SERVER", ""),
            "smtp_port": data.get("SMTP_PORT", ""),
        })
    for k in sorted(data):
        if k.startswith("MAIL_") and k.endswith("_EMAIL"):
            alias = k[len("MAIL_"):-len("_EMAIL")].lower()
            if alias == "default":
                continue
            email = data.get(k, "")
            if not email or email == default_email:
                continue
            accounts.append({
                "email": email,
                "smtp_server": data.get("SMTP_SERVER", ""),
                "smtp_port": data.get("SMTP_PORT", ""),
            })
    return accounts


class MailCredentialsRequest(BaseModel):
    email: str | None = None
    password: str | None = None
    smtp_server: str | None = None
    smtp_port: str | None = None
    default_from_email: str | None = None


@router.get("/dashboard/mail-credentials")
async def get_mail_credentials(org: Organization = Depends(get_current_org)):
    """Read current mail login status. Password is ALWAYS masked."""
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    sm = _get_secrets_manager(tenant_root)
    _migrate_env_mail_credentials(sm)
    return _mail_credentials_snapshot(sm)


@router.put("/dashboard/mail-credentials")
@router.post("/dashboard/mail-credentials")
async def set_mail_credentials(
    req: MailCredentialsRequest,
    org: Organization = Depends(get_current_org),
):
    """Set or update mail credentials in the encrypted store."""
    tenant_root = Path(settings.WORKSPACE_ROOT) / f"org_{org.id}"
    sm = _get_secrets_manager(tenant_root)
    _migrate_env_mail_credentials(sm)
    data = sm.load() or {}
    if req.email is not None and req.email.strip():
        email_val = req.email.strip()
        # Determine whether this save is explicitly for the default account.
        # Only then do we touch the single SMTP_EMAIL / SMTP_PASSWORD slot.
        # Any other address is stored solely under its own
        # MAIL_<ALIAS>_EMAIL / MAIL_<ALIAS>_PASSWORD keys so the previously
        # saved default account is never wiped.
        _current_default = (data.get(_MAIL_KEY_DEFAULT_EMAIL) or "").strip().lower()
        _is_default = bool(_current_default) and email_val.lower() == _current_default
        if _is_default:
            data[_MAIL_KEY_DEFAULT_EMAIL] = email_val
        # Always store per-account MAIL_<ALIAS>_EMAIL/PASSWORD keys. Alias is
        # derived from the email local-part, uppercased, non-alnum -> _.
        _local = email_val.split("@", 1)[0]
        _alias = re.sub(r"[^A-Za-z0-9]", "_", _local).upper()
        if _alias:
            data[f"MAIL_{_alias}_EMAIL"] = email_val
            if req.password is not None and req.password != "":
                data[f"MAIL_{_alias}_PASSWORD"] = req.password
    if req.password is not None and req.password != "":
        # Empty string means "leave existing password alone".
        if req.email is not None and req.email.strip():
            _current_default2 = (data.get(_MAIL_KEY_DEFAULT_EMAIL) or "").strip().lower()
            _is_default2 = bool(_current_default2) and req.email.strip().lower() == _current_default2
            if _is_default2:
                data[_MAIL_KEY_DEFAULT_PASSWORD] = req.password
    if req.smtp_server is not None:
        data["SMTP_SERVER"] = req.smtp_server.strip()
    if req.smtp_port is not None:
        data["SMTP_PORT"] = req.smtp_port.strip()
    if req.default_from_email is not None:
        data["DEFAULT_FROM_EMAIL"] = req.default_from_email.strip()
    sm.save(data)
    return _mail_credentials_snapshot(sm)


# -------- Load HTML template from file --------
TEMPLATE_PATH = Path(__file__).parent.parent / "templates" / "dashboard.html"
if TEMPLATE_PATH.exists():
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        HTML_TEMPLATE = Template(f.read())
else:
    HTML_TEMPLATE = Template("<html><body><h1>Template missing</h1></body></html>")

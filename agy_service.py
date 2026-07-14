"""HTTP bridge for the Ink TUI — thin FastAPI wrapper over agy_core.

Mirrors the shape of D:\\AI\\Gemi_MCP_V2\\Gemi_Engine_V2\\engine_service.py: one
small service file, routes call straight into the existing core module, no
new business logic lives here. All routes are plain `def` (not `async def`)
so FastAPI dispatches each one to its threadpool automatically — agy_core
calls are blocking (gRPC, sqlite, subprocess) and must never sit on the
asyncio event loop.
"""
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

import agy_core

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "service.log")
_log_handler = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3)
logging.basicConfig(
    handlers=[_log_handler],
    format="%(asctime)s %(levelname)-8s %(name)-20s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
logger = logging.getLogger("agy_service")

app = FastAPI(title="AGY MCP Service")

# One-shot startup diagnostic: capture what THIS process actually sees, so a
# launch-context difference (e.g. MSIX/AppContainer filesystem virtualization
# when started from an Explorer double-click chain) is visible after the fact.
def _write_env_diag():
    import sys
    std = os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")
    lines = [
        f"sys.executable = {sys.executable}",
        f"LOCALAPPDATA   = {os.environ.get('LOCALAPPDATA')}",
        f"standard agy   = {std}",
        f"isfile(std)    = {os.path.isfile(std)}",
        f"isdir(agy bin) = {os.path.isdir(os.path.dirname(std))}",
        f"which('agy')   = {shutil.which('agy')}",
        f"cwd            = {os.getcwd()}",
        f"PATH           = {os.environ.get('PATH', '')}",
    ]
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "_service_env.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except Exception:
        pass

import shutil
_write_env_diag()

_SETTINGS_PATH = Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli" / "settings.json"


def _read_settings() -> dict:
    if _SETTINGS_PATH.exists():
        try:
            return json.loads(_SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _write_settings(data: dict) -> None:
    _SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    _SETTINGS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _agy_version() -> str:
    import subprocess
    try:
        result = subprocess.run(
            [str(agy_core._resolve_agy_bin()), "--version"],
            capture_output=True, text=True, timeout=5,
            creationflags=0x08000000,
        )
        line = (result.stdout or result.stderr or "").strip().splitlines()
        return line[0] if line else "(unknown)"
    except Exception:
        return "(unknown)"


def _agy_processes() -> list[dict]:
    import psutil
    procs = []
    for p in psutil.process_iter(attrs=["pid", "name", "memory_info"]):
        try:
            name = p.info["name"]
            if name and name.lower() in ("agy", "antigravity", "agy.exe", "antigravity.exe"):
                mem = p.info["memory_info"]
                procs.append({
                    "pid": p.info["pid"],
                    "name": name[:-4] if name.lower().endswith(".exe") else name,
                    "mb": int(mem.rss / (1024 * 1024)) if mem else 0,
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    procs.sort(key=lambda x: x["pid"])
    return procs


def _profile_email() -> str:
    try:
        import win32cred
        cred = win32cred.CredRead("gemini:antigravity", win32cred.CRED_TYPE_GENERIC)
        blob = json.loads(cred["CredentialBlob"].decode("utf-8"))
        access_token = blob["token"]["access_token"]
        import urllib.request
        req = urllib.request.Request(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as res:
            info = json.loads(res.read().decode("utf-8"))
            return info.get("email", "(not signed in)")
    except Exception:
        return "(not signed in)"


# ── Health / status ──────────────────────────────────────────────────────

@app.get("/health")
def health():
    grpc_port, _ = agy_core._find_existing_grpc_port()
    return {
        "status": "ok",
        "service_pid": os.getpid(),
        "grpc_attached": grpc_port is not None,
        "grpc_port": grpc_port,
    }


@app.get("/credential")
def credential():
    return {
        "version": _agy_version(),
        "model": _read_settings().get("model") or "(none)",
        "email": _profile_email(),
        "processes": _agy_processes(),
        "trusted_workspaces": _read_settings().get("trustedWorkspaces", []),
    }


class WorkspaceRequest(BaseModel):
    path: str


@app.post("/credential/workspace")
def add_workspace(req: WorkspaceRequest):
    data = _read_settings()
    ws = data.get("trustedWorkspaces", [])
    if req.path not in ws:
        ws.append(req.path)
        data["trustedWorkspaces"] = ws
        _write_settings(data)
    return {"trusted_workspaces": ws}


@app.delete("/credential/workspace/{index}")
def remove_workspace(index: int):
    data = _read_settings()
    ws = data.get("trustedWorkspaces", [])
    if 0 <= index < len(ws):
        ws.pop(index)
        data["trustedWorkspaces"] = ws
        _write_settings(data)
    return {"trusted_workspaces": ws}


import threading

# Login can take up to 5 minutes (agy_core.oauth_login.run_login waits for the
# user to Allow + Copy the auth code in their browser). A single blocking HTTP
# request would need a client-side timeout to match, so instead this runs the
# flow in a background thread and the TUI polls /login/status for progress.
_login_lock = threading.Lock()
_login_state = {"running": False, "done": False, "success": None, "log": []}


def _run_login_thread():
    from oauth_login import run_login
    try:
        ok = run_login(lambda msg: _login_state["log"].append(msg))
        _login_state["success"] = ok
    except Exception as e:
        _login_state["log"].append(f"[red]Error: {e}[/red]")
        _login_state["success"] = False
    finally:
        _login_state["running"] = False
        _login_state["done"] = True


@app.post("/login")
def login():
    with _login_lock:
        if _login_state["running"]:
            return {"started": False, "reason": "already running"}
        _login_state.update({"running": True, "done": False, "success": None, "log": []})
        threading.Thread(target=_run_login_thread, daemon=True).start()
    return {"started": True}


@app.get("/login/status")
def login_status():
    return dict(_login_state)


@app.post("/logout")
def logout():
    result = agy_core.logout()
    agy_core.reset_warm()
    return result


@app.post("/console")
def console():
    """Open agy.exe in its own console window for interactive use."""
    import subprocess
    try:
        subprocess.Popen([str(agy_core._resolve_agy_bin())], creationflags=0x00000010)  # CREATE_NEW_CONSOLE
        return {"status": "launched"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/shutdown_agy")
def shutdown_agy():
    import subprocess
    for name in ("agy.exe", "Antigravity.exe"):
        subprocess.run(
            ["taskkill", "/F", "/IM", name, "/T"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
    return {"status": "sent"}


# ── Models ────────────────────────────────────────────────────────────────

@app.get("/models")
def models():
    return {"models": agy_core.list_models(), "selected": _read_settings().get("model")}


class ModelRequest(BaseModel):
    model: str


@app.post("/model")
def set_model(req: ModelRequest):
    data = _read_settings()
    data["model"] = req.model
    _write_settings(data)
    return {"selected": req.model}


# ── Quota / context ──────────────────────────────────────────────────────

@app.get("/quota")
def quota():
    result = agy_core.get_quota_summary()
    if result is None:
        return {"quota": None}
    return {"quota": result}


@app.get("/context")
def context(conversation_id: Optional[str] = None):
    return agy_core.get_context_stats(conversation_id)


# ── Conversations ────────────────────────────────────────────────────────

@app.get("/conversations")
def conversations(limit: int = 20):
    return {"conversations": agy_core.list_conversations(limit=limit)}


@app.get("/conversation/{conv_id}")
def conversation(conv_id: str):
    try:
        return {"turns": agy_core.read_conversation(conv_id)}
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))


if __name__ == "__main__":
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "service_config.json")
    port = 18901
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            port = int(json.load(f).get("port", port))
    except Exception:
        pass
    logger.info("service starting on :%d", port)
    uvicorn.run(app, host="127.0.0.1", port=port, log_config=None)

"""AGY_MCP — core library for all agy CLI communication.

Organized by access tier (A–F):
  A  headless --print round-trip + SQLite read-back        (ask_agy, run_agy_subcommand)
  A  ConPTY model list + gRPC quota                        (list_models, get_quota_summary)
  B  SQLite conversation management                        (list/read/fork/rewind/export)
  C  config file read/write                                (settings/keybindings/mcp/statusline/hooks/skills)
  D  shell subcommands / file ops                          (show_diff, open_path, logout)
  E  gRPC attach to a running agy session                  (list_tasks, agent_session_state)
  F  Windows ConPTY injection for interactive-only cmds    (run_goal, toggle_fast_mode, …)

Environment variable overrides:
  AGY_BIN          path to agy.exe  (default: %LOCALAPPDATA%\\agy\\bin\\agy.exe)
  AGY_CONV_DIR     conversations dir (default: ~/.gemini/antigravity-cli/conversations)
  AGY_TRUSTED_CWD  trusted cwd for headless runs
  AGY_DEFAULT_MODEL model id override (default: follow agy's settings.json)
  AGY_TIMEOUT      headless call timeout in seconds (default: 120)
"""
from __future__ import annotations

import atexit
import ctypes
import glob
import json
import os
from pathlib import Path
import re
import shutil
import socket as _sock
import sqlite3
import ssl as _ssl
import stat
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from typing import Optional

try:
    import yaml
except ImportError:
    yaml = None

try:
    import grpc
except ImportError:
    grpc = None

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------------------------------------------------------------------
# Shared constants and paths
# ---------------------------------------------------------------------------

_HOME = os.path.expanduser("~")

def _resolve_agy_bin() -> str:
    """Locate agy.exe robustly.

    Priority: explicit AGY_BIN env override → the standard install path →
    whatever `agy` resolves to on PATH. The PATH fallback matters because agy
    self-updates (seen 1.1.1 → 1.1.2 mid-session); during an update the binary
    at the standard path can be momentarily replaced/locked, and some installs
    only expose agy via PATH. We return the first candidate that exists, else
    the standard path (so error messages still name the expected location).
    """
    override = os.environ.get("AGY_BIN")
    if override:
        return override
    standard = os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")
    if os.path.isfile(standard):
        return standard
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    return standard


AGY_BIN = _resolve_agy_bin()
CONV_DIR = os.environ.get(
    "AGY_CONV_DIR",
    os.path.join(_HOME, ".gemini", "antigravity-cli", "conversations"),
)
_AGY_HOME = os.path.join(_HOME, ".gemini", "antigravity-cli")
# Empty means "whatever the user picked in agy's own settings.json" — see
# default_model(). Hardcoding a name here rots: agy retires model ids and every
# unqualified call then dies on "model ... is not recognized".
DEFAULT_MODEL = os.environ.get("AGY_DEFAULT_MODEL", "")
FALLBACK_MODEL = "gemini-3.5-flash-high"
DEFAULT_TIMEOUT = int(os.environ.get("AGY_TIMEOUT", "120"))
_AGY_WARM = os.environ.get("AGY_WARM", "1") != "0"

# Windows process flags
_CREATE_NO_WINDOW = 0x08000000
_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]

# ANSI/VT escape stripper (superset: covers both model-list and PTY-injection output)
_ANSI = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[\]P].*?(?:\x07|\x1b\\)|\x1b[=>]|\r"
)
_SPINNER = re.compile(r"[⠀-⣿]\s*Fetching available models\.\.\.")


# ---------------------------------------------------------------------------
# Windows ConPTY structs (shared by list_models and Tier F injection)
# ---------------------------------------------------------------------------

class _COORD(ctypes.Structure):
    _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


def _conpty_start(cmdline_str: str, width: int = 220, desktop_name: str | None = None) -> tuple | None:
    """Allocate a ConPTY and start a process inside it.

    Returns (hpc, pi, in_write, out_read) on success, None on failure.
    Caller is responsible for cleanup via _conpty_kill().
    """
    in_read, in_write = wintypes.HANDLE(), wintypes.HANDLE()
    out_read, out_write = wintypes.HANDLE(), wintypes.HANDLE()
    if not _k32.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0):
        return None
    if not _k32.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0):
        _k32.CloseHandle(in_read); _k32.CloseHandle(in_write)
        return None

    hpc = wintypes.HANDLE()
    _k32.CreatePseudoConsole.restype = ctypes.c_long
    if _k32.CreatePseudoConsole(_COORD(width, 50), in_read, out_write, 0, ctypes.byref(hpc)) != 0:
        _k32.CloseHandle(in_read); _k32.CloseHandle(in_write)
        _k32.CloseHandle(out_read); _k32.CloseHandle(out_write)
        return None

    attr_size = ctypes.c_size_t(0)
    _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
    attr_list = (ctypes.c_byte * attr_size.value)()
    _k32.InitializeProcThreadAttributeList(attr_list, 1, 0, ctypes.byref(attr_size))
    _k32.UpdateProcThreadAttribute(
        attr_list, 0, ctypes.c_size_t(_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE),
        hpc, ctypes.sizeof(hpc), None, None,
    )

    siex = _STARTUPINFOEXW()
    siex.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
    if desktop_name:
        siex.StartupInfo.lpDesktop = desktop_name
    siex.lpAttributeList = ctypes.cast(attr_list, ctypes.c_void_p)
    pi = _PROCESS_INFORMATION()
    buf = ctypes.create_unicode_buffer(cmdline_str)
    if not _k32.CreateProcessW(
        None, buf, None, None, False,
        _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT,
        None, None, ctypes.byref(siex.StartupInfo), ctypes.byref(pi),
    ):
        _k32.ClosePseudoConsole(hpc)
        _k32.CloseHandle(in_read); _k32.CloseHandle(in_write)
        _k32.CloseHandle(out_read); _k32.CloseHandle(out_write)
        return None

    # PTY owns in_read and out_write; we keep in_write (inject) and out_read (capture)
    _k32.CloseHandle(in_read)
    _k32.CloseHandle(out_write)
    return hpc, pi, in_write, out_read


def _conpty_kill(pid: int, hpc, pi, in_write, out_read) -> None:
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=_CREATE_NO_WINDOW,
    )
    _k32.ClosePseudoConsole(hpc)
    _k32.CloseHandle(out_read)
    _k32.CloseHandle(in_write)
    _k32.CloseHandle(pi.hThread)
    _k32.CloseHandle(pi.hProcess)


def _read_pty(out_read) -> tuple[list[bytes], threading.Thread]:
    """Start a background thread reading from out_read. Returns (chunks, thread)."""
    chunks: list[bytes] = []

    def _reader() -> None:
        buf = (ctypes.c_char * 4096)()
        n = wintypes.DWORD(0)
        while True:
            if not _k32.ReadFile(out_read, buf, 4096, ctypes.byref(n), None) or n.value == 0:
                break
            chunks.append(bytes(buf[: n.value]))

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    return chunks, t


def _run_hidden_capture(cmdline: str, timeout: float = 30.0) -> str:
    """Run a command on a fresh hidden desktop and capture its stdout+stderr.

    A plain CREATE_NO_WINDOW subprocess of `agy models` still flashes a console,
    because agy creates its child processes on the interactive desktop. Spawning
    on an off-screen desktop keeps every child window off the real desktop, so
    nothing flashes. Returns decoded output ('' on any failure).
    """
    sa = _SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(sa)
    sa.bInheritHandle = True
    sa.lpSecurityDescriptor = None

    r, w = wintypes.HANDLE(), wintypes.HANDLE()
    if not _k32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0):
        return ""
    _k32.SetHandleInformation(r, _HANDLE_FLAG_INHERIT, 0)  # child must not inherit read end

    name = f"agy_cap_{os.getpid()}_{int(time.time()*1000) % 100000}"
    hdesk = ctypes.windll.user32.CreateDesktopW(name, None, None, 0, 0x01FF, None)

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = name if hdesk else None
    si.dwFlags = _STARTF_USESTDHANDLES
    si.hStdInput = None
    si.hStdOutput = w
    si.hStdError = w

    pi = _PROCESS_INFORMATION()
    cmd_buf = ctypes.create_unicode_buffer(cmdline)
    ok = _k32.CreateProcessW(None, cmd_buf, None, None, True,  # bInheritHandles
                             _CREATE_NO_WINDOW, None, None,
                             ctypes.byref(si), ctypes.byref(pi))
    _k32.CloseHandle(w)  # parent never writes; close so the reader sees EOF at child exit
    if not ok:
        _k32.CloseHandle(r)
        if hdesk:
            ctypes.windll.user32.CloseDesktop(hdesk)
        return ""

    chunks, t = _read_pty(r)
    try:
        if _k32.WaitForSingleObject(pi.hProcess, int(timeout * 1000)) == 0x00000102:
            _k32.TerminateProcess(pi.hProcess, 1)  # WAIT_TIMEOUT
    finally:
        t.join(timeout=3.0)
        _k32.CloseHandle(r)
        _k32.CloseHandle(pi.hThread)
        _k32.CloseHandle(pi.hProcess)
        if hdesk:
            ctypes.windll.user32.CloseDesktop(hdesk)
    return b"".join(chunks).decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Tier A — headless --print round-trip + SQLite read-back
# ---------------------------------------------------------------------------

def _resolve_trusted_cwd() -> str:
    env = os.environ.get("AGY_TRUSTED_CWD")
    if env:
        return os.path.normpath(env)
    tf = os.path.join(_HOME, ".gemini", "trustedFolders.json")
    try:
        with open(tf, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    for folder, state in data.items():
        norm = os.path.normpath(folder)
        if state == "TRUST_FOLDER" and os.path.isdir(norm):
            return norm
    raise RuntimeError(
        "No trusted folder found. Set AGY_TRUSTED_CWD or trust a folder in agy first."
    )


def _varint(b: bytes, i: int) -> tuple[int, int]:
    shift = val = 0
    while i < len(b):
        c = b[i]; i += 1
        val |= (c & 0x7F) << shift
        if not (c & 0x80):
            break
        shift += 7
    return val, i


def _strings(b: bytes, depth: int = 0, out: list | None = None) -> list:
    """Walk protobuf wire format, collecting (field_number, text) for printable strings."""
    if out is None:
        out = []
    i, n = 0, len(b)
    while i < n:
        try:
            tag, i = _varint(b, i)
        except Exception:
            break
        wt = tag & 7
        if wt == 0:
            _, i = _varint(b, i)
        elif wt == 1:
            i += 8
        elif wt == 2:
            ln, i = _varint(b, i)
            chunk = b[i:i + ln]; i += ln
            if not chunk:
                continue
            nested = []
            if depth < 6:
                try:
                    _strings(chunk, depth + 1, nested)
                except Exception:
                    nested = []
            try:
                s = chunk.decode("utf-8")
                if s and sum(c.isprintable() or c in "\n\r\t" for c in s) / len(s) > 0.85:
                    out.append((tag >> 3, s))
                    continue
            except Exception:
                pass
            out.extend(nested)
        elif wt == 5:
            i += 4
        else:
            break
    return out


def _rows(path: str) -> list:
    """Return (idx, step_type, step_payload) rows from a conversation DB, or []."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return con.execute(
                "SELECT idx, step_type, step_payload FROM steps ORDER BY idx"
            ).fetchall()
        except sqlite3.DatabaseError:
            return []
        finally:
            con.close()
    except Exception:
        return []


def _answer_from_db(path: str) -> str:
    """Extract the assistant reply to the latest turn from a conversation DB."""
    rows = _rows(path)
    last_user = max((idx for idx, st, _ in rows if st == 14), default=-1)
    texts = []
    for idx, st, payload in rows:
        if st == 15 and idx > last_user and payload:
            texts.extend(s for f, s in _strings(payload) if f == 1)
    return max(texts, key=len).strip() if texts else ""


def ask_agy(
    prompt: str,
    model: str | None = None,
    add_dirs=None,
    timeout: int | None = None,
    conversation: str | None = None,
    working_dir: str | None = None,
) -> tuple[str, str]:
    """Run one headless prompt through agy --print; return (answer, conversation_id)."""
    model = model or default_model()
    timeout = timeout or DEFAULT_TIMEOUT

    # Warm-process gate: reuse persistent agy for simple single-turn prompts
    warmable = (
        _AGY_WARM
        and conversation is None
        and not add_dirs
        and working_dir is None
    )
    if warmable:
        try:
            return _get_warm(model).ask(prompt, timeout_s=timeout)
        except Exception as e:
            print(f"[agy_core] warm path failed ({e!r}); falling back to cold --print",
                  file=sys.stderr)

    if not os.path.isfile(AGY_BIN):
        raise RuntimeError(f"agy.exe not found at {AGY_BIN!r} (set AGY_BIN to override).")
    cwd = os.path.normpath(working_dir) if working_dir else _resolve_trusted_cwd()

    args = [AGY_BIN, "--model", model, "--dangerously-skip-permissions"]
    if conversation:
        args += ["--conversation", conversation]
    for d in (add_dirs or []):
        args += ["--add-dir", d]
    args += ["--print", prompt]

    start = time.time()
    _extra_env = {"GEMINI_CLI_TRUST_WORKSPACE": "true"}
    _orig = {k: os.environ.get(k) for k in _extra_env}
    os.environ.update(_extra_env)
    try:
        rc, out_tail = _hidden_desktop_run(args, cwd=cwd, timeout=timeout)
    finally:
        for k, v in _orig.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    touched = sorted(
        (p for p in glob.glob(os.path.join(CONV_DIR, "*.db"))
         if os.path.getmtime(p) >= start - 1),
        key=os.path.getmtime, reverse=True,
    )
    if rc != 0:
        raise RuntimeError(
            f"agy exited with code {rc}. Output tail:\n{out_tail or '(no output captured)'}"
        )
    if not touched:
        raise RuntimeError(
            "agy exited 0 but wrote no conversation DB. "
            f"Output tail:\n{out_tail or '(no output captured)'}"
        )
    for path in touched:
        answer = _answer_from_db(path)
        if answer:
            return answer, os.path.splitext(os.path.basename(path))[0]
    raise RuntimeError(
        f"agy produced an empty answer (dbs: {[os.path.basename(p) for p in touched]})."
    )


def run_agy_subcommand(*args: str, timeout: int = 30) -> str:
    """Run an agy subcommand and return its stdout (stderr kept separate)."""
    cmd = [AGY_BIN] + list(args)
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb"}
    try:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", timeout=timeout,
            creationflags=_CREATE_NO_WINDOW, env=env,
        )
        out = res.stdout or ""
        if res.returncode != 0:
            out += f"\nExit code: {res.returncode}"
        return out
    except subprocess.TimeoutExpired:
        return f"Timed out after {timeout}s"


def _ensure_console_session() -> None:
    """Guarantee this process owns a fresh, hidden console for ConPTY.

    ConPTY needs a clean console session. A headless service (pythonw.exe)
    launched from an *interactive* console — e.g. run.ps1's terminal window —
    INHERITS that console; reusing an inherited console for CreatePseudoConsole
    is unreliable and surfaces as "ConPTY failed to start agy". The old code
    only allocated a console when there was none (GetConsoleWindow()==0), so it
    silently used the bad inherited one in exactly that launch path.

    Detach from whatever we inherited, then allocate our own and hide it.
    run.ps1 redirects stdout/stderr to files, so FreeConsole does not disturb
    logging. Safe to call repeatedly (each login attempt).
    """
    _k32.FreeConsole()   # detach inherited/previous console (no-op if none)
    _k32.AllocConsole()  # allocate a fresh console owned by this process
    hwnd = _k32.GetConsoleWindow()
    if hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE


_ANSI_ESC = re.compile(rb'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
def _strip_ansi(b: bytes) -> bytes:
    return _ANSI_ESC.sub(b"", b)

class _WarmAgy:
    """Persistent agy process reused across ask_agy() calls."""
    
    def __init__(self):
        self.hpc = None
        self.pi = None
        self.in_write = None
        self.out_read = None
        self.chunks: list[bytes] = []
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._buf_offset = 0
        self._conv_id: str | None = None
        self._model: str = ""
        self._desktop: str = ""
        self._hdesk = None

    def _boot(self, model: str):
        _ensure_console_session()  # required for ConPTY in headless (no-console) server
        self._model = model
        self._desktop = f"agy_warm_{os.getpid()}_{int(time.time()*1000) % 100000}"
        DESKTOP_ALL_ACCESS = 0x01FF
        self._hdesk = ctypes.windll.user32.CreateDesktopW(
            self._desktop, None, None, 0, DESKTOP_ALL_ACCESS, None
        )
        
        cmdline = f'"{AGY_BIN}" --dangerously-skip-permissions --model "{model}"'
        res = _conpty_start(cmdline, desktop_name=self._desktop)
        if not res:
            raise RuntimeError("Failed to boot warm agy process.")
        self.hpc, self.pi, self.in_write, self.out_read = res
        
        self.chunks, self._reader = _read_pty(self.out_read)
        self._buf_offset = 0
        
        # Wait for readiness: poll chunks until prompt glyph appears
        start_t = time.time()
        while time.time() - start_t < 30.0:
            if self._has_prompt(self.chunks[self._buf_offset:]):
                self._buf_offset = len(self.chunks)
                return
            time.sleep(0.05)
        raise RuntimeError("Timed out waiting for warm agy prompt.")

    def _has_prompt(self, chunks: list[bytes]) -> bool:
        # agy TUI uses ANSI cursor-positioning so the prompt glyph lands in
        # the middle of the flat byte stream, not at the last line. Check any
        # line that is *exactly* ">" or "❯" — distinctive enough to avoid
        # false positives from model output.
        content = b"".join(chunks)
        clean = _strip_ansi(content)
        return any(
            ln.strip() in (b">", b"\xe2\x9d\xaf")
            for ln in clean.split(b"\n")
        )

    def _alive(self) -> bool:
        if not self.pi:
            return False
        STILL_ACTIVE = 259
        code = wintypes.DWORD()
        _k32.GetExitCodeProcess(self.pi.hProcess, ctypes.byref(code))
        return code.value == STILL_ACTIVE

    def ask(self, prompt: str, timeout_s: int) -> tuple[str, str]:
        with self._lock:
            if not self._alive():
                self.close()
                self._boot(self._model)
            
            dbs = glob.glob(os.path.join(CONV_DIR, "*.db"))
            mark_time = max((os.path.getmtime(p) for p in dbs), default=0.0)
            
            safe_prompt = prompt.replace("\n", " ").replace("\r", " ")
            # \x1b dismisses autocomplete (mirrors Tier F injection); \r submits
            payload = safe_prompt.encode("utf-8") + b"\x1b\r"
            
            n = wintypes.DWORD(0)
            _k32.WriteFile(self.in_write, payload, len(payload), ctypes.byref(n), None)
            
            start_t = time.time()
            last_size = len(self.chunks)
            last_change_t = time.time()
            
            while time.time() - start_t < timeout_s:
                curr_size = len(self.chunks)
                if curr_size > last_size:
                    last_size = curr_size
                    last_change_t = time.time()
                
                if time.time() - last_change_t > 0.6:
                    if self._has_prompt(self.chunks[self._buf_offset:]):
                        break
                time.sleep(0.05)
            
            self._buf_offset = len(self.chunks)
            
            dbs_after = glob.glob(os.path.join(CONV_DIR, "*.db"))
            new_dbs = [p for p in dbs_after if os.path.getmtime(p) > mark_time]
            if not new_dbs:
                raise RuntimeError("No new conversation DB found after warm ask.")
            
            newest_db = max(new_dbs, key=os.path.getmtime)
            answer = _answer_from_db(newest_db)
            self._conv_id = os.path.splitext(os.path.basename(newest_db))[0]
            
            return answer, self._conv_id

    def close(self):
        if self.pi:
            try:
                _conpty_kill(self.pi.dwProcessId, self.hpc, self.pi, self.in_write, self.out_read)
            except Exception:
                pass
            self.pi = None
        if self._hdesk:
            try:
                ctypes.windll.user32.CloseDesktop(self._hdesk)
            except Exception:
                pass
            self._hdesk = None


_WARM: "_WarmAgy | None" = None
_WARM_LOCK = threading.Lock()

def _get_warm(model: str) -> "_WarmAgy":
    global _WARM
    with _WARM_LOCK:
        if _WARM is None or not _WARM._alive() or _WARM._model != model:
            if _WARM is not None:
                try: _WARM.close()
                except: pass
            _WARM = _WarmAgy()
            _WARM._boot(model)
    return _WARM

def _warm_atexit():
    global _WARM
    if _WARM:
        try: _WARM.close()
        except: pass
atexit.register(_warm_atexit)


def reset_warm() -> None:
    """Kill ALL running agy processes and discard _WARM.

    Kills every agy/antigravity PID on the system (not just the one tracked by
    _WARM in this process) so that after an account switch no stale gRPC server
    survives to serve old-account quota data.
    """
    global _WARM
    with _WARM_LOCK:
        if _WARM is not None:
            try: _WARM.close()
            except: pass
            _WARM = None
    # kill any remaining agy processes from other Python instances (e.g. MCP server)
    for pid in _agy_pids():
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass


def _captured_run(args, *, env=None, cwd=None, timeout=None) -> tuple[int, str]:
    """Run agy hidden (CREATE_NO_WINDOW) with stdout/stderr captured.

    Returns (exit_code, output_tail) so callers can surface agy's own error
    text instead of guessing at the cause.
    """
    res = subprocess.run(
        args, cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=_CREATE_NO_WINDOW, timeout=timeout,
    )
    combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    tail = "\n".join(combined.splitlines()[-8:])
    return res.returncode, tail


def _hidden_desktop_run(
    args: list,
    *,
    env: dict | None = None,
    cwd: str | None = None,
    timeout: int | None = None,
) -> tuple[int, str]:
    """Run agy headlessly; returns (exit_code, output_tail).

    Default path is _captured_run: a plain CREATE_NO_WINDOW subprocess with
    pipes. The legacy CreateDesktopW path gave the child no valid std handles
    (dwFlags=0, bInheritHandles=False), which broke agy --print under the MCP
    server (HANDOFF.md §9); it is kept only behind AGY_HIDDEN_DESKTOP=1 in
    case hidden-window regressions ever resurface.
    """
    if os.environ.get("AGY_HIDDEN_DESKTOP") != "1":
        return _captured_run(args, env=env, cwd=cwd, timeout=timeout)

    name = f"agy_hidden_{os.getpid()}_{int(time.time()*1000) % 100000}"
    DESKTOP_ALL_ACCESS = 0x01FF

    hdesk = ctypes.windll.user32.CreateDesktopW(
        name, None, None, 0, DESKTOP_ALL_ACCESS, None
    )
    if not hdesk:
        return _captured_run(args, env=env, cwd=cwd, timeout=timeout)

    try:
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = name
        si.dwFlags = 0
        
        pi = _PROCESS_INFORMATION()
        
        cmdline = subprocess.list2cmdline([str(a) for a in args])
        cmd_buf = ctypes.create_unicode_buffer(cmdline)
        flags = _CREATE_NO_WINDOW | _CREATE_UNICODE_ENVIRONMENT
        
        success = _k32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            flags,
            None,
            str(cwd) if cwd else None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        
        if not success:
            return _captured_run(args, env=env, cwd=cwd, timeout=timeout)

        try:
            wait_time = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
            res = _k32.WaitForSingleObject(pi.hProcess, wait_time)
            if res == 0x00000102: # WAIT_TIMEOUT
                _k32.TerminateProcess(pi.hProcess, 1)
                raise subprocess.TimeoutExpired(cmd=args, timeout=timeout)
                
            exit_code = wintypes.DWORD()
            _k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
            # ponytail: legacy desktop path has no pipes — no output to report
            return exit_code.value, ""
        finally:
            _k32.CloseHandle(pi.hThread)
            _k32.CloseHandle(pi.hProcess)
    finally:
        ctypes.windll.user32.CloseDesktop(hdesk)


# ---------------------------------------------------------------------------
# Tier A — model list (ConPTY agy models) + gRPC quota (used by TUI)
# ---------------------------------------------------------------------------

def _settings_model() -> str | None:
    """Read the currently-selected model label from agy's settings.json."""
    paths = [
        Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli" / "settings.json",
        Path(os.path.expanduser("~")) / ".gemini" / "settings.json",
    ]
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            m = data.get("model")
            if m:
                return m
        except Exception:
            pass
    return None


def default_model() -> str:
    """Model for calls that don't name one: AGY_DEFAULT_MODEL, else agy's own pick."""
    return DEFAULT_MODEL or _settings_model() or FALLBACK_MODEL


def _find_existing_grpc_port() -> tuple[int, str] | tuple[None, None]:
    """Check if there is an existing agy process running and return its gRPC port and TLS cert."""
    try:
        pids = _agy_pids()
        if pids:
            ports = _listen_ports(pids)
            if ports:
                ssl_ctx = _ssl.create_default_context()
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = _ssl.CERT_NONE
                for p in sorted(ports):
                    try:
                        with _sock.create_connection(("127.0.0.1", p), timeout=1.0) as s:
                            with ssl_ctx.wrap_socket(s, server_hostname="localhost") as ts:
                                cert_pem = _ssl.DER_cert_to_PEM_cert(ts.getpeercert(binary_form=True))
                        return p, cert_pem
                    except Exception:
                        continue
    except Exception:
        pass
    return None, None


_MODEL_NAME_RE = re.compile(r'((?:Gemini|Claude|GPT)[A-Za-z0-9 .\-]*\([A-Za-z]+\))')


# `agy models` emits slug ids — "gemini-3.6-flash-high", "claude-opus-4-6-thinking".
# The trailing segment is the reasoning effort (also settable via `agy --effort`),
# so the printed list is exactly the set of valid (model, effort) pairs.
_PICKER_MODEL_RE = re.compile(r'^[a-z][a-z0-9.]*(?:-[a-z0-9.]+)+$')

EFFORTS = ("low", "medium", "high", "thinking")


def normalize_model(name: str) -> str:
    """Collapse a model label to a comparison key.

    settings.json may hold the display name ("Gemini 3.5 Flash (High)") while
    `agy models` prints the slug ("gemini-3.5-flash-high"); stripping every
    non-alphanumeric makes the two comparable without a lookup table.
    """
    return re.sub(r'[^a-z0-9]', '', (name or "").lower())


def split_effort(model_id: str) -> tuple[str, str]:
    """Split a slug into (base, effort); effort is "" when the slug has none."""
    base, _, tail = model_id.rpartition("-")
    return (base, tail) if base and tail in EFFORTS else (model_id, "")


def list_models() -> list[str]:
    """Return agy's selectable model ids via the `agy models` subcommand.

    `agy models` prints the full list to stdout and exits — no IDE, no gRPC, no
    interactive picker. Run it on a hidden desktop (via _run_hidden_capture) so
    agy's transient child windows don't flash on the real desktop; a plain
    CREATE_NO_WINDOW subprocess still flashes. Falls back to the settings.json
    current model if the command fails.
    """
    current = _settings_model()
    if not os.path.isfile(AGY_BIN):
        return [current] if current else []

    out = _run_hidden_capture(f'"{AGY_BIN}" models', timeout=30)
    models: list[str] = []
    seen: set[str] = set()
    for line in _ANSI.sub("", out).split("\n"):
        line = line.strip()
        if _PICKER_MODEL_RE.match(line) and line not in seen:
            seen.add(line)
            models.append(line)

    if current and normalize_model(current) not in {normalize_model(m) for m in models}:
        models.insert(0, current)
    return models if models else ([current] if current else [])


def resolve_model(name: str, models: list[str] | None = None) -> str:
    """Map a stored model label onto the matching slug from `agy models`."""
    if not name:
        return ""
    key = normalize_model(name)
    for m in (models if models is not None else list_models()):
        if normalize_model(m) == key:
            return m
    return name


def _parse_quota_proto(data: bytes) -> dict | None:
    """Parse raw protobuf from RetrieveUserQuotaSummary into a structured dict."""
    import struct

    def _vint(buf: bytes, pos: int) -> tuple[int, int]:
        val = 0; shift = 0
        while pos < len(buf):
            b = buf[pos]; pos += 1
            val |= (b & 0x7F) << shift; shift += 7
            if not (b & 0x80): break
        return val, pos

    def _fields(buf: bytes) -> list:
        pos = 0; out = []
        while pos < len(buf):
            tag, pos = _vint(buf, pos)
            fn, wt = tag >> 3, tag & 0x7
            if wt == 0:
                v, pos = _vint(buf, pos); out.append((fn, 0, v))
            elif wt == 1:
                if pos + 8 > len(buf): break
                out.append((fn, 1, struct.unpack_from("<Q", buf, pos)[0])); pos += 8
            elif wt == 2:
                n, pos = _vint(buf, pos)
                if pos + n > len(buf): break
                out.append((fn, 2, buf[pos:pos+n])); pos += n
            elif wt == 5:
                if pos + 4 > len(buf): break
                out.append((fn, 5, struct.unpack_from("<f", buf, pos)[0])); pos += 4
            else:
                break
        return out

    def _bucket(buf: bytes) -> dict:
        b: dict = {}
        for fn, wt, v in _fields(buf):
            if fn == 1 and wt == 2:
                try: b["id"] = v.decode()
                except: pass
            elif fn == 2 and wt == 2:
                try: b["name"] = v.decode()
                except: pass
            elif fn == 3 and wt == 2:
                try: b["period"] = v.decode()
                except: pass
            elif fn == 4 and wt == 5:
                b["remaining"] = float(v)
            elif fn == 6 and wt == 2:
                for ifn, iwt, iv in _fields(v):
                    if ifn == 1 and iwt == 0:
                        b["reset_ts"] = int(iv)
            elif fn == 7 and wt == 2:
                try: b["msg"] = v.decode()
                except: pass
            elif fn == 8 and wt == 0:
                b["is_hit"] = bool(v)
        return b

    def _group(buf: bytes) -> dict:
        buckets: list[dict] = []; name = ""
        for fn, wt, v in _fields(buf):
            if fn == 1 and wt == 2:
                bkt = _bucket(v)
                if bkt: buckets.append(bkt)
            elif fn == 2 and wt == 2:
                try: name = v.decode()
                except: pass
        return {"name": name, "buckets": buckets}

    outer = next((v for fn, wt, v in _fields(data) if fn == 1 and wt == 2), None)
    if not outer:
        return None
    groups = [_group(v) for fn, wt, v in _fields(outer) if fn == 2 and wt == 2]
    if not groups:
        return None

    result: dict = {}
    for grp in groups:
        nl = grp["name"].lower()
        key = "gemini" if "gemini" in nl else ("claude_gpt" if ("claude" in nl or "gpt" in nl) else None)
        if key is None:
            continue
        wk = next((b for b in grp["buckets"] if "weekly" in b.get("period", "")), None)
        fh = next((b for b in grp["buckets"] if "5h" in b.get("period", "")), None)
        result[key] = {
            "group_name":      grp["name"],
            "weekly_pct":      (wk.get("remaining", 0.0) * 100) if wk else None,
            "weekly_reset_ts": wk.get("reset_ts") if wk else None,
            "weekly_msg":      wk.get("msg", "") if wk else "",
            "weekly_hit":      wk.get("is_hit", False) if wk else False,
            "fiveh_pct":       (fh.get("remaining", 0.0) * 100) if fh else None,
            "fiveh_reset_ts":  fh.get("reset_ts") if fh else None,
            "fiveh_msg":       fh.get("msg", "") if fh else "",
            "fiveh_hit":       fh.get("is_hit", False) if fh else False,
        }
    return result or None


def _local_listen_ports() -> set[int]:
    """All 127.0.0.1 LISTEN ports, NOT filtered by pid.

    Inside a headless MCP server psutil often returns conn.pid == None, so any
    pid-filtered scan (like _listen_ports) drops every port. Diffing the full
    set before/after a spawn is robust to that — this is why the quota path
    can't reuse _find_existing_grpc_port's pid-based discovery.
    """
    import psutil
    try:
        return {c.laddr.port for c in psutil.net_connections(kind="inet")
                if c.status == "LISTEN" and c.laddr.ip == "127.0.0.1"}
    except Exception:
        return set()


def _spawn_agy_hidden() -> tuple | None:
    """Spawn a bare `agy` on a fresh hidden desktop. Returns (hProcess, hThread,
    hdesk, pid) or None.

    The full `agy` (unlike the warm ConPTY agy) boots its language server, which
    binds the gRPC port the quota RPC needs. Its MCP-fleet children land on the
    off-screen desktop, so nothing flashes on the real desktop. Caller must kill
    the process tree and CloseDesktop.
    """
    name = f"agy_quota_{os.getpid()}_{int(time.time()*1000) % 100000}"
    hdesk = ctypes.windll.user32.CreateDesktopW(name, None, None, 0, 0x01FF, None)
    if not hdesk:
        return None
    si = _STARTUPINFOW(); si.cb = ctypes.sizeof(si); si.lpDesktop = name; si.dwFlags = 0
    pi = _PROCESS_INFORMATION()
    cmd_buf = ctypes.create_unicode_buffer(f'"{AGY_BIN}"')
    ok = _k32.CreateProcessW(None, cmd_buf, None, None, False,
                             _CREATE_NO_WINDOW, None, None,
                             ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        ctypes.windll.user32.CloseDesktop(hdesk)
        return None
    return pi.hProcess, pi.hThread, hdesk, pi.dwProcessId


def _query_quota_rpc(grpc_port: int, cert_pem: str, intercept: bool) -> dict | None:
    creds = grpc.ssl_channel_credentials(root_certificates=cert_pem.encode())
    opts = [("grpc.ssl_target_name_override", "localhost"),
            ("grpc.default_authority", "localhost")]
    chan = grpc.secure_channel(f"127.0.0.1:{grpc_port}", creds, options=opts)
    if intercept:
        chan = _maybe_intercept(chan)
    try:
        stub = chan.unary_unary(
            "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary",
            request_serializer=bytes, response_deserializer=bytes,
        )
        resp: bytes = stub(b"", timeout=10)
    except Exception:
        return None
    finally:
        chan.close()
    return _parse_quota_proto(resp)


def get_quota_summary() -> dict | None:
    """Fetch Weekly/Five-Hour group quota from agy's gRPC language server.

    Reuse an already-running, discoverable server (e.g. the Antigravity IDE) if
    present. Otherwise cold-boot a full `agy` on a hidden desktop and find its
    gRPC port by diffing all local LISTEN ports before/after the spawn. This is
    the approach that actually works headless: the warm ConPTY agy never binds a
    discoverable port, and pid-filtered port discovery fails when psutil returns
    pid == None inside the MCP server. The hidden desktop keeps the boot flash-
    free; the spawned tree is killed as soon as the quota is read.
    """
    if grpc is None or not os.path.isfile(AGY_BIN):
        return None

    # 1. Reuse a discoverable existing server (IDE language_server / running agy).
    grpc_port, cert_pem = _find_existing_grpc_port()
    if grpc_port is not None:
        return _query_quota_rpc(grpc_port, cert_pem, intercept=True)

    # 2. Cold-boot a full agy on a hidden desktop; port-diff to find its gRPC port.
    before = _local_listen_ports()
    spawned = _spawn_agy_hidden()
    if spawned is None:
        return None
    hproc, hthread, hdesk, apid = spawned
    try:
        grpc_port = None
        deadline = time.time() + 20.0
        while time.time() < deadline:
            time.sleep(0.5)
            new = _local_listen_ports() - before
            if len(new) >= 2:            # agy binds ≥2 ports; gRPC is the lower one
                grpc_port = min(new)
                break
        if grpc_port is None:
            return None

        time.sleep(4.0)  # OAuth auth completes asynchronously inside agy
        ssl_ctx = _ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = _ssl.CERT_NONE
        try:
            with _sock.create_connection(("127.0.0.1", grpc_port), timeout=5) as s:
                with ssl_ctx.wrap_socket(s, server_hostname="localhost") as ts:
                    cert_pem = _ssl.DER_cert_to_PEM_cert(ts.getpeercert(binary_form=True))
        except Exception:
            return None

        return _query_quota_rpc(grpc_port, cert_pem, intercept=False)
    finally:
        # Kill the whole agy tree (incl. MCP-fleet children) so nothing lingers.
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(apid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=_CREATE_NO_WINDOW)
        except Exception:
            pass
        for h in (hthread, hproc):
            try: _k32.CloseHandle(h)
            except Exception: pass
        try: ctypes.windll.user32.CloseDesktop(hdesk)
        except Exception: pass


# ---------------------------------------------------------------------------
# Context stats — used by TUI Content panel
# ---------------------------------------------------------------------------

_CONTEXT_LIMITS: dict[str, int] = {
    "claude": 200_000,
    "gpt": 128_000,
}


def _model_context_limit(model_name: str) -> int:
    ml = (model_name or "").lower()
    for key, limit in _CONTEXT_LIMITS.items():
        if key in ml:
            return limit
    return 1_048_576  # Gemini default


def get_live_conversation_id() -> str | None:
    """Return the best conversation_id to show in the Content panel.

    Priority:
      1. A gRPC-detected interactive session whose .db has gen_metadata
         (user has already sent at least one prompt)
      2. The most recently modified .db that has gen_metadata
         (covers headless agy-mcp sessions and past interactive sessions)
    A gRPC session with an empty .db is skipped — it's a fresh session
    with no context yet, which is less useful than a session with real data.
    """
    def _has_gen_metadata(cid: str) -> bool:
        path = os.path.join(CONV_DIR, cid + ".db")
        if not os.path.isfile(path):
            return False
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                count = con.execute("SELECT COUNT(*) FROM gen_metadata").fetchone()[0]
                return count > 0
            finally:
                con.close()
        except Exception:
            return False

    # 1. Check gRPC interactive sessions (prefer ones with real data)
    if grpc is not None:
        for port in _listen_ports(_agy_pids()):
            try:
                ch = _grpc_channel(port)
            except Exception:
                continue
            try:
                cid = _active_conversation(ch, None)
                if cid and _has_gen_metadata(cid):
                    return cid
            except Exception:
                pass
            finally:
                try:
                    ch.close()
                except Exception:
                    pass

    # 2. Fall back to most recently modified .db with gen_metadata
    for path in sorted(
        glob.glob(os.path.join(CONV_DIR, "*.db")),
        key=os.path.getmtime, reverse=True,
    ):
        cid = os.path.splitext(os.path.basename(path))[0]
        if _has_gen_metadata(cid):
            return cid

    return None


def _parse_gen_metadata_tokens(data: bytes) -> dict:
    """Extract real token counts from gen_metadata protobuf blob.

    Path: top.f1.f4 → token struct with fields:
      f2 = prompt tokens (non-cached)
      f3 = step token count
      f5 = cached tokens
    Total context used = f2 + f5 (from latest row).
    """
    def get_field_bytes(buf: bytes, target_fn: int) -> bytes | None:
        i = 0
        while i < len(buf):
            try:
                tag, i = _varint(buf, i)
            except Exception:
                break
            fn, wt = tag >> 3, tag & 7
            if wt == 0:
                _, i = _varint(buf, i)
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                ln, i2 = _varint(buf, i)
                chunk = buf[i2:i2 + ln]
                i = i2 + ln
                if fn == target_fn:
                    return chunk
            else:
                break
        return None

    def parse_varints(buf: bytes) -> dict:
        result: dict = {}
        i = 0
        while i < len(buf):
            try:
                tag, i = _varint(buf, i)
            except Exception:
                break
            fn, wt = tag >> 3, tag & 7
            if wt == 0:
                v, i = _varint(buf, i)
                result[fn] = v
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                ln, i2 = _varint(buf, i)
                i = i2 + ln
            else:
                break
        return result

    f1 = get_field_bytes(data, 1)
    if f1 is None:
        return {}
    f4 = get_field_bytes(f1, 4)
    if f4 is None:
        return {}
    return parse_varints(f4)


def get_context_stats(conv_id: str | None = None) -> dict:
    """Return context usage stats for the active or most recent conversation.

    Priority:
      1. conv_id explicitly provided
      2. Live agy session via gRPC (get_live_conversation_id)
      3. Most recently modified .db file (fallback)

    Token counts are real values from gen_metadata (agy's actual tokenizer).
    Total context = latest row's f2 (prompt tokens) + f5 (cached tokens).
    Breakdown by step type uses each row's f3 (step token count).
    """
    live = False
    if conv_id is None:
        conv_id = get_live_conversation_id()
        if conv_id:
            live = True

    if conv_id:
        path = os.path.join(CONV_DIR, conv_id + ".db")
    else:
        dbs = sorted(
            glob.glob(os.path.join(CONV_DIR, "*.db")),
            key=os.path.getmtime, reverse=True,
        )
        if not dbs:
            return {"error": "no conversations found"}
        path = dbs[0]
        conv_id = os.path.splitext(os.path.basename(path))[0]

    if not os.path.isfile(path):
        return {"error": f"conversation not found: {conv_id}"}

    model = default_model()
    context_limit = _model_context_limit(model)

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            step_types = dict(con.execute(
                "SELECT idx, step_type FROM steps"
            ).fetchall())
            gen_rows = con.execute(
                "SELECT idx, data FROM gen_metadata ORDER BY idx"
            ).fetchall()
        finally:
            con.close()
    except Exception as e:
        return {"error": f"db read failed: {e}"}

    if not gen_rows:
        # Fresh session — no generation yet, matches agy /context showing 0 tokens
        return {
            "conversation_id": conv_id,
            "live": live,
            "model": model,
            "context_limit": context_limit,
            "user_tokens": 0,
            "model_tokens": 0,
            "tool_tokens": 0,
            "total_tokens": 0,
            "pct_used": 0.0,
        }

    # Per-step token counts for breakdown (f3 = step token count)
    user_tokens = model_tokens = tool_tokens = 0
    last_fields: dict = {}
    for idx, data in gen_rows:
        if not data:
            continue
        fields = _parse_gen_metadata_tokens(data)
        if not fields:
            continue
        last_fields = fields
        st = step_types.get(idx)
        f3 = fields.get(3, 0)
        if st == 14:
            user_tokens += f3
        elif st == 15:
            model_tokens += f3
        elif st == 33:
            tool_tokens += f3

    # Total context = latest row's f2 + f5
    total_tokens = last_fields.get(2, 0) + last_fields.get(5, 0)

    # Rescale breakdown proportionally to match total
    raw_sum = user_tokens + model_tokens + tool_tokens
    if raw_sum > 0 and total_tokens > 0:
        scale = total_tokens / raw_sum
        user_tokens = int(user_tokens * scale)
        model_tokens = int(model_tokens * scale)
        tool_tokens = int(tool_tokens * scale)

    return {
        "conversation_id": conv_id,
        "live": live,
        "model": model,
        "context_limit": context_limit,
        "user_tokens": user_tokens,
        "model_tokens": model_tokens,
        "tool_tokens": tool_tokens,
        "total_tokens": total_tokens,
        "pct_used": total_tokens / context_limit * 100 if context_limit else 0.0,
    }


# ---------------------------------------------------------------------------
# Tier B — SQLite conversation management
# ---------------------------------------------------------------------------

def _first_user_prompt(rows) -> str | None:
    for _idx, st, payload in rows:
        if st == 14 and payload:
            f2 = [s for f, s in _strings(payload) if f == 2]
            if f2:
                return max(f2, key=len).strip()
    return None


def list_conversations(limit: int = 20) -> list[dict]:
    """List non-empty conversations newest-first.

    Each item: {id, title, user_turns, modified, db_bytes}.
    """
    items = []
    for path in glob.glob(os.path.join(CONV_DIR, "*.db")):
        rows = _rows(path)
        if not rows:
            continue
        user_turns = sum(1 for _i, st, _p in rows if st == 14)
        title = _first_user_prompt(rows) or "(no prompt)"
        items.append({
            "id": os.path.splitext(os.path.basename(path))[0],
            "title": title[:120],
            "user_turns": user_turns,
            "modified": os.path.getmtime(path),
            "db_bytes": os.path.getsize(path),
        })
    items.sort(key=lambda c: c["modified"], reverse=True)
    return items[:limit]


def read_conversation(conv_id: str) -> list[dict]:
    """Reconstruct a conversation as a list of {role, text} turns."""
    conv_id = conv_id[:-3] if conv_id.endswith(".db") else conv_id
    path = os.path.join(CONV_DIR, conv_id + ".db")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no conversation db for id {conv_id!r}")

    turns = []
    pending = []

    def flush():
        if pending:
            turns.append({"role": "assistant", "text": max(pending, key=len).strip()})
            pending.clear()

    for _idx, st, payload in _rows(path):
        fields = _strings(payload) if payload else []
        if st == 14:
            flush()
            f2 = [s for f, s in fields if f == 2]
            if f2:
                turns.append({"role": "user", "text": max(f2, key=len).strip()})
        elif st == 15:
            f1 = [s for f, s in fields if f == 1]
            if f1:
                pending.append(max(f1, key=len))
    flush()
    return turns


def delete_conversation(conv_id: str) -> dict:
    """Physically delete a conversation's .db file. Irreversible."""
    conv_id = conv_id[:-3] if conv_id.endswith(".db") else conv_id
    path = os.path.join(CONV_DIR, conv_id + ".db")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no conversation db for id {conv_id!r}")
    os.remove(path)
    return {"deleted": conv_id}


def format_transcript(conv_id: str) -> str:
    """Human-readable transcript string."""
    lines = []
    for t in read_conversation(conv_id):
        who = "USER" if t["role"] == "user" else "MODEL"
        lines.append(f"### {who}\n{t['text']}")
    return "\n\n".join(lines) if lines else "(empty conversation)"


def fork_conversation(source_conv_id: str) -> dict:
    """/fork — clone a conversation to a new independent copy."""
    source_conv_id = source_conv_id[:-3] if source_conv_id.endswith(".db") else source_conv_id
    src = os.path.join(CONV_DIR, source_conv_id + ".db")
    if not os.path.isfile(src):
        raise FileNotFoundError(f"conversation {source_conv_id!r} not found")
    new_id = str(uuid.uuid4())
    dst = os.path.join(CONV_DIR, new_id + ".db")
    shutil.copy2(src, dst)
    con = sqlite3.connect(dst)
    con.execute("UPDATE trajectory_meta SET cascade_id = ?", (new_id,))
    con.commit(); con.close()
    return {"forked_from": source_conv_id, "new_conversation_id": new_id}


def rewind_conversation(conv_id: str, turns: int = 1) -> dict:
    """/rewind — remove the last N user turns and all their assistant steps."""
    conv_id = conv_id[:-3] if conv_id.endswith(".db") else conv_id
    path = os.path.join(CONV_DIR, conv_id + ".db")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"conversation {conv_id!r} not found")

    rows = _rows(path)
    user_idxs = [idx for idx, st, _ in rows if st == 14]
    if not user_idxs:
        raise ValueError("no user turns found in this conversation")
    if turns >= len(user_idxs):
        raise ValueError(
            f"cannot rewind {turns} turn(s) — only {len(user_idxs)} exist; "
            "rewinding all would leave an empty conversation"
        )
    cut_idx = user_idxs[-turns]
    con = sqlite3.connect(path)
    deleted = con.execute("DELETE FROM steps WHERE idx >= ?", (cut_idx,)).rowcount
    for tbl in ("gen_metadata", "executor_metadata", "parent_references", "battle_mode_infos"):
        con.execute(f"DELETE FROM {tbl} WHERE idx >= ?", (cut_idx,))
    con.commit(); con.close()
    return {"conversation_id": conv_id, "turns_removed": turns,
            "steps_deleted": deleted, "remaining_turns": len(user_idxs) - turns}


def export_conversation(conv_id: str, output_path: str | None = None) -> dict:
    """/export — write a conversation transcript to a markdown file."""
    conv_id = conv_id[:-3] if conv_id.endswith(".db") else conv_id
    transcript = format_transcript(conv_id)
    turns = len(read_conversation(conv_id))
    if output_path is None:
        output_path = os.path.join(os.getcwd(), conv_id + ".md")
    parent = os.path.dirname(output_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    content = f"# Conversation {conv_id}\n\n{transcript}\n"
    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return {"saved_to": output_path, "turns": turns, "chars": len(content)}


# ---------------------------------------------------------------------------
# Tier C — configuration file read/write
# ---------------------------------------------------------------------------

def _ensure_agy_home() -> None:
    os.makedirs(_AGY_HOME, exist_ok=True)


def read_settings() -> dict:
    """/config — read settings.json."""
    path = os.path.join(_AGY_HOME, "settings.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as e:
        return {"error": str(e)}


def write_settings(settings: dict) -> dict:
    """/config — write settings.json."""
    _ensure_agy_home()
    path = os.path.join(_AGY_HOME, "settings.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2)
        return {"saved_to": path, "keys": list(settings.keys())}
    except Exception as e:
        return {"error": str(e)}


def read_keybindings() -> dict:
    """/keybindings — read keybindings.json."""
    path = os.path.join(_AGY_HOME, "keybindings.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as e:
        return {"error": str(e)}


def write_keybindings(keybindings: dict) -> dict:
    """/keybindings — write keybindings.json."""
    _ensure_agy_home()
    path = os.path.join(_AGY_HOME, "keybindings.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(keybindings, fh, indent=4)
        return {"saved_to": path, "actions": len(keybindings)}
    except Exception as e:
        return {"error": str(e)}


def list_skills() -> dict:
    """/skills — list .md skill files under agy home."""
    try:
        skills = sorted(
            os.path.relpath(p, _AGY_HOME)
            for p in glob.glob(os.path.join(_AGY_HOME, "**", "*.md"), recursive=True)
        )
        return {"skills": skills, "count": len(skills)}
    except Exception as e:
        return {"error": str(e)}


def read_mcp_config() -> dict:
    """/mcp — read mcp.json."""
    path = os.path.join(_AGY_HOME, "mcp.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as e:
        return {"error": str(e)}


def write_mcp_config(config: dict) -> dict:
    """/mcp — write mcp.json."""
    _ensure_agy_home()
    path = os.path.join(_AGY_HOME, "mcp.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2)
        return {"saved_to": path, "servers": list(config.get("mcpServers", {}).keys())}
    except Exception as e:
        return {"error": str(e)}


def read_statusline_config() -> dict:
    """/statusline — read statusline.yaml."""
    if yaml is None:
        return {"error": "pyyaml not installed"}
    path = os.path.join(_AGY_HOME, "statusline.yaml")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception as e:
        return {"error": str(e)}


def write_statusline_config(config: dict) -> dict:
    """/statusline — write statusline.yaml."""
    if yaml is None:
        return {"error": "pyyaml not installed"}
    _ensure_agy_home()
    path = os.path.join(_AGY_HOME, "statusline.yaml")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            yaml.dump(config, fh, default_flow_style=False, allow_unicode=True)
        return {"saved_to": path, "keys": list(config.keys())}
    except Exception as e:
        return {"error": str(e)}


def list_hooks() -> dict:
    """/hooks — list hook scripts in agy home."""
    hooks_dir = os.path.join(_AGY_HOME, "hooks")
    hooks_list = []
    if os.path.isdir(hooks_dir):
        for fname in os.listdir(hooks_dir):
            path = os.path.join(hooks_dir, fname)
            if os.path.isfile(path):
                hooks_list.append({
                    "name": fname,
                    "executable": os.access(path, os.X_OK),
                    "size": os.path.getsize(path),
                    "path": path,
                })
    return {"hooks": sorted(hooks_list, key=lambda h: h["name"]), "count": len(hooks_list)}


def read_hook_script(hook_name: str) -> dict:
    """/hooks — read a specific hook script."""
    path = os.path.join(_AGY_HOME, "hooks", hook_name)
    if not os.path.isfile(path):
        return {"error": f"hook not found: {hook_name}"}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return {"content": fh.read(), "path": path, "executable": os.access(path, os.X_OK)}
    except Exception as e:
        return {"error": str(e)}


def write_hook_script(hook_name: str, content: str, executable: bool = True) -> dict:
    """/hooks — write or update a hook script."""
    _ensure_agy_home()
    hooks_dir = os.path.join(_AGY_HOME, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    path = os.path.join(hooks_dir, hook_name)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        if executable and hasattr(stat, "S_IXUSR"):
            st = os.stat(path)
            os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return {"saved_to": path, "executable": os.access(path, os.X_OK)}
    except Exception as e:
        return {"error": str(e)}


def get_config_info() -> dict:
    """Unified summary of all configuration state."""
    settings = read_settings()
    keybindings = read_keybindings()
    mcp = read_mcp_config()
    statusline = read_statusline_config()
    return {
        "settings": {
            "file": os.path.join(_AGY_HOME, "settings.json"),
            "exists": os.path.isfile(os.path.join(_AGY_HOME, "settings.json")),
            "keys": list(settings.keys()) if isinstance(settings, dict) and "error" not in settings else [],
            "current_model": settings.get("model", "(not set)") if isinstance(settings, dict) else None,
        },
        "keybindings": {
            "file": os.path.join(_AGY_HOME, "keybindings.json"),
            "exists": os.path.isfile(os.path.join(_AGY_HOME, "keybindings.json")),
            "actions": len(keybindings) if isinstance(keybindings, dict) and "error" not in keybindings else 0,
        },
        "mcp": {
            "file": os.path.join(_AGY_HOME, "mcp.json"),
            "exists": os.path.isfile(os.path.join(_AGY_HOME, "mcp.json")),
            "servers": list(mcp.get("mcpServers", {}).keys()) if isinstance(mcp, dict) and "error" not in mcp else [],
        },
        "statusline": {
            "file": os.path.join(_AGY_HOME, "statusline.yaml"),
            "exists": os.path.isfile(os.path.join(_AGY_HOME, "statusline.yaml")),
            "keys": list(statusline.keys()) if isinstance(statusline, dict) and "error" not in statusline else [],
        },
        "hooks": list_hooks(),
        "skills": list_skills(),
        "agy_home": _AGY_HOME,
    }


# ---------------------------------------------------------------------------
# Tier D — shell subcommands and file operations
# ---------------------------------------------------------------------------

def show_diff(path: str | None = None, working_dir: str | None = None) -> str:
    """/diff — show git diff for the workspace or a specific path."""
    working_dir = working_dir or os.getcwd()
    if path:
        path = os.path.normpath(path)
        if not os.path.exists(path):
            return f"error: path not found: {path!r}"
    try:
        cmd = ["git", "diff"]
        if path:
            cmd.append(path)
        result = subprocess.run(cmd, cwd=working_dir, capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return f"git error:\n{result.stderr}"
        return result.stdout or "(no changes)"
    except subprocess.TimeoutExpired:
        return "git diff timed out (>10s)"
    except FileNotFoundError:
        return "error: git not found in PATH"
    except Exception as e:
        return f"error: {e}"


def open_path(path: str) -> dict:
    """/open — open a file or directory in the system default application."""
    path = os.path.normpath(path)
    if not os.path.exists(path):
        return {"error": f"path not found: {path!r}"}
    try:
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.run(["open", path], check=True, timeout=5)
        else:
            subprocess.run(["xdg-open", path], check=True, timeout=5)
        return {"opened": os.path.abspath(path), "status": "success"}
    except Exception as e:
        return {"error": str(e)}


def logout() -> dict:
    """/logout — delete OAuth credentials and clear auth state.

    agy 1.1.x stores its token in the Windows Credential Manager entry
    ``gemini:antigravity`` (shared with the Antigravity IDE), not in a file —
    so deleting that entry is what actually logs the user out. The legacy file
    paths below are kept for older builds and are harmless if absent.
    """
    deleted = []; errors = []

    # Primary (agy 1.1.x): Windows Credential Manager token.
    try:
        import win32cred
        try:
            win32cred.CredDelete("gemini:antigravity", win32cred.CRED_TYPE_GENERIC)
            deleted.append("cred:gemini:antigravity")
        except Exception as e:
            # ERROR_NOT_FOUND (1168) just means no stored token — not an error.
            if getattr(e, "winerror", None) != 1168:
                errors.append(f"cred:gemini:antigravity: {e}")
    except ImportError:
        errors.append("win32cred unavailable (pywin32 not installed)")

    # Legacy file-based tokens (older agy / gcloud ADC).
    token_paths = [
        os.path.join(_AGY_HOME, "auth.json"),
        os.path.join(_HOME, ".config", "gcloud", "application_default_credentials.json"),
        os.path.join(_HOME, ".config", "gcloud", "credentials.json"),
    ]
    for p in token_paths:
        if os.path.isfile(p):
            try: os.remove(p); deleted.append(p)
            except Exception as e: errors.append(f"{p}: {e}")
        elif os.path.isdir(p):
            try: shutil.rmtree(p); deleted.append(p)
            except Exception as e: errors.append(f"{p}: {e}")
    if deleted:
        return {"deleted": deleted, "status": "success"}
    elif errors:
        return {"error": "; ".join(errors)}
    return {"status": "no credentials found to delete"}


# ---------------------------------------------------------------------------
# Tier E — gRPC attach to a running agy session
# ---------------------------------------------------------------------------

_SVC = "/exa.language_server_pb.LanguageServerService"
_UUID_RE = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CMD_JSON_RE = re.compile(r'\{[^{}]*"CommandLine"[^{}]*\}')


def _agy_pids() -> list[int]:
    import psutil
    pids = []
    for p in psutil.process_iter(attrs=["pid", "name", "exe"]):
        try:
            name = p.info["name"]
            if name:
                name_lower = name.lower()
                if "agy" in name_lower or "antigravity" in name_lower:
                    pids.append(p.info["pid"])
                elif "language_server" in name_lower:
                    # The IDE's gRPC server runs as language_server.exe; only
                    # accept it when it lives under an antigravity install dir.
                    exe = (p.info.get("exe") or "").lower()
                    if "antigravity" in exe:
                        pids.append(p.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return pids


def _listen_ports(pids: list[int]) -> list[int]:
    if not pids:
        return []
    import psutil
    pid_set = set(pids)
    ports = set()
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.status == "LISTEN" and conn.laddr.ip == "127.0.0.1" and conn.pid in pid_set:
                ports.add(conn.laddr.port)
    except Exception:
        pass
    return sorted(ports)


def _csrf_token() -> str | None:
    """Return the --csrf_token of a running antigravity language server, if any.

    The IDE's language_server.exe requires this header on every gRPC call;
    the agy CLI's embedded server does not use one.
    ponytail: if several language servers run at once we return the first
    token found, which may not match the port we attach to; fix by mapping
    pid->port->token if that ever happens in practice.
    """
    import psutil
    for pid in _agy_pids():
        try:
            cmd = psutil.Process(pid).cmdline()
        except Exception:
            continue
        for i, arg in enumerate(cmd):
            if arg == "--csrf_token" and i + 1 < len(cmd):
                return cmd[i + 1]
            if arg.startswith("--csrf_token="):
                return arg.split("=", 1)[1]
    return None


def _maybe_intercept(channel):
    """Wrap a channel so every call carries the CSRF header, when one exists."""
    token = _csrf_token()
    if not token:
        return channel

    class _Csrf(grpc.UnaryUnaryClientInterceptor, grpc.UnaryStreamClientInterceptor):
        def _inject(self, d):
            md = list(d.metadata or []) + [("x-codeium-csrf-token", token)]
            return d._replace(metadata=md)

        def intercept_unary_unary(self, cont, d, req):
            return cont(self._inject(d), req)

        def intercept_unary_stream(self, cont, d, req):
            return cont(self._inject(d), req)

    return grpc.intercept_channel(channel, _Csrf())


def _grpc_channel(port: int):
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False; ctx.verify_mode = _ssl.CERT_NONE
    with _sock.create_connection(("127.0.0.1", port), timeout=5) as s:
        with ctx.wrap_socket(s, server_hostname="localhost") as ts:
            cert_pem = _ssl.DER_cert_to_PEM_cert(ts.getpeercert(binary_form=True))
    creds = grpc.ssl_channel_credentials(root_certificates=cert_pem.encode())
    return _maybe_intercept(grpc.secure_channel(
        f"127.0.0.1:{port}", creds,
        options=[("grpc.ssl_target_name_override", "localhost"),
                 ("grpc.default_authority", "localhost")],
    ))


def _grpc_attach():
    """Return a connected gRPC channel to the running agy session, or None."""
    for port in _listen_ports(_agy_pids()):
        try:
            ch = _grpc_channel(port)
        except Exception:
            continue
        try:
            ch.unary_unary(f"{_SVC}/GetUserStatus",
                           request_serializer=bytes,
                           response_deserializer=bytes)(b"", timeout=8)
            return ch
        except Exception:
            ch.close()
    return None


def _pb_string_field(fn: int, s: str) -> bytes:
    b = s.encode()
    out = bytearray([(fn << 3) | 2])
    n = len(b)
    while True:
        x = n & 0x7F; n >>= 7
        out.append(x | (0x80 if n else 0))
        if not n: break
    return bytes(out) + b


def _active_conversation(ch, conversation_id: str | None) -> str | None:
    if conversation_id:
        return conversation_id
    try:
        resp = ch.unary_unary(f"{_SVC}/GetAllCascadeTrajectories",
                              request_serializer=bytes,
                              response_deserializer=bytes)(b"", timeout=8)
    except Exception:
        return None
    ids = list(dict.fromkeys(m.decode() for m in _UUID_RE.findall(resp)))
    return ids[0] if ids else None


def _state_snapshot(ch, conversation_id: str) -> bytes | None:
    call = ch.unary_stream(f"{_SVC}/StreamAgentStateUpdates",
                           request_serializer=bytes,
                           response_deserializer=bytes)(
        _pb_string_field(1, conversation_id), timeout=8)
    try:
        for msg in call:
            return msg
    except Exception:
        return None
    finally:
        call.cancel()
    return None


def list_tasks(conversation_id: str | None = None) -> dict:
    """/tasks — background shell commands in the live agy session."""
    if grpc is None:
        return {"error": "grpcio not installed"}
    ch = _grpc_attach()
    if ch is None:
        return {"status": "no running agy session found"}
    try:
        cid = _active_conversation(ch, conversation_id)
        if cid is None:
            return {"status": "no active conversation in the running agy session"}
        snap = _state_snapshot(ch, cid)
        if not snap:
            return {"conversation_id": cid, "tasks": []}

        text = snap.decode("latin-1")
        tasks, seen = [], set()
        for m in _CMD_JSON_RE.finditer(text):
            try:
                obj = json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
            cmd = obj.get("CommandLine", "")
            key = (cmd, obj.get("Cwd", ""))
            if key in seen:
                continue
            seen.add(key)
            wait = obj.get("WaitMsBeforeAsync")
            tasks.append({"command": cmd, "cwd": obj.get("Cwd", ""),
                          "summary": obj.get("toolSummary", ""),
                          "action": obj.get("toolAction", ""),
                          "background": bool(wait), "wait_ms": wait})
        return {"conversation_id": cid, "tasks": tasks}
    finally:
        ch.close()


def agent_session_state(conversation_id: str | None = None) -> dict:
    """/agents — agent/subagent runtime state of the live agy session."""
    if grpc is None:
        return {"error": "grpcio not installed"}
    ch = _grpc_attach()
    if ch is None:
        return {"status": "no running agy session found"}
    try:
        cid = _active_conversation(ch, conversation_id)
        if cid is None:
            return {"status": "no active conversation in the running agy session"}
        snap = _state_snapshot(ch, cid)
        if not snap:
            return {"conversation_id": cid, "tool_actions": []}

        text = snap.decode("latin-1")
        conv_ids = list(dict.fromkeys(m.decode() for m in _UUID_RE.findall(snap)))
        actions, seen = [], set()
        for m in _CMD_JSON_RE.finditer(text):
            try:
                obj = json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
            pair = (obj.get("toolAction", ""), obj.get("toolSummary", ""))
            if pair == ("", "") or pair in seen:
                continue
            seen.add(pair)
            actions.append({"action": pair[0], "summary": pair[1]})
        return {"conversation_id": cid, "conversation_ids": conv_ids,
                "tool_actions": actions, "snapshot_bytes": len(snap)}
    finally:
        ch.close()


# ---------------------------------------------------------------------------
# Tier F — Windows ConPTY injection for interactive-only slash commands
# ---------------------------------------------------------------------------

def _pty_inject_slash(
    slash_cmd: str,
    wait_startup_s: float = 3.5,
    wait_response_s: float = 8.0,
) -> dict:
    """Start agy in interactive ConPTY mode, inject a slash command, return output."""
    if not os.path.isfile(AGY_BIN):
        return {"error": f"agy not found: {AGY_BIN}"}
    _ensure_console_session()

    res = _conpty_start(f'"{AGY_BIN}"')
    if res is None:
        return {"error": "ConPTY creation failed"}
    hpc, pi, in_write, out_read = res
    chunks, t = _read_pty(out_read)
    pid = pi.dwProcessId

    try:
        time.sleep(wait_startup_s)
        # ESC dismisses autocomplete; Enter then executes the command
        payload = (slash_cmd + "\x1b\r").encode("utf-8")
        written = wintypes.DWORD(0)
        _k32.WriteFile(in_write, payload, len(payload), ctypes.byref(written), None)
        time.sleep(wait_response_s)
    finally:
        _conpty_kill(pid, hpc, pi, in_write, out_read)
        t.join(timeout=3.0)

    raw = b"".join(chunks).decode("utf-8", "replace")
    lines = [ln.strip() for ln in _ANSI.sub("", raw).splitlines() if ln.strip()]
    return {"output": "\n".join(lines), "pid": pid}


def toggle_fast_mode() -> dict:
    """/fast — toggle agy fast/thinking mode."""
    return _pty_inject_slash("/fast", wait_startup_s=3.5, wait_response_s=5.0)


def _debug_model_raw() -> str:
    """Return raw cleaned ConPTY output from the /model picker for debugging."""
    if not os.path.isfile(AGY_BIN):
        return f"agy not found: {AGY_BIN}"
    _ensure_console_session()
    res = _conpty_start(f'"{AGY_BIN}"')
    if not res:
        return "ConPTY creation failed"
    hpc, pi, in_write, out_read = res
    chunks, t = _read_pty(out_read)
    pid = pi.dwProcessId
    written = ctypes.c_ulong(0)
    try:
        time.sleep(5.0)
        for ch in b"/model":                  # type slowly so autocomplete keeps up
            _k32.WriteFile(in_write, bytes([ch]), 1, ctypes.byref(written), None)
            time.sleep(0.03)
        time.sleep(1.0)
        _k32.WriteFile(in_write, b"\r", 1, ctypes.byref(written), None)  # open picker
        time.sleep(4.0)
    finally:
        _conpty_kill(pid, hpc, pi, in_write, out_read)
        t.join(timeout=3.0)
    raw = b"".join(chunks).decode("utf-8", "replace")
    clean = _ANSI.sub("", raw)
    clean = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', clean)
    return clean[-3000:] if len(clean) > 3000 else clean


def set_model(model_name: str) -> dict:
    """/model — switch the active model (persists across sessions)."""
    return _pty_inject_slash(f"/model {model_name}", wait_startup_s=3.5, wait_response_s=6.0)


def run_goal(description: str) -> dict:
    """/goal — set an autonomous execution goal."""
    return _pty_inject_slash(f"/goal {description}", wait_startup_s=3.5, wait_response_s=10.0)


def start_planning(description: str = "") -> dict:
    """/planning — kick off a multi-turn planning session."""
    return _pty_inject_slash(f"/planning {description}".rstrip(), wait_startup_s=3.5, wait_response_s=12.0)


def start_schedule(description: str) -> dict:
    """/schedule — set a scheduled/cron task."""
    return _pty_inject_slash(f"/schedule {description}", wait_startup_s=3.5, wait_response_s=8.0)


def start_grill_me() -> dict:
    """/grill-me — start an interactive Q&A alignment session."""
    return _pty_inject_slash("/grill-me", wait_startup_s=3.5, wait_response_s=10.0)


def start_teamwork_preview() -> dict:
    """/teamwork-preview — launch multi-agent teamwork preview."""
    return _pty_inject_slash("/teamwork-preview", wait_startup_s=3.5, wait_response_s=10.0)


def ask_btw(query: str, conversation_id: Optional[str] = None) -> dict:
    """/btw — background side-question, simulated via agy --print."""
    answer, conv_id = ask_agy(query, conversation=conversation_id)
    return {"answer": answer, "conversation_id": conv_id}


if __name__ == "__main__":
    import psutil, time as _t

    # warm process test
    os.environ["AGY_WARM"] = "1"
    print("--- warm process test ---")
    w = _WarmAgy()
    w._boot(default_model())
    print("booted, alive:", w._alive())
    w.close()
    print("closed ok")

    before = {p.pid for p in psutil.process_iter()}
    code, _tail = _hidden_desktop_run([str(AGY_BIN), "--version"])
    after = {p.pid for p in psutil.process_iter()}
    new = [psutil.Process(p).name() for p in after - before if psutil.pid_exists(p)]
    print(f"exit_code={code}, new_procs={new}")

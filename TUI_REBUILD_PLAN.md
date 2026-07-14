# TUI Rebuild Plan — Textual → Ink (Gemi_MCP_V2 template)

Owner decision 2026-07-14: abandon the Textual TUI (`tui.py`). Rebuild the control
panel on the exact stack proven to work on this machine in `D:\AI\Gemi_MCP_V2`:
**Ink 5 (React 18) TUI ↔ HTTP service ↔ Python core**.

## 1. Why the rebuild

The Textual TUI repeatedly presents as "everything dead" on the owner's terminal
even though every underlying function passes headless (Pilot) tests. Interaction
is mouse-dependent, load-once panels mask backend state, and diagnosing
render/input issues inside Textual has burned multiple sessions. The Gemi V2
TUI on the same machine works flawlessly and is keyboard-first — copy what works.

## 2. Template architecture (what Gemi_MCP_V2 does)

| Layer | Gemi V2 | Notes |
|---|---|---|
| Core logic | `Gemi_Engine_V2/engine_*.py` | Python, owns all real work |
| HTTP bridge | `engine_service.py` — FastAPI on `127.0.0.1:18900` | ~40 small REST routes, port in `engine_config.json` |
| TUI client | `tui/engine_client.js` — 65-line fetch wrapper | timeouts, port from config |
| TUI | `tui/app.js` — single-file Ink 5 + React 18 (~2500 lines) | keyboard-driven (`useInput`), tab bar, panes, modals, `React.memo` components |
| Build | `tui/build.mjs` — esbuild, JSX loader, `packages: 'external'` | outputs `dist/app.mjs` |
| Runtime | portable Node in `.node_venv` (no system Node needed) | |
| Launcher | `run.ps1` — ensure service up → build → run TUI | `run.bat` is a 2-line shim |

## 3. Target architecture for AGY_MCP

```
run.bat → run.ps1 ──ensures──> agy_service.py  (FastAPI, 127.0.0.1:18901)
                                    │ imports
                                    ▼
             tui/app.js  ──HTTP──> agy_core.py (unchanged — gRPC attach,
             (Ink 5)                            SQLite, quota, ConPTY)
server.py (FastMCP, unchanged) ────┘
```

- `agy_core.py`, `server.py`, `oauth_login.py` stay as-is. All fixes from
  2026-07-14 (language_server.exe matching, CSRF interceptor) carry over free.
- `tui.py` (Textual) is retired at the end, not deleted until parity is confirmed.
- Port `18901` (Gemi uses 18900), stored in `service_config.json`.

## 4. Service endpoints (agy_service.py, new file)

Thin wrappers over existing `agy_core` functions — no new logic:

| Route | Backs | agy_core call |
|---|---|---|
| `GET /health` | liveness + gRPC attach state | `_find_existing_grpc_port()` |
| `GET /models` | Models pane | `list_models()` |
| `POST /model` | set default model | write settings.json (port from tui.py `_set_selected_model`) |
| `GET /quota` | Quota pane | `get_quota_summary()` |
| `GET /context` | Content pane | `get_context_stats()` |
| `GET /conversations` | Chat History list | `list_conversations()` |
| `GET /conversation/{id}` | Chat History detail | `read_conversation()` |
| `GET /credential` | Home pane | version, email, OAuth status, agy process list (port from tui.py) |
| `POST /login` / `POST /logout` | Home buttons | `oauth_login.py` / `CredDelete` + `reset_warm()` |
| `GET /profile_stats` | Profile Stats pane | existing ProfileStatsPanel data calls |

FastAPI + uvicorn, `pythonw` headless launch, log to `service.log` — all copied
from `engine_service.py`.

## 5. TUI (tui/ dir, new)

Copy Gemi's skeleton, swap the content:

- `tui/package.json` — same deps: `ink@^5`, `react@^18`, `ink-text-input`, esbuild.
- `tui/build.mjs` — copy verbatim.
- `tui/agy_client.js` — copy `engine_client.js`, remap to the routes above.
- `tui/app.js` — same component pattern (Header / MenuBar / panes / ConfirmModal):
  - Tabs: `home | models | quota | content | chats | profile | exit`
    (mirrors the six Textual views; MenuBar + Tab/arrow navigation like Gemi).
  - **Keyboard-first**: ←/→ switch tabs, ↑/↓ select, Enter act, `r` reload —
    no mouse dependency at all.
  - **Poll loop like Gemi's dashboard**: every pane refreshes on a timer
    (5–15 s) via the service — the launch-order trap disappears by design.
  - Models pane: list from `/models`, Enter sets default via `POST /model`,
    `●` marks current.
- Portable Node: reuse Gemi's proven `.node_venv` setup steps in `setup.bat`
  (own copy under `D:\AI\AGY_MCP\.node_venv`; do NOT share Gemi's directory).

## 6. Launcher

- `run.ps1`: copy Gemi's, rename paths/port; keeps the lock-file single-instance
  guard and "service already running" fast path.
- `run.bat`: 2-line shim → `run.ps1` (replaces current python launcher).

## 7. Execution phases (incremental, visual confirm per working agreement)

| Phase | Deliverable | Check |
|---|---|---|
| 0 | git branch `tui-ink-rebuild`; plan review by owner | owner approves |
| 1 | `agy_service.py` + `service_config.json`, all GET routes | `curl` smoke: /health /models /quota return real data with IDE running |
| 2 | `setup.bat` node step + `tui/` skeleton: Header, MenuBar, Home pane | owner screenshot confirm — look/feel matches Gemi |
| 3 | Models pane incl. set-default | owner sets a model; settings.json verified |
| 4 | Quota + Content panes with poll refresh | launch-order test: TUI first, IDE second → panes fill unaided |
| 5 | Chats + Profile Stats panes | owner visual confirm |
| 6 | Login/Logout wiring (`POST /login|/logout`) | logout → login round-trip works |
| 7 | Swap `run.bat`, retire `tui.py`, update README/CLAUDE.md/HANDOFF | final e2e + merge to master |

Each phase ends with a runnable check before the next starts. Phases 2–5 are
where the owner iterates visually ("越精简越好" — keep panes flat, low-chrome).

## 8. Risks / notes

- `mcp[cli]` already pulls in `starlette`/`uvicorn`; FastAPI is one small added
  dep (template consistency beats dep-avoidance here — owner chose the template).
- Ink is keyboard-first; mouse (term-mouse) is optional polish — skip initially.
- The Textual `tui.py` stays untouched on the branch until Phase 7, so there is
  always a fallback panel during the rebuild.
- MCP server (`server.py`) is completely unaffected throughout.

import React, { useState, useEffect, useRef, useCallback } from 'react';
import { render, Box, Text, useInput, useApp, useStdin, useStdout } from 'ink';
import { exec } from 'child_process';
import { promisify } from 'util';
import { agy } from './agy_client.js';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const STATS_FILE = path.resolve(__dirname, '../data/profile_stats.json');

const execAsync = promisify(exec);

// ── Display-width helpers (CJK-aware; copied from Gemi_MCP_V2/tui/app.js) ──────

function displayWidth(str) {
  let w = 0;
  for (const ch of str) {
    const cp = ch.codePointAt(0);
    if (
      (cp >= 0x1100 && cp <= 0x115F) ||
      (cp >= 0x2E80 && cp <= 0x303F) ||
      (cp >= 0x3040 && cp <= 0x33FF) ||
      (cp >= 0x3400 && cp <= 0x4DBF) ||
      (cp >= 0x4E00 && cp <= 0x9FFF) ||
      (cp >= 0xAC00 && cp <= 0xD7AF) ||
      (cp >= 0xF900 && cp <= 0xFAFF) ||
      (cp >= 0xFF00 && cp <= 0xFF60) ||
      (cp >= 0x1F300 && cp <= 0x1F64F)
    ) { w += 2; } else { w += 1; }
  }
  return w;
}

function padEndDisplay(str, targetWidth) {
  const dw = displayWidth(str);
  return dw >= targetWidth ? str : str + ' '.repeat(targetWidth - dw);
}

function padCenterDisplay(str, targetWidth) {
  const dw = displayWidth(str);
  if (dw >= targetWidth) return str;
  const total = targetWidth - dw;
  const left = Math.floor(total / 2);
  return ' '.repeat(left) + str + ' '.repeat(total - left);
}

// ── Constants ─────────────────────────────────────────────────────────────────

const TABS = ['credential', 'models', 'context', 'quota', 'exit'];
const TAB_LABELS = { credential: ' CREDENTIAL ', models: ' MODELS ', context: ' CONTEXT ', quota: ' QUOTA ', exit: ' CLEAN EXIT ' };
const CRED_ACTIONS = ['Log In', 'Log Out', 'Console'];
const MODAL_WIDTH = 58;

// The App renders one connected box-drawing frame directly (see the render
// section); there are no separate bordered sub-panels to stitch together.

// ── Process cleanup (Clean Exit) ──────────────────────────────────────────────

async function killByImageName(name) {
  try { await execAsync(`taskkill /F /IM ${name} /T`); } catch (e) { /* not running */ }
}

async function killAgyServiceProcesses() {
  // Match by command line (agy_service.py) — python/pythonw is shared by every
  // other MCP server on this machine, so image-name matching would be too broad.
  const cmd = `powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*agy_service.py*' } | Select-Object -ExpandProperty ProcessId"`;
  try {
    const { stdout } = await execAsync(cmd, { encoding: 'utf8' });
    const pids = stdout.trim().split(/\r?\n/).map(s => parseInt(s.trim(), 10)).filter(n => !isNaN(n));
    await Promise.all(pids.map(pid => execAsync(`taskkill /F /PID ${pid} /T`).catch(() => {})));
  } catch (e) { /* none found */ }
}

// ── App ───────────────────────────────────────────────────────────────────────

function App() {
  const { exit } = useApp();
  const { isRawModeSupported } = useStdin();
  const { stdout } = useStdout();

  // Terminal dimensions in state so a resize (SIGWINCH) re-renders the layout.
  const [termSize, setTermSize] = useState({ rows: stdout?.rows ?? 24, cols: stdout?.columns ?? 80 });
  useEffect(() => {
    if (!stdout) return;
    const onResize = () => setTermSize({ rows: stdout.rows ?? 24, cols: stdout.columns ?? 80 });
    stdout.on('resize', onResize);
    return () => stdout.off('resize', onResize);
  }, [stdout]);
  const termRows = termSize.rows;
  const termCols = termSize.cols;
  const mainHeight = Math.max(8, termRows - 7);
  const leftPanelWidth = 22;
  // Panels sum to exactly termCols so their outer border aligns with the
  // full-width Header/MenuBar/StatusBar boxes above and below (no -2 slack).
  const rightPanelWidth = Math.max(30, termCols - leftPanelWidth);

  // ── State ──
  const [mode, setMode] = useState('menu');            // 'menu' | 'cred_actions' | 'models_select' | 'context_view' | 'quota_view' | 'exit_confirm' | 'exiting'
  const [activeTab, setActiveTab] = useState('credential');
  const [statusBar, setStatusBar] = useState('Ready.');

  const [serviceStatus, setServiceStatus] = useState('offline');
  const [agyStatus, setAgyStatus] = useState('not attached');

  const [credSelected, setCredSelected] = useState(0);
  const [cred, setCred] = useState(null);
  const [loggedIn, setLoggedIn] = useState(false);

  const [loginBusy, setLoginBusy] = useState(false);
  const [loginMsg, setLoginMsg] = useState('');

  const [exitConfirmSelected, setExitConfirmSelected] = useState(0);

  const [modelsList, setModelsList] = useState([]);
  const [modelsSelected, setModelsSelected] = useState(0);
  const [modelsDefault, setModelsDefault] = useState('');

  const [contextStats, setContextStats] = useState(null);
  const [quotaData, setQuotaData] = useState(null);
  const [profilesCache, setProfilesCache] = useState({});

  // ── Refs kept in sync with state (read inside the useInput closure) ──
  const modeRef = useRef(mode); useEffect(() => { modeRef.current = mode; }, [mode]);
  const activeTabRef = useRef(activeTab); useEffect(() => { activeTabRef.current = activeTab; }, [activeTab]);
  const credSelectedRef = useRef(credSelected); useEffect(() => { credSelectedRef.current = credSelected; }, [credSelected]);
  const exitConfirmSelectedRef = useRef(exitConfirmSelected); useEffect(() => { exitConfirmSelectedRef.current = exitConfirmSelected; }, [exitConfirmSelected]);
  const loginBusyRef = useRef(loginBusy); useEffect(() => { loginBusyRef.current = loginBusy; }, [loginBusy]);
  const loginPollRef = useRef(null);
  const modelsListRef = useRef(modelsList); useEffect(() => { modelsListRef.current = modelsList; }, [modelsList]);
  const modelsSelectedRef = useRef(modelsSelected); useEffect(() => { modelsSelectedRef.current = modelsSelected; }, [modelsSelected]);

  // ── Data loading ──
  const reloadCredential = useCallback(async () => {
    try {
      const c = await agy.credential();
      setCred(c);
      setLoggedIn(!!c.email && c.email !== '(not signed in)');
    } catch (e) { /* service offline — keep last-known */ }
  }, []);

  useEffect(() => { reloadCredential(); }, [reloadCredential]);

  // Health poll drives the header; re-sync credential when agy attaches.
  const wasAttached = useRef(false);
  useEffect(() => {
    const poll = setInterval(async () => {
      try {
        const h = await agy.health();
        setServiceStatus('online');
        const attached = !!h.grpc_attached;
        setAgyStatus(attached ? 'attached' : 'not attached');
        if (attached && !wasAttached.current) reloadCredential();
        wasAttached.current = attached;
      } catch {
        setServiceStatus('offline');
        setAgyStatus('not attached');
        wasAttached.current = false;
      }
    }, 3000);
    return () => clearInterval(poll);
  }, [reloadCredential]);

  useEffect(() => () => { if (loginPollRef.current) clearInterval(loginPollRef.current); }, []);

  // ── Login flow (backend runs it on a thread; we poll /login/status) ──
  const pollLoginStatus = useCallback(() => {
    if (loginPollRef.current) return;
    loginPollRef.current = setInterval(async () => {
      try {
        const s = await agy.loginStatus();
        const last = s.log?.length ? s.log[s.log.length - 1] : 'Waiting for the browser (Allow + Copy the code)…';
        const clean = last.replace(/\[\/?\w+\]/g, '');
        setLoginMsg(clean);
        setStatusBar(clean);
        if (s.done) {
          clearInterval(loginPollRef.current);
          loginPollRef.current = null;
          setLoginBusy(false);
          const finalMsg = s.success ? 'Login complete!' : (clean || 'Login failed.');
          setLoginMsg(finalMsg);
          setStatusBar(finalMsg);
          reloadCredential();
        }
      } catch (e) {
        clearInterval(loginPollRef.current);
        loginPollRef.current = null;
        setLoginBusy(false);
        setStatusBar(`Login status check failed: ${e.message}`);
      }
    }, 1000);
  }, [reloadCredential]);

  const doCredAction = useCallback(async (idx) => {
    const action = CRED_ACTIONS[idx];
    if (action === 'Log In') {
      if (loginBusyRef.current) return;
      setLoginBusy(true);
      setLoginMsg('Starting login — a browser window should open for Google OAuth…');
      setStatusBar('Starting login…');
      try {
        const r = await agy.login();
        if (r.started === false) setLoginMsg('Login already in progress.');
        pollLoginStatus();
      } catch (e) {
        setLoginBusy(false);
        setStatusBar(`Failed to start login: ${e.message}`);
      }
    } else if (action === 'Log Out') {
      try {
        setLoginBusy(true); setLoginMsg('Logging out…'); setStatusBar('Logging out…');
        await agy.logout();
        setLoginBusy(false); setLoginMsg('Logged out.'); setStatusBar('Logged out.');
        reloadCredential();
      } catch (e) {
        setLoginBusy(false); setStatusBar(`Logout failed: ${e.message}`);
      }
    } else if (action === 'Console') {
      try {
        await agy.console();
        setStatusBar('agy console launched.');
      } catch (e) {
        setStatusBar(`Console launch failed: ${e.message}`);
      }
    }
  }, [pollLoginStatus, reloadCredential]);

  // ── Models tab ──
  const loadModels = useCallback(async () => {
    try {
      const r = await agy.models();
      const list = r.models ?? [];
      setModelsList(list);
      const sel = r.selected ?? '';
      setModelsDefault(sel);
      const idx = list.indexOf(sel);
      setModelsSelected(idx >= 0 ? idx : 0);
    } catch (e) {
      setStatusBar(`Failed to load models: ${e.message}`);
    }
  }, []);

  const doSetModel = useCallback(async () => {
    const list = modelsListRef.current;
    const idx = modelsSelectedRef.current;
    if (!list.length) return;
    const name = list[idx];
    try {
      await agy.setModel(name);
      setModelsDefault(name);
      reloadCredential();
      setStatusBar(`Default model set: ${name}`);
    } catch (e) {
      setStatusBar(`Failed to set model: ${e.message}`);
    }
  }, [reloadCredential]);

  // ── Context tab ──
  const loadContext = useCallback(async () => {
    try {
      const d = await agy.context();
      if (d.error) {
        setContextStats({ error: d.error });
        setStatusBar(`Context: ${d.error}`);
      } else {
        setContextStats(d);
        setStatusBar(`Context loaded (${Math.round(d.pct_used ?? 0)}% used).`);
      }
    } catch (e) {
      setContextStats({ error: e.message });
      setStatusBar(`Failed to load context: ${e.message}`);
    }
  }, []);

  // ── Quota tab ──
  const loadQuota = useCallback(async () => {
    // Always load the on-disk cache first (historic accounts).
    let cache = {};
    try { if (fs.existsSync(STATS_FILE)) cache = JSON.parse(fs.readFileSync(STATS_FILE, 'utf8')); } catch { /* ignore */ }
    setProfilesCache(cache);
    try {
      const r = await agy.quota();
      if (r.quota) {
        const g = r.quota.gemini || {}, c = r.quota.claude_gpt || {};
        const email = (cred?.email) ? cred.email : null;
        if (email) {
          cache = { ...cache, [email]: {
            last_updated: Math.floor(Date.now() / 1000),
            gemini_weekly_pct: g.weekly_pct ?? null, gemini_weekly_reset_ts: g.weekly_reset_ts ?? null,
            gemini_fiveh_pct: g.fiveh_pct ?? null,  gemini_fiveh_reset_ts: g.fiveh_reset_ts ?? null,
            claude_weekly_pct: c.weekly_pct ?? null, claude_weekly_reset_ts: c.weekly_reset_ts ?? null,
            claude_fiveh_pct: c.fiveh_pct ?? null,  claude_fiveh_reset_ts: c.fiveh_reset_ts ?? null,
          } };
          setProfilesCache(cache);
          try { fs.mkdirSync(path.dirname(STATS_FILE), { recursive: true }); fs.writeFileSync(STATS_FILE, JSON.stringify(cache, null, 2)); } catch { /* ignore */ }
        }
        setQuotaData(r.quota);
        setStatusBar('Quota loaded.');
      } else {
        setQuotaData({ unavailable: true });
        setStatusBar('Quota unavailable (showing cached).');
      }
    } catch (e) {
      setQuotaData({ unavailable: true });
      setStatusBar(`Failed to load quota: ${e.message}`);
    }
  }, [cred]);

  // ── Clean exit ──
  const doCleanExit = useCallback(async () => {
    setMode('exiting');
    setStatusBar('Killing agy / Antigravity / agy_service processes…');
    try {
      await killByImageName('agy.exe');
      await killByImageName('Antigravity.exe');
      await killAgyServiceProcesses();
    } catch (e) { /* best-effort */ }
    exit();
    process.exit(0);
  }, [exit]);

  // ── Keyboard ──
  useInput((char, key) => {
    const m = modeRef.current;

    // Global quit
    if (char === 'q' || (key.ctrl && char === 'c')) {
      if (m === 'exiting') return;
      exit(); process.exit(0); return;
    }

    if (m === 'exiting') return;

    // Clean Exit confirmation modal
    if (m === 'exit_confirm') {
      if (key.leftArrow || key.rightArrow) setExitConfirmSelected(s => (s === 0 ? 1 : 0));
      if (key.escape || key.tab) { setMode('menu'); return; }
      if (key.return) {
        if (exitConfirmSelectedRef.current === 1) doCleanExit();
        else setMode('menu');
      }
      return;
    }

    // Inside the Credential left menu
    if (m === 'cred_actions') {
      if (key.escape || key.tab) { setMode('menu'); return; }
      if (key.upArrow) setCredSelected(s => (s - 1 + CRED_ACTIONS.length) % CRED_ACTIONS.length);
      if (key.downArrow) setCredSelected(s => (s + 1) % CRED_ACTIONS.length);
      if (key.return) doCredAction(credSelectedRef.current);
      return;
    }

    // Inside the Models selection list
    if (m === 'models_select') {
      if (key.escape || key.tab) { setMode('menu'); return; }
      const len = modelsListRef.current.length;
      if (len > 0) {
        if (key.upArrow) setModelsSelected(s => (s - 1 + len) % len);
        if (key.downArrow) setModelsSelected(s => (s + 1) % len);
      }
      if (key.return) doSetModel();
      return;
    }

    // Inside the Context view
    if (m === 'context_view') {
      if (key.escape || key.tab) { setMode('menu'); return; }
      if (char === 'r') loadContext();
      return;
    }

    // Inside the Quota view
    if (m === 'quota_view') {
      if (key.escape || key.tab) { setMode('menu'); return; }
      if (char === 'r') loadQuota();
      return;
    }

    // Top menu bar
    if (m === 'menu') {
      if (key.leftArrow || key.rightArrow) {
        const i = TABS.indexOf(activeTabRef.current);
        const step = key.rightArrow ? 1 : -1;
        setActiveTab(TABS[(i + step + TABS.length) % TABS.length]);
        return;
      }
      if (key.return || key.downArrow) {
        const tab = activeTabRef.current;
        if (tab === 'credential') setMode('cred_actions');
        else if (tab === 'models') { loadModels(); setMode('models_select'); }
        else if (tab === 'context') { loadContext(); setMode('context_view'); }
        else if (tab === 'quota') { loadQuota(); setMode('quota_view'); }
        else if (tab === 'exit') { setExitConfirmSelected(0); setMode('exit_confirm'); }
      }
      return;
    }
  }, { isActive: isRawModeSupported });

  // ── Render: ONE connected frame ─────────────────────────────────────────────
  // Draw the whole panel as a single box-drawing grid with proper junctions
  // (┬ ┴ ├ ┤) instead of stacking independent bordered boxes, which leaves
  // seams and doubled dividers. Fixed-width Boxes keep the vertical bars aligned.
  const inner = Math.max(40, termCols - 2);   // chars between the two outer bars
  const LW = 20;                              // left column content width
  const RW = Math.max(16, inner - LW - 1);    // right column content width

  const R = '─'.repeat(inner);
  const topLine  = '┌' + R + '┐';
  const sepLine  = '├' + R + '┤';
  const sepDown  = '├' + '─'.repeat(LW) + '┬' + '─'.repeat(RW) + '┤';
  const sepUp    = '├' + '─'.repeat(LW) + '┴' + '─'.repeat(RW) + '┤';
  const botLine  = '└' + R + '┘';
  const bar = <Text dimColor>│</Text>;

  const fullRow = (node, key) => (
    <Box key={key}>{bar}<Box width={inner}>{node}</Box>{bar}</Box>
  );
  const splitRow = (l, r, key) => (
    <Box key={key}>{bar}<Box width={LW}>{l}</Box>{bar}<Box width={RW}>{r}</Box>{bar}</Box>
  );

  const defaultModel = (cred?.model ?? modelsDefault) || '…';
  const headerNode = (
    <Box width={inner} justifyContent="space-between">
      <Text> Service: <Text color={serviceStatus === 'online' ? 'green' : 'red'} bold>{serviceStatus}</Text>
        {'    '}agy/IDE: <Text color={agyStatus === 'attached' ? 'green' : 'yellow'} bold>{agyStatus}</Text></Text>
      <Text dimColor>Default: <Text color="white">{defaultModel}</Text> </Text>
    </Box>
  );

  const tabNode = (tab, label) => {
    const isActive = activeTab === tab;
    const isMenu = mode === 'menu';
    const color = isActive ? (isMenu ? 'black' : (tab === 'exit' ? 'red' : 'cyan')) : 'gray';
    const bg = isMenu && isActive ? (tab === 'exit' ? 'red' : 'cyan') : undefined;
    return <Text color={color} backgroundColor={bg} bold={!isMenu && isActive}>{label}</Text>;
  };
  const menuNode = (
    <Text> {tabNode('credential', ' CREDENTIAL ')}  {tabNode('models', ' MODELS ')}  {tabNode('context', ' CONTEXT ')}  {tabNode('quota', ' QUOTA ')}  {tabNode('exit', ' CLEAN EXIT ')}</Text>
  );

  const footerHint = (() => {
    if (mode === 'exiting') return '';
    if (mode === 'exit_confirm') return '← → select · Enter confirm · Esc cancel';
    if (mode === 'menu') return '← → switch · Enter/↓ open · q quit';
    if (activeTab === 'credential') return '↑↓ select · Enter run · Esc back · q quit';
    if (activeTab === 'models')     return '↑↓ select · Enter set default · Esc back · q quit';
    if (activeTab === 'context')    return 'r reload · Esc back · q quit';
    if (activeTab === 'quota')      return 'pct = remaining · r reload · Esc back · q quit';
    if (activeTab === 'exit')       return 'Enter confirm · Esc back · q quit';
    return 'Esc back · q quit';
  })();
  const footerNode = <Text dimColor> {footerHint}</Text>;

  const statusNode = <Text> <Text dimColor>▶</Text> {statusBar}</Text>;

  // Build the vertical stack of rows for the current view.
  const rows = [];
  rows.push(<Text key="t" dimColor>{topLine}</Text>);
  rows.push(fullRow(headerNode, 'h'));
  rows.push(<Text key="s1" dimColor>{sepLine}</Text>);
  rows.push(fullRow(menuNode, 'm'));

  const blank = <Text> </Text>;

  if (activeTab === 'credential' && mode !== 'exit_confirm' && mode !== 'exiting') {
    // Split body: left action menu │ right status + explanation.
    const leftAction = (i) => {
      const label = CRED_ACTIONS[i];
      const sel = mode === 'cred_actions' && credSelected === i;
      return sel
        ? <Text backgroundColor="cyan" color="black">{padEndDisplay(' ' + label, LW)}</Text>
        : <Text> {label}</Text>;
    };
    const left = [leftAction(0), leftAction(1), leftAction(2), blank];

    const action = CRED_ACTIONS[credSelected];
    const explain = action === 'Log In'
      ? (loggedIn
          ? ['Already logged in.', 'Press Enter to run the login flow again.']
          : ['Press Enter to open a browser for Google', 'OAuth. Pick your account, click Allow, then', 'click Copy on the code page.'])
      : action === 'Log Out'
        ? ['Press Enter to delete the stored OAuth', 'credential (gemini:antigravity). You will', 'need to log in again afterward.']
        : ['Press Enter to open agy.exe in its own', 'interactive console window.'];
    const right = [
      <Text bold color="cyan"> Account Status</Text>,
      blank,
      <Text> Version:  {cred?.version ?? '…'}</Text>,
      <Text> Model:    {cred?.model ?? '…'}</Text>,
      <Text> Account:  {loggedIn
        ? <Text color="green">{cred?.email ?? 'logged in'}</Text>
        : <Text color="yellow">not logged in</Text>}</Text>,
      blank,
      <Text bold> {action}</Text>,
      ...explain.map((l) => <Text dimColor> {l}</Text>),
    ];
    if (loginBusy) { right.push(blank, <Text color="yellow"> ▶ {loginMsg}</Text>); }

    const n = Math.max(left.length, right.length, termRows - 10);
    rows.push(<Text key="s2" dimColor>{sepDown}</Text>);
    for (let i = 0; i < n; i++) rows.push(splitRow(left[i] ?? blank, right[i] ?? blank, 'c' + i));
    rows.push(<Text key="s3" dimColor>{sepUp}</Text>);
  } else if (activeTab === 'models' && mode !== 'exit_confirm' && mode !== 'exiting') {
    // Full-width body: models list.
    const body = [];
    if (modelsList.length === 0) {
      body.push(<Text dimColor> No models loaded. Press Enter/↓ on the MODELS tab to fetch.</Text>);
    } else {
      for (let i = 0; i < modelsList.length; i++) {
        const name = modelsList[i];
        const isCursor = mode === 'models_select' && modelsSelected === i;
        const isDefault = name === modelsDefault;
        const prefix = isDefault ? '● ' : '  ';
        const label = prefix + name;
        if (isCursor) {
          body.push(<Text backgroundColor="cyan" color="black">{padEndDisplay(' ' + label, inner)}</Text>);
        } else {
          body.push(<Text> {isDefault ? <Text color="cyan">{label}</Text> : label}</Text>);
        }
      }
      body.push(blank);
    }
    const n = Math.max(body.length, termRows - 10);
    rows.push(<Text key="s2" dimColor>{sepLine}</Text>);
    for (let i = 0; i < n; i++) rows.push(fullRow(body[i] ?? blank, 'ml' + i));
    rows.push(<Text key="s3" dimColor>{sepLine}</Text>);
  } else if (activeTab === 'context' && mode !== 'exit_confirm' && mode !== 'exiting') {
    // Full-width body: context usage view.
    const fmt = (n) => n >= 1_000_000 ? (n / 1e6).toFixed(1) + 'M' : n >= 1000 ? Math.round(n / 1000) + 'K' : String(n);
    const body = [];
    if (!contextStats) {
      body.push(<Text dimColor> Press Enter/↓ to load context usage.</Text>);
    } else if (contextStats.error) {
      body.push(<Text color="red"> {contextStats.error}</Text>);
      body.push(blank);
    } else {
      const d = contextStats;
      const limit = d.context_limit ?? 0;
      const total = d.total_tokens ?? 0;
      const pct = d.pct_used ?? 0;
      const user = d.user_tokens ?? 0;
      const model_t = d.model_tokens ?? 0;
      const tool = d.tool_tokens ?? 0;
      const free = Math.max(0, limit - total);
      const pctOf = (n) => (n / Math.max(limit, 1) * 100).toFixed(1) + '%';
      const liveIndicator = d.live
        ? <Text color="green">● live</Text>
        : <Text dimColor>○ last session</Text>;
      body.push(<Text> <Text bold color="cyan">Context Usage</Text>  {liveIndicator}</Text>);
      body.push(blank);
      body.push(<Text> <Text bold>{d.model ?? '?'}</Text> · {fmt(total)}/{fmt(limit)} tokens ({pct.toFixed(1)}%)</Text>);
      body.push(blank);
      // Token usage grid: 30 cols × 5 rows = 150 cells
      const totalCells = 150;
      const filled = Math.min(totalCells, Math.floor(pct / 100 * totalCells));
      for (let row = 0; row < 5; row++) {
        const cells = [];
        for (let col = 0; col < 30; col++) {
          const idx = row * 30 + col;
          if (idx < filled) {
            cells.push(<Text key={col} color="cyan">■</Text>);
          } else {
            cells.push(<Text key={col} dimColor>□</Text>);
          }
          if (col < 29) cells.push(<Text key={'s' + col}> </Text>);
        }
        body.push(<Text> {cells}</Text>);
      }
      body.push(blank);
      const cid = d.conversation_id ?? '';
      const shortId = cid.length > 8 ? cid.slice(0, 8) + '…' : cid;
      body.push(<Text dimColor> Conversation: {shortId}</Text>);
      body.push(blank);
      body.push(<Text> <Text color="cyan">●</Text> User messages:   {fmt(user).padStart(6)} tokens ({pctOf(user)})</Text>);
      body.push(<Text> <Text color="green">●</Text> Agent responses: {fmt(model_t).padStart(6)} tokens ({pctOf(model_t)})</Text>);
      body.push(<Text> <Text color="yellow">●</Text> Tool calls:      {fmt(tool).padStart(6)} tokens ({pctOf(tool)})</Text>);
      body.push(<Text dimColor> □  Free space:     {fmt(free).padStart(6)} ({pctOf(free)})</Text>);
      body.push(blank);
    }
    const n = Math.max(body.length, termRows - 10);
    rows.push(<Text key="s2" dimColor>{sepLine}</Text>);
    for (let i = 0; i < n; i++) rows.push(fullRow(body[i] ?? blank, 'cx' + i));
    rows.push(<Text key="s3" dimColor>{sepLine}</Text>);
  } else if (activeTab === 'quota' && mode !== 'exit_confirm' && mode !== 'exiting') {
    // Full-width body: quota table view.
    const resetIn = (ts) => { if (!ts) return '—'; const s = ts - Math.floor(Date.now() / 1000); if (s <= 0) return '—'; const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60); return d > 0 ? `${d}d${h}h` : h > 0 ? `${h}h${m}m` : `${m}m`; };
    const metricColor = (pct) => {
      const p = Math.max(0, Math.min(100, pct ?? 100));
      const hx = (n) => Math.round(n).toString(16).padStart(2, '0');
      let r, g;
      if (p >= 50) { const t = (100 - p) / 50; r = 0 + t * 255; g = 200 + t * (136 - 200); }  // green(0,200,0)->orange(255,136,0)
      else         { const t = (50 - p) / 50;  r = 255;         g = 136 + t * (0 - 136); }      // orange(255,136,0)->red(255,0,0)
      return `#${hx(r)}${hx(g)}00`;
    };
    const EMAILW = Math.max(26, Object.keys(profilesCache).reduce((mx, k) => Math.max(mx, displayWidth(k)), 0) + 4);
    const CELLW = 18;
    const cell = (pct, ts) => {
      if (pct == null) return <Text dimColor>{padCenterDisplay('—', CELLW)}</Text>;
      const s = padCenterDisplay(`[${resetIn(ts)}] ${Math.round(pct)}%`, CELLW);
      return <Text color={metricColor(pct)}>{s}</Text>;
    };
    const body = [];
    if (!quotaData && Object.keys(profilesCache).length === 0) {
      body.push(<Text dimColor> Press Enter/↓ to load quota.</Text>);
    } else {
      // Header (group by provider)
      body.push(<Text bold> {padCenterDisplay('profile', EMAILW)}{padCenterDisplay('Gemini', CELLW * 2)}{padCenterDisplay('Claude & GPT', CELLW * 2)}</Text>);
      body.push(<Text dimColor> {padEndDisplay('', EMAILW)}{padCenterDisplay('5 hour', CELLW)}{padCenterDisplay('weekly', CELLW)}{padCenterDisplay('5 hour', CELLW)}{padCenterDisplay('weekly', CELLW)}</Text>);
      body.push(<Text dimColor> {'─'.repeat(Math.min(EMAILW + CELLW * 4, inner - 2))}</Text>);
      const activeEmail = (loggedIn && cred?.email) ? cred.email : null;
      const others = Object.keys(profilesCache).filter((k) => k !== activeEmail && k !== 'not logged in');
      const ordered = (activeEmail ? [activeEmail] : []).concat(others);
      if (ordered.length === 0) {
        body.push(<Text dimColor> No accounts recorded yet — press r to load the current account's quota.</Text>);
      } else {
        for (const em of ordered) {
          const e = profilesCache[em] || {};
          const isActive = em === activeEmail;
          const nameCell = padEndDisplay((isActive ? '● ' : '  ') + em, EMAILW);
          body.push(
            <Text key={em}> {isActive ? <Text color="cyan">{nameCell}</Text> : <Text dimColor>{nameCell}</Text>}{cell(e.gemini_fiveh_pct, e.gemini_fiveh_reset_ts)}{cell(e.gemini_weekly_pct, e.gemini_weekly_reset_ts)}{cell(e.claude_fiveh_pct, e.claude_fiveh_reset_ts)}{cell(e.claude_weekly_pct, e.claude_weekly_reset_ts)}</Text>
          );
        }
      }
      body.push(blank);
    }
    const n = Math.max(body.length, termRows - 10);
    rows.push(<Text key="s2" dimColor>{sepLine}</Text>);
    for (let i = 0; i < n; i++) rows.push(fullRow(body[i] ?? blank, 'qt' + i));
    rows.push(<Text key="s3" dimColor>{sepLine}</Text>);
  } else {
    // Full-width body: Clean Exit hint / confirm / exiting.
    let body;
    if (mode === 'exiting') {
      body = [<Text color="yellow"> Killing processes and exiting…</Text>];
    } else if (mode === 'exit_confirm') {
      body = [
        <Text bold color="red"> Kill all agy, Antigravity and agy_service processes?</Text>,
        <Text dimColor> This guarantees no ghost processes before your next test.</Text>,
        blank,
        <Text> <Text backgroundColor={exitConfirmSelected === 0 ? 'cyan' : undefined} color={exitConfirmSelected === 0 ? 'black' : undefined}> Cancel </Text>
          {'   '}<Text backgroundColor={exitConfirmSelected === 1 ? 'red' : undefined} color={exitConfirmSelected === 1 ? 'black' : undefined}> Kill everything </Text></Text>,
      ];
    } else {
      body = [<Text dimColor> Press Enter to kill all agy + service processes and quit.</Text>];
    }
    const n = Math.max(body.length, termRows - 10);
    rows.push(<Text key="s2" dimColor>{sepLine}</Text>);
    for (let i = 0; i < n; i++) rows.push(fullRow(body[i] ?? blank, 'b' + i));
    rows.push(<Text key="s3" dimColor>{sepLine}</Text>);
  }

  rows.push(fullRow(statusNode, 'st'));
  rows.push(fullRow(footerNode, 'ft'));
  rows.push(<Text key="b" dimColor>{botLine}</Text>);

  return (
    <Box flexDirection="column">
      {!isRawModeSupported && (
        <Text color="red">Keyboard input unavailable — run from a real terminal (double-click run.bat).</Text>
      )}
      {rows}
    </Box>
  );
}

render(<App />);

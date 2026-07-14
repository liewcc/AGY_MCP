import React, { useState, useEffect, useRef, useCallback } from 'react';
import { render, Box, Text, useInput, useApp, useStdin, useStdout } from 'ink';
import { exec } from 'child_process';
import { promisify } from 'util';
import { agy } from './agy_client.js';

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

// ── Constants ─────────────────────────────────────────────────────────────────

const TABS = ['credential', 'exit'];
const TAB_LABELS = { credential: ' CREDENTIAL ', exit: ' CLEAN EXIT ' };
const CRED_ACTIONS = ['Log In', 'Log Out', 'Console'];
const MODAL_WIDTH = 58;

// ── Header ────────────────────────────────────────────────────────────────────

const Header = React.memo(function Header({ serviceStatus, agyStatus }) {
  const svcColor = serviceStatus === 'online' ? 'green' : 'red';
  const agyColor = agyStatus === 'attached' ? 'green' : 'yellow';
  return (
    <Box borderStyle="single" paddingX={1}>
      <Text>Service: <Text color={svcColor} bold>{serviceStatus}</Text></Text>
      <Text>  │  agy/IDE: <Text color={agyColor} bold>{agyStatus}</Text></Text>
    </Box>
  );
});

// ── Menu bar (top tabs) ───────────────────────────────────────────────────────

const MenuBar = React.memo(function MenuBar({ activeTab, mode }) {
  const isMenu = mode === 'menu';
  return (
    <Box flexDirection="row" paddingX={1}>
      {TABS.map((tab, i) => {
        const isActive = activeTab === tab;
        const color = isActive ? (isMenu ? 'black' : (tab === 'exit' ? 'red' : 'cyan')) : 'gray';
        const bg = isMenu && isActive ? (tab === 'exit' ? 'red' : 'cyan') : undefined;
        return (
          <React.Fragment key={tab}>
            <Text color={color} backgroundColor={bg} bold={!isMenu && isActive}>
              {TAB_LABELS[tab]}
            </Text>
            <Text>  </Text>
          </React.Fragment>
        );
      })}
      {isMenu && <Text dimColor>(← → switch · Enter/↓ open · q quit)</Text>}
      {!isMenu && <Text dimColor>(Esc back · q quit)</Text>}
    </Box>
  );
});

// ── Credential: left panel (vertical action menu) ─────────────────────────────

const CredentialActions = React.memo(function CredentialActions({ selected, mode, height, width }) {
  const active = mode === 'cred_actions';
  return (
    <Box flexDirection="column" width={width} height={height} borderStyle="single"
         borderColor={active ? 'cyan' : undefined} paddingX={1} flexShrink={0}>
      {CRED_ACTIONS.map((action, i) => (
        <Box key={action}>
          <Text
            color={i === selected ? (active ? 'black' : 'cyan') : undefined}
            backgroundColor={active && i === selected ? 'cyan' : undefined}
          >
            {` ${action} `}
          </Text>
        </Box>
      ))}
      <Box marginTop={1}>
        <Text dimColor>↑↓ select · Enter run</Text>
      </Box>
    </Box>
  );
});

// ── Credential: right panel (explanation + account status) ────────────────────

const CredentialStatus = React.memo(function CredentialStatus({ selected, height, width, cred, loggedIn, busy, busyMsg }) {
  const action = CRED_ACTIONS[selected];
  let explain = [];
  if (action === 'Log In') {
    explain = loggedIn
      ? ['Already logged in.', '', 'Press Enter to run the login flow again anyway.']
      : ['Press Enter to open a browser for Google OAuth.', 'Pick your account, click Allow, then click Copy',
         'on the code page — agy picks it up automatically.'];
  } else if (action === 'Log Out') {
    explain = ['Press Enter to delete the stored OAuth credential', '(Credential Manager: gemini:antigravity).',
               'You will need to log in again afterward.'];
  } else if (action === 'Console') {
    explain = ['Press Enter to open agy.exe in its own', 'interactive console window.'];
  }

  return (
    <Box flexDirection="column" width={width} height={height} borderStyle="single" paddingX={1}>
      <Text bold color="cyan">Account Status</Text>
      <Box marginTop={1} flexDirection="column">
        <Text>  Version:  {cred?.version ?? '…'}</Text>
        <Text>  Model:    {cred?.model ?? '…'}</Text>
        <Text>  Account:  {loggedIn
          ? <Text color="green">{cred?.email ?? 'logged in'}</Text>
          : <Text color="yellow">not logged in</Text>}</Text>
      </Box>
      <Box marginTop={1} flexDirection="column">
        <Text bold>{action}</Text>
        {explain.map((line, i) => <Text key={i} dimColor>{line}</Text>)}
      </Box>
      {busy && (
        <Box marginTop={1}>
          <Text color="yellow">▶ {busyMsg}</Text>
        </Box>
      )}
    </Box>
  );
});

// ── Confirm modal (Clean Exit) ────────────────────────────────────────────────

const ConfirmModal = React.memo(function ConfirmModal({ lines, selected }) {
  return (
    <Box flexDirection="column" width={MODAL_WIDTH + 4} borderStyle="single" borderColor="red" paddingX={1}>
      {lines.map((line, i) => <Text key={i}>{padEndDisplay(line, MODAL_WIDTH)}</Text>)}
      <Box marginTop={1}>
        <Text backgroundColor={selected === 0 ? 'cyan' : undefined} color={selected === 0 ? 'black' : undefined}> Cancel </Text>
        <Text>   </Text>
        <Text backgroundColor={selected === 1 ? 'red' : undefined} color={selected === 1 ? 'black' : undefined}> Kill everything </Text>
      </Box>
    </Box>
  );
});

// ── Status bar ────────────────────────────────────────────────────────────────

const StatusBar = React.memo(function StatusBar({ message }) {
  return (
    <Box borderStyle="single" paddingX={1}>
      <Text dimColor>▶ </Text>
      <Text wrap="truncate">{message}</Text>
    </Box>
  );
});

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
  const [mode, setMode] = useState('menu');            // 'menu' | 'cred_actions' | 'exit_confirm' | 'exiting'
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

  // ── Refs kept in sync with state (read inside the useInput closure) ──
  const modeRef = useRef(mode); useEffect(() => { modeRef.current = mode; }, [mode]);
  const activeTabRef = useRef(activeTab); useEffect(() => { activeTabRef.current = activeTab; }, [activeTab]);
  const credSelectedRef = useRef(credSelected); useEffect(() => { credSelectedRef.current = credSelected; }, [credSelected]);
  const exitConfirmSelectedRef = useRef(exitConfirmSelected); useEffect(() => { exitConfirmSelectedRef.current = exitConfirmSelected; }, [exitConfirmSelected]);
  const loginBusyRef = useRef(loginBusy); useEffect(() => { loginBusyRef.current = loginBusy; }, [loginBusy]);
  const loginPollRef = useRef(null);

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
        else if (tab === 'exit') { setExitConfirmSelected(0); setMode('exit_confirm'); }
      }
      return;
    }
  }, { isActive: isRawModeSupported });

  // ── Render ──
  return (
    <Box flexDirection="column" height={termRows}>
      {!isRawModeSupported && (
        <Box borderStyle="single" borderColor="red" paddingX={1}>
          <Text color="red">Keyboard input unavailable — run from a real terminal (double-click run_ink.bat).</Text>
        </Box>
      )}
      <Header serviceStatus={serviceStatus} agyStatus={agyStatus} />
      <MenuBar activeTab={activeTab} mode={mode} />

      <Box flexGrow={1} height={mainHeight} flexDirection="row">
        {mode === 'exit_confirm' ? (
          <Box width={leftPanelWidth + rightPanelWidth} height={mainHeight} alignItems="center" justifyContent="center">
            <ConfirmModal
              lines={[
                'Clean Exit will kill ALL agy, Antigravity, and',
                'agy_service.py processes, then quit this TUI.',
                '',
                'This guarantees no ghost processes are left before',
                'your next test.',
              ]}
              selected={exitConfirmSelected}
            />
          </Box>
        ) : mode === 'exiting' ? (
          <Box width={leftPanelWidth + rightPanelWidth} height={mainHeight} alignItems="center" justifyContent="center">
            <Text color="yellow">Killing processes and exiting…</Text>
          </Box>
        ) : activeTab === 'credential' ? (
          <>
            <CredentialActions selected={credSelected} mode={mode} height={mainHeight} width={leftPanelWidth} />
            <CredentialStatus selected={credSelected} height={mainHeight} width={rightPanelWidth}
              cred={cred} loggedIn={loggedIn} busy={loginBusy} busyMsg={loginMsg} />
          </>
        ) : (
          <Box width={leftPanelWidth + rightPanelWidth} height={mainHeight} alignItems="center" justifyContent="center">
            <Text dimColor>Press Enter for Clean Exit (kills all agy + service processes).</Text>
          </Box>
        )}
      </Box>

      <StatusBar message={statusBar} />
    </Box>
  );
}

render(<App />);

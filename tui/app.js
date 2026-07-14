import React, { useState, useEffect, useRef, useCallback } from 'react';
import { render, Box, Text, useInput, useApp, useStdin } from 'ink';
import { agy } from './agy_client.js';

// ── Header ───────────────────────────────────────────────────────────────

const Header = React.memo(function Header({ serviceUp, grpcUp }) {
  const svcColor = serviceUp ? 'green' : 'red';
  const grpcColor = grpcUp ? 'green' : 'yellow';
  return (
    <Box borderStyle="single" paddingX={1}>
      <Text>Service: <Text color={svcColor} bold>{serviceUp ? 'online' : 'offline'}</Text></Text>
      <Text>  │  agy/IDE: <Text color={grpcColor} bold>{grpcUp ? 'attached' : 'not attached'}</Text></Text>
    </Box>
  );
});

// ── Tab bar ──────────────────────────────────────────────────────────────

const TABS = [
  { id: 'home', label: 'HOME' },
  { id: 'models', label: 'MODELS' },
  { id: 'quota', label: 'QUOTA' },
  { id: 'content', label: 'CONTENT' },
  { id: 'chats', label: 'CHAT HISTORY' },
  { id: 'profile', label: 'PROFILE STATS' },
];

const TabBar = React.memo(function TabBar({ activeTab }) {
  return (
    <Box flexDirection="column" paddingX={1}>
      <Box flexDirection="row">
        {TABS.map((t, i) => (
          <React.Fragment key={t.id}>
            <Text
              wrap="truncate"
              color={activeTab === t.id ? 'cyan' : 'gray'}
              bold={activeTab === t.id}
            >
              {` ${t.label} `}
            </Text>
            {i < TABS.length - 1 && <Text> </Text>}
          </React.Fragment>
        ))}
      </Box>
      <Text dimColor wrap="truncate">← → tabs · ↑ ↓ select · Enter act · r reload · q quit</Text>
    </Box>
  );
});

// ── Home pane ────────────────────────────────────────────────────────────

const HOME_ACTIONS = ['Log In', 'Log Out', 'Open agy Console', 'Shut Down agy/IDE'];

function HomePane({ selected, statusBar, setStatusBar, credential, reloadCredential }) {
  return (
    <Box flexDirection="column" paddingX={1} paddingY={1}>
      <Text bold color="cyan">Credential</Text>
      <Box marginTop={1} flexDirection="column">
        {HOME_ACTIONS.map((action, i) => (
          <Text key={action} color={i === selected ? 'black' : undefined} backgroundColor={i === selected ? 'cyan' : undefined}>
            {` ${action} `}
          </Text>
        ))}
      </Box>
      <Box marginTop={1} flexDirection="column">
        <Text>  Version:  {credential?.version ?? '…'}</Text>
        <Text>  Model:    {credential?.model ?? '…'}</Text>
        <Text>  Email:    {credential?.email ?? '…'}</Text>
      </Box>
      <Box marginTop={1} flexDirection="column">
        <Text bold>agy / Antigravity processes</Text>
        {(credential?.processes ?? []).length === 0 && <Text dimColor>  (none running)</Text>}
        {(credential?.processes ?? []).map(p => (
          <Text key={p.pid} dimColor>{`  PID ${p.pid}  ${p.name}  ${p.mb} MB`}</Text>
        ))}
      </Box>
    </Box>
  );
}

// ── Models pane ──────────────────────────────────────────────────────────

function ModelsPane({ selected, models, selectedModel }) {
  return (
    <Box flexDirection="column" paddingX={1} paddingY={1}>
      <Text bold color="cyan">Available Models</Text>
      <Text dimColor>Current: {selectedModel ?? '(none)'}</Text>
      <Box marginTop={1} flexDirection="column">
        {models.length === 0 && <Text dimColor>  (no agy/Antigravity running — retrying automatically)</Text>}
        {models.map((m, i) => {
          const marker = m === selectedModel ? '●' : ' ';
          const isSel = i === selected;
          return (
            <Text key={m} color={isSel ? 'black' : undefined} backgroundColor={isSel ? 'cyan' : undefined}>
              {` ${marker} ${m} `}
            </Text>
          );
        })}
      </Box>
    </Box>
  );
}

// ── Quota pane ───────────────────────────────────────────────────────────

function fmtCountdown(ts) {
  if (!ts) return '';
  const secs = Math.max(0, ts - Math.floor(Date.now() / 1000));
  const d = Math.floor(secs / 86400);
  const h = Math.floor((secs % 86400) / 3600);
  const m = Math.floor((secs % 3600) / 60);
  if (d > 0) return `refreshes in ${d}d ${h}h`;
  if (h > 0) return `refreshes in ${h}h ${m}m`;
  return `refreshes in ${m}m`;
}

function QuotaGroup({ title, group }) {
  if (!group) return null;
  const weeklyPct = group.weekly_pct ?? 100;
  const fivehPct = group.fiveh_pct ?? 100;
  return (
    <Box flexDirection="column" marginTop={1}>
      <Text bold>{title}</Text>
      <Text>  Weekly:     {weeklyPct.toFixed(1)}%  <Text dimColor>{fmtCountdown(group.weekly_reset_ts)}</Text></Text>
      <Text>  Five-Hour:  {fivehPct.toFixed(1)}%  <Text dimColor>{fmtCountdown(group.fiveh_reset_ts)}</Text></Text>
    </Box>
  );
}

function QuotaPane({ quota }) {
  return (
    <Box flexDirection="column" paddingX={1} paddingY={1}>
      <Text bold color="cyan">Quota Information</Text>
      {!quota && <Text dimColor>No live quota — start Antigravity (or an agy session).</Text>}
      {quota && (
        <>
          <QuotaGroup title="Gemini Group Limits" group={quota.gemini} />
          <QuotaGroup title="Claude & GPT Group Limits" group={quota.claude_gpt} />
        </>
      )}
    </Box>
  );
}

// ── Content (context usage) pane ────────────────────────────────────────

function ContentPane({ context }) {
  if (!context || context.error) {
    return (
      <Box flexDirection="column" paddingX={1} paddingY={1}>
        <Text bold color="cyan">Context Usage</Text>
        <Text dimColor>{context?.error ?? 'No live conversation.'}</Text>
      </Box>
    );
  }
  const pct = context.pct_used ?? 0;
  const filled = Math.round((pct / 100) * 30);
  const bar = '■'.repeat(Math.min(filled, 30)) + '□'.repeat(Math.max(30 - filled, 0));
  return (
    <Box flexDirection="column" paddingX={1} paddingY={1}>
      <Text bold color="cyan">Context Usage  {context.live && <Text color="green">● live</Text>}</Text>
      <Text>{context.model} · {context.total_tokens?.toLocaleString()}/{context.context_limit?.toLocaleString()} tokens ({pct.toFixed(1)}%)</Text>
      <Box marginTop={1}><Text>{bar}</Text></Box>
    </Box>
  );
}

// ── Chat history pane ───────────────────────────────────────────────────

function ChatsPane({ selected, conversations }) {
  return (
    <Box flexDirection="column" paddingX={1} paddingY={1}>
      <Text bold color="cyan">Chat History</Text>
      <Box marginTop={1} flexDirection="column">
        {conversations.length === 0 && <Text dimColor>  (no conversations found)</Text>}
        {conversations.map((c, i) => {
          const isSel = i === selected;
          const title = c.title || '(untitled)';
          return (
            <Text key={c.id} color={isSel ? 'black' : undefined} backgroundColor={isSel ? 'cyan' : undefined}>
              {` ${title}  ·  ${c.user_turns} turn(s) `}
            </Text>
          );
        })}
      </Box>
    </Box>
  );
}

// ── Profile stats pane (stub — Phase 5) ─────────────────────────────────

function ProfilePane() {
  return (
    <Box flexDirection="column" paddingX={1} paddingY={1}>
      <Text bold color="cyan">Profile Stats</Text>
      <Text dimColor>Per-model daily quota history — coming in Phase 5.</Text>
    </Box>
  );
}

// ── App ──────────────────────────────────────────────────────────────────

function App() {
  const { exit } = useApp();
  const { isRawModeSupported } = useStdin();
  const [activeTab, setActiveTab] = useState('home');
  const [statusBar, setStatusBar] = useState('Ready.');
  const [serviceUp, setServiceUp] = useState(false);
  const [grpcUp, setGrpcUp] = useState(false);

  const [homeSelected, setHomeSelected] = useState(0);
  const [credential, setCredential] = useState(null);

  const [modelsSelected, setModelsSelected] = useState(0);
  const [models, setModels] = useState([]);
  const [selectedModel, setSelectedModel] = useState(null);

  const [quota, setQuota] = useState(null);
  const [context, setContext] = useState(null);

  const [chatsSelected, setChatsSelected] = useState(0);
  const [conversations, setConversations] = useState([]);

  const activeTabRef = useRef(activeTab); useEffect(() => { activeTabRef.current = activeTab; }, [activeTab]);
  const homeSelectedRef = useRef(homeSelected); useEffect(() => { homeSelectedRef.current = homeSelected; }, [homeSelected]);
  const modelsSelectedRef = useRef(modelsSelected); useEffect(() => { modelsSelectedRef.current = modelsSelected; }, [modelsSelected]);
  const modelsRef = useRef(models); useEffect(() => { modelsRef.current = models; }, [models]);
  const chatsSelectedRef = useRef(chatsSelected); useEffect(() => { chatsSelectedRef.current = chatsSelected; }, [chatsSelected]);
  const conversationsRef = useRef(conversations); useEffect(() => { conversationsRef.current = conversations; }, [conversations]);

  const reloadCredential = useCallback(async () => {
    try {
      const c = await agy.credential();
      setCredential(c);
    } catch (e) {
      setStatusBar(`Credential load failed: ${e.message}`);
    }
  }, []);

  const reloadModels = useCallback(async () => {
    try {
      const r = await agy.models();
      setModels(r.models ?? []);
      setSelectedModel(r.selected ?? null);
    } catch (e) {
      setStatusBar(`Models load failed: ${e.message}`);
    }
  }, []);

  const reloadQuota = useCallback(async () => {
    try {
      const r = await agy.quota();
      setQuota(r.quota ?? null);
    } catch (e) {
      setStatusBar(`Quota load failed: ${e.message}`);
    }
  }, []);

  const reloadContext = useCallback(async () => {
    try {
      const r = await agy.context();
      setContext(r);
    } catch (e) {
      setStatusBar(`Context load failed: ${e.message}`);
    }
  }, []);

  const reloadConversations = useCallback(async () => {
    try {
      const r = await agy.conversations(20);
      setConversations(r.conversations ?? []);
    } catch (e) {
      setStatusBar(`Conversations load failed: ${e.message}`);
    }
  }, []);

  const reloadAll = useCallback(() => {
    reloadCredential();
    reloadModels();
    reloadQuota();
    reloadContext();
    reloadConversations();
  }, [reloadCredential, reloadModels, reloadQuota, reloadContext, reloadConversations]);

  // Initial load
  useEffect(() => { reloadAll(); }, [reloadAll]);

  // Health poll (drives the header) + auto-reload on offline->online transition —
  // this is what makes launch order (TUI before IDE) a non-issue.
  const wasGrpcUp = useRef(false);
  useEffect(() => {
    const poll = setInterval(async () => {
      try {
        const h = await agy.health();
        setServiceUp(true);
        setGrpcUp(h.grpc_attached);
        if (h.grpc_attached && !wasGrpcUp.current) {
          reloadAll();
        }
        wasGrpcUp.current = h.grpc_attached;
      } catch {
        setServiceUp(false);
        setGrpcUp(false);
        wasGrpcUp.current = false;
      }
    }, 3000);
    return () => clearInterval(poll);
  }, [reloadAll]);

  // Per-tab background poll (5-15s) so panes stay fresh without manual reload.
  useEffect(() => {
    const t = setInterval(() => {
      switch (activeTabRef.current) {
        case 'home': reloadCredential(); break;
        case 'models': reloadModels(); break;
        case 'quota': reloadQuota(); break;
        case 'content': reloadContext(); break;
        case 'chats': reloadConversations(); break;
      }
    }, 10000);
    return () => clearInterval(t);
  }, [reloadCredential, reloadModels, reloadQuota, reloadContext, reloadConversations]);

  const doHomeAction = useCallback(async (idx) => {
    try {
      if (idx === 0) { setStatusBar('Logging in…'); await agy.login(); setStatusBar('Login flow finished.'); reloadCredential(); }
      else if (idx === 1) { setStatusBar('Logging out…'); await agy.logout(); setStatusBar('Logged out.'); reloadCredential(); }
      else if (idx === 2) { setStatusBar('agy console launch not wired yet in Phase 2.'); }
      else if (idx === 3) { setStatusBar('Shutting down agy/IDE…'); await agy.shutdownAgy(); setStatusBar('Shutdown sent.'); }
    } catch (e) {
      setStatusBar(`Action failed: ${e.message}`);
    }
  }, [reloadCredential]);

  useInput((input, key) => {
    if (input === 'q' || (key.ctrl && input === 'c')) { exit(); return; }

    if (key.leftArrow || key.rightArrow) {
      const idx = TABS.findIndex(t => t.id === activeTabRef.current);
      const next = key.leftArrow ? (idx - 1 + TABS.length) % TABS.length : (idx + 1) % TABS.length;
      setActiveTab(TABS[next].id);
      return;
    }

    if (input === 'r') {
      switch (activeTabRef.current) {
        case 'home': reloadCredential(); setStatusBar('Reloaded credential.'); break;
        case 'models': reloadModels(); setStatusBar('Reloaded models.'); break;
        case 'quota': reloadQuota(); setStatusBar('Reloaded quota.'); break;
        case 'content': reloadContext(); setStatusBar('Reloaded context.'); break;
        case 'chats': reloadConversations(); setStatusBar('Reloaded conversations.'); break;
      }
      return;
    }

    const tab = activeTabRef.current;
    if (tab === 'home') {
      if (key.upArrow) setHomeSelected(s => (s - 1 + HOME_ACTIONS.length) % HOME_ACTIONS.length);
      if (key.downArrow) setHomeSelected(s => (s + 1) % HOME_ACTIONS.length);
      if (key.return) doHomeAction(homeSelectedRef.current);
    } else if (tab === 'models') {
      const n = modelsRef.current.length;
      if (n > 0) {
        if (key.upArrow) setModelsSelected(s => (s - 1 + n) % n);
        if (key.downArrow) setModelsSelected(s => (s + 1) % n);
        if (key.return) {
          const m = modelsRef.current[modelsSelectedRef.current];
          agy.setModel(m).then(() => { setSelectedModel(m); setStatusBar(`Default model set: ${m}`); })
            .catch(e => setStatusBar(`Set model failed: ${e.message}`));
        }
      }
    } else if (tab === 'chats') {
      const n = conversationsRef.current.length;
      if (n > 0) {
        if (key.upArrow) setChatsSelected(s => (s - 1 + n) % n);
        if (key.downArrow) setChatsSelected(s => (s + 1) % n);
      }
    }
  }, { isActive: isRawModeSupported });

  return (
    <Box flexDirection="column">
      {!isRawModeSupported && (
        <Box borderStyle="single" borderColor="red" paddingX={1}>
          <Text color="red">Keyboard input unavailable — run this from a real terminal (double-click run.bat), not a piped/non-TTY process.</Text>
        </Box>
      )}
      <Header serviceUp={serviceUp} grpcUp={grpcUp} />
      <TabBar activeTab={activeTab} />
      <Box borderStyle="single" flexDirection="column" minHeight={16}>
        {activeTab === 'home' && (
          <HomePane selected={homeSelected} statusBar={statusBar} setStatusBar={setStatusBar}
                    credential={credential} reloadCredential={reloadCredential} />
        )}
        {activeTab === 'models' && (
          <ModelsPane selected={modelsSelected} models={models} selectedModel={selectedModel} />
        )}
        {activeTab === 'quota' && <QuotaPane quota={quota} />}
        {activeTab === 'content' && <ContentPane context={context} />}
        {activeTab === 'chats' && <ChatsPane selected={chatsSelected} conversations={conversations} />}
        {activeTab === 'profile' && <ProfilePane />}
      </Box>
      <Box borderStyle="single" paddingX={1}>
        <Text dimColor>{statusBar}</Text>
      </Box>
    </Box>
  );
}

render(<App />);

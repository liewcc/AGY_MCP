import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const configPath = path.resolve(__dirname, '../service_config.json');

let port = 18901;
try {
  if (fs.existsSync(configPath)) {
    const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    if (config.port !== undefined) {
      port = parseInt(config.port, 10);
    }
  }
} catch (e) {
  // fallback to default port
}

const SERVICE_URL = `http://127.0.0.1:${port}`;

async function _get(p, params = {}) {
  const url = new URL(`${SERVICE_URL}${p}`);
  Object.entries(params).forEach(([k, v]) => { if (v !== undefined && v !== null) url.searchParams.set(k, v); });
  const res = await fetch(url, { signal: AbortSignal.timeout(15_000) });
  if (!res.ok) throw new Error(`GET ${p} -> ${res.status}`);
  return res.json();
}

async function _post(p, body = {}) {
  const res = await fetch(`${SERVICE_URL}${p}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(20_000),
  });
  if (!res.ok) throw new Error(`POST ${p} -> ${res.status}`);
  return res.json();
}

async function _del(p) {
  const res = await fetch(`${SERVICE_URL}${p}`, { method: 'DELETE', signal: AbortSignal.timeout(15_000) });
  if (!res.ok) throw new Error(`DELETE ${p} -> ${res.status}`);
  return res.json();
}

export const agy = {
  health:          ()              => _get('/health'),
  credential:      ()              => _get('/credential'),
  addWorkspace:    (path)          => _post('/credential/workspace', { path }),
  removeWorkspace: (index)         => _del(`/credential/workspace/${index}`),
  login:           ()              => _post('/login'),
  loginStatus:     ()              => _get('/login/status'),
  logout:          ()              => _post('/logout'),
  console:         ()              => _post('/console'),
  shutdownAgy:     ()              => _post('/shutdown_agy'),
  models:          ()              => _get('/models'),
  setModel:        (model)         => _post('/model', { model }),
  quota:           ()              => _get('/quota'),
  context:         (conversationId) => _get('/context', { conversation_id: conversationId }),
  conversations:   (limit = 20)    => _get('/conversations', { limit }),
  conversation:    (id)            => _get(`/conversation/${id}`),
  deleteConversation: (id) => _del(`/conversation/${id}`),
};

export const SERVICE_PORT = port;

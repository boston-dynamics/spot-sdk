// HTTP helpers. The control token lives in sessionStorage (per tab) and is sent
// as X-Control-Token on every request.

const TOKEN_KEY = 'arm_studio_token';
let memToken = null;   // fallback when sessionStorage is unavailable

export function getToken() {
  try { return sessionStorage.getItem(TOKEN_KEY); } catch (e) { return memToken; }
}

export function setToken(t) {
  memToken = t || null;
  try {
    if (t) sessionStorage.setItem(TOKEN_KEY, t);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch (e) { /* private mode: memToken only */ }
}

function headers(json) {
  const h = {};
  const t = getToken();
  if (t) h['X-Control-Token'] = t;
  if (json) h['Content-Type'] = 'application/json';
  return h;
}

function detailText(data, status) {
  if (data && typeof data.detail === 'string') return data.detail;
  if (data && Array.isArray(data.detail)) {   // FastAPI validation errors
    return data.detail.map(d => `${(d.loc || []).slice(1).join('.')}: ${d.msg}`).join('; ');
  }
  return `HTTP ${status}`;
}

// Returns {ok, status, data, detail}; never throws (network errors -> status 0).
export async function api(method, path, body) {
  let r;
  try {
    r = await fetch(path, {
      method, headers: headers(body !== undefined),
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    return { ok: false, status: 0, data: null, detail: `network error: ${e.message}` };
  }
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty / non-JSON body */ }
  return { ok: r.ok, status: r.status, data, detail: r.ok ? '' : detailText(data, r.status) };
}

// GET /api/scan -> {points: Float32Array, counts, errors} or {error}.
export async function fetchScan(sources) {
  let r;
  try {
    r = await fetch(`/api/scan?sources=${encodeURIComponent(sources.join(','))}`);
  } catch (e) {
    return { error: `network error: ${e.message}` };
  }
  if (!r.ok) {
    let data = null;
    try { data = await r.json(); } catch (e) { /* ignore */ }
    return { error: detailText(data, r.status) };
  }
  const buf = await r.arrayBuffer();
  const parse = name => { try { return JSON.parse(r.headers.get(name) || '{}'); } catch (e) { return {}; } };
  return { points: new Float32Array(buf), counts: parse('X-Counts'), errors: parse('X-Errors') };
}

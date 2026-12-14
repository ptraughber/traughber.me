// A tiny Cloudflare Worker that stands between traughber.me/meat and the MEATER Cloud API.
//
// The MEATER API needs an account login, which can't live in a public web page, so this worker
// keeps it as a secret, asks MEATER what the probes read, and hands the page only the cook
// details it shows (no device ids, no account details). Answers are reused for 30 seconds, which
// keeps us well inside MEATER's rate limit however many people have the page open.
//
// Secrets (set with `wrangler secret put NAME`, or by the "Deploy MEATER worker" workflow):
//   MEATER_EMAIL, MEATER_PASSWORD  the MEATER Cloud account login
//   MEATER_TOKEN                   optional: a token from MEATER's /login, used instead of logging in
//
// Response, temperatures in Celsius, times in seconds:
//   { "cooking": true, "checked_at": 1765700000,
//     "probes": [ { "name": "Ribeye", "state": "Started", "internal": 52.1, "ambient": 180.4,
//                   "target": 57, "peak": 52.1, "elapsed": 4210, "remaining": 960,
//                   "updated_at": 1765699990 } ] }

const API = 'https://public-api.cloud.meater.com/v1';
const CACHE_SECONDS = 30;
// A probe whose numbers haven't moved in this long has lost its phone or Block: not cooking.
const STALE_SECONDS = 15 * 60;

let token = null;
let cached = null; // { body, at }

const headers = {
  'Content-Type': 'application/json; charset=utf-8',
  'Access-Control-Allow-Origin': '*',
  'Cache-Control': `public, max-age=${CACHE_SECONDS / 2}`,
};

async function login(env) {
  if (env.MEATER_TOKEN) return env.MEATER_TOKEN;
  if (!env.MEATER_EMAIL || !env.MEATER_PASSWORD) throw new Error('MEATER login is not set up');
  const res = await fetch(`${API}/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email: env.MEATER_EMAIL, password: env.MEATER_PASSWORD }),
  });
  if (!res.ok) throw new Error(`MEATER login failed (${res.status})`);
  return (await res.json()).data.token;
}

async function devices(env) {
  for (let attempt = 0; attempt < 2; attempt++) {
    token = token || (await login(env));
    const res = await fetch(`${API}/devices`, { headers: { Authorization: `Bearer ${token}` } });
    if (res.status === 401 && attempt === 0 && !env.MEATER_TOKEN) { token = null; continue; }
    if (!res.ok) throw new Error(`MEATER devices failed (${res.status})`);
    return (await res.json()).data.devices || [];
  }
}

const round = n => (typeof n === 'number' ? Math.round(n * 10) / 10 : null);

function summarize(list) {
  const now = Math.floor(Date.now() / 1000);
  const probes = list
    .filter(d => d.cook && now - (d.updated_at || 0) < STALE_SECONDS)
    .map(d => ({
      name: d.cook.name || 'Meat',
      state: d.cook.state || 'Started',
      internal: round(d.temperature?.internal),
      ambient: round(d.temperature?.ambient),
      target: round(d.cook.temperature?.target),
      peak: round(d.cook.temperature?.peak),
      elapsed: d.cook.time?.elapsed ?? 0,
      remaining: d.cook.time?.remaining ?? -1,
      updated_at: d.updated_at,
    }));
  return { cooking: probes.length > 0, checked_at: now, probes };
}

export default {
  async fetch(request, env) {
    if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: { ...headers, 'Access-Control-Allow-Methods': 'GET' } });
    if (request.method !== 'GET') return new Response('Method not allowed', { status: 405, headers });

    if (cached && Date.now() - cached.at < CACHE_SECONDS * 1000) return new Response(cached.body, { headers });
    try {
      const body = JSON.stringify(summarize(await devices(env)));
      cached = { body, at: Date.now() };
      return new Response(body, { headers });
    } catch (err) {
      // Serve the last good answer for a few minutes if MEATER hiccups.
      if (cached && Date.now() - cached.at < 5 * 60 * 1000) return new Response(cached.body, { headers });
      return new Response(JSON.stringify({ error: err.message }), { status: 502, headers: { ...headers, 'Cache-Control': 'no-store' } });
    }
  },
};

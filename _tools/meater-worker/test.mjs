// Checks the MEATER Cloud login and what the probes report, then runs worker.js against it.
// Run by .github/workflows/meater-test.yml with the MEATER_EMAIL and MEATER_PASSWORD secrets.
// The repository is public, so its logs are too: this prints temperatures and cook names
// (the same things /meat shows), never the login or the token.
import worker from './worker.js';

const API = 'https://public-api.cloud.meater.com/v1';
const env = { MEATER_EMAIL: process.env.MEATER_EMAIL, MEATER_PASSWORD: process.env.MEATER_PASSWORD };
if (!env.MEATER_EMAIL || !env.MEATER_PASSWORD) {
  console.log('::error::Add MEATER_EMAIL and MEATER_PASSWORD under Settings > Secrets and variables > Actions, then run this again.');
  process.exit(1);
}
const f = c => (typeof c === 'number' ? `${Math.round(c * 9 / 5 + 32)}°F` : 'n/a');

const login = await fetch(`${API}/login`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ email: env.MEATER_EMAIL, password: env.MEATER_PASSWORD }),
});
if (!login.ok) {
  console.log(`::error::MEATER login failed with HTTP ${login.status}. Check the email and password secrets.`);
  process.exit(1);
}
const token = (await login.json()).data.token;
console.log(`::add-mask::${token}`);
console.log('MEATER login: OK');

const res = await fetch(`${API}/devices`, { headers: { Authorization: `Bearer ${token}` } });
if (!res.ok) { console.log(`::error::MEATER devices request failed with HTTP ${res.status}.`); process.exit(1); }
const devices = (await res.json()).data.devices || [];
const now = Math.floor(Date.now() / 1000);
console.log(`Probes MEATER Cloud can see right now: ${devices.length}`);
if (!devices.length) console.log('(MEATER only lists a probe while the app or a Block is connected to it over Bluetooth with MEATER Cloud on.)');
devices.forEach((d, i) => {
  const c = d.cook;
  console.log(`  Probe ${i + 1}: inside ${f(d.temperature?.internal)}, ambient ${f(d.temperature?.ambient)}, ` +
    (c ? `cook "${c.name}" (${c.state}), target ${f(c.temperature?.target)}, ` : 'no cook set up, ') +
    `last update ${now - d.updated_at}s ago`);
});

const out = await worker.fetch(new Request('https://meater.test/'), env);
console.log(`\nWhat /meat would receive (HTTP ${out.status}):`);
console.log(JSON.stringify(JSON.parse(await out.text()), null, 2));

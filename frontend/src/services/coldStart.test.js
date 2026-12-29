// Run with: npm test. A fake fetch stands in for the network; timings are scaled down
// (3 s -> 40 ms) so the tests run fast.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createColdStart, GAVE_UP_MESSAGE } from './coldStart.js';

const API = 'http://api.test';
const wait = (ms) => new Promise(r => setTimeout(r, ms));
const res = (status, body = '{}') => new Response(body, { status, headers: { 'Content-Type': 'application/json' } });
const opts = { apiBase: API, slowMs: 40, maxWaitMs: 600, attemptTimeoutMs: 300, awakeForMs: 1000, retryDelaysMs: [5, 10] };

// A fake server: `script` is a list of steps, one per attempt: a status, 'neterr', or ['delay', ms, status]
function fakeServer(script) {
  const calls = [];
  const f = async (input, init = {}) => {
    calls.push({ url: typeof input === 'string' ? input : input.url, method: init.method || 'GET', body: init.body });
    const step = script.length > 1 ? script.shift() : script[0];
    if (step === 'neterr') throw new TypeError('Failed to fetch');
    if (Array.isArray(step)) {
      const [, ms, status] = step;
      await new Promise((resolve, reject) => {
        const t = setTimeout(resolve, ms);
        init.signal?.addEventListener('abort', () => { clearTimeout(t); reject(init.signal.reason); });
      });
      return res(status);
    }
    return res(step);
  };
  f.calls = calls;
  return f;
}

function track(cs) {
  const seen = [];
  cs.subscribe(s => seen.push(s.waking));
  return seen;
}

test('a request slower than the threshold shows the banner until it finishes', async () => {
  const cs = createColdStart(fakeServer([['delay', 120, 200]]), opts);
  const seen = track(cs);
  const p = cs.fetch(`${API}/users/me`);
  await wait(70);
  assert.equal(cs.getState().waking, true);
  assert.ok(cs.getState().since > 0);
  const r = await p;
  assert.equal(r.status, 200);
  assert.equal(cs.getState().waking, false);
  assert.deepEqual(seen, [true, false]);
});

test('a fast request never shows the banner', async () => {
  const cs = createColdStart(fakeServer([200]), opts);
  const seen = track(cs);
  assert.equal((await cs.fetch(`${API}/expenses`)).status, 200);
  await wait(60);
  assert.deepEqual(seen, []);
});

test('a slow request right after another answer (server awake) does not say "waking"', async () => {
  const cs = createColdStart(fakeServer([200, ['delay', 120, 200]]), opts);
  const seen = track(cs);
  await cs.fetch(`${API}/expenses`);
  await cs.fetch(`${API}/ai/query`, { method: 'POST', body: '{}' });   // e.g. a slow assistant reply
  assert.deepEqual(seen, []);
});

test('reads retry through network errors and 502/503/504 while the server starts', async () => {
  const server = fakeServer(['neterr', 502, 'neterr', 503, 504, 200]);
  const cs = createColdStart(server, opts);
  const r = await cs.fetch(`${API}/budgets/status`, { headers: { Authorization: 'Bearer x' } });
  assert.equal(r.status, 200);
  assert.equal(server.calls.length, 6);
  assert.equal(cs.getState().waking, false);
});

test('a read that stalls is retried', async () => {
  const server = fakeServer([['delay', 5000, 200], 200]);
  const cs = createColdStart(server, { ...opts, attemptTimeoutMs: 60 });
  assert.equal((await cs.fetch(`${API}/`)).status, 200);
  assert.equal(server.calls.length, 2);
});

test('writes retry on 502/503/504 (not processed) and keep their body', async () => {
  const server = fakeServer([502, 503, 200]);
  const cs = createColdStart(server, opts);
  const body = new URLSearchParams({ username: 'a@b.c', password: 'x' });
  const r = await cs.fetch(`${API}/users/login`, { method: 'POST', body });
  assert.equal(r.status, 200);
  assert.equal(server.calls.length, 3);
  assert.ok(server.calls.every(c => c.method === 'POST' && c.body === body));
});

test('writes are not retried after a network error (it may have been processed)', async () => {
  const server = fakeServer(['neterr', 200]);
  const cs = createColdStart(server, opts);
  await assert.rejects(cs.fetch(`${API}/expenses`, { method: 'POST', body: '{}' }), /Failed to fetch/);
  assert.equal(server.calls.length, 1);
});

test('client errors are returned as they are, never retried', async () => {
  for (const status of [400, 401, 404, 409, 422, 429, 500]) {
    const server = fakeServer([status, 200]);
    const cs = createColdStart(server, opts);
    assert.equal((await cs.fetch(`${API}/expenses`)).status, status);
    assert.equal(server.calls.length, 1, `status ${status}`);
  }
});

test('gives up after the maximum wait with a clear message and clears the banner', async () => {
  const server = fakeServer(['neterr']);
  const cs = createColdStart(server, { ...opts, maxWaitMs: 150 });
  const t0 = Date.now();
  await assert.rejects(cs.fetch(`${API}/users/me`), new RegExp(GAVE_UP_MESSAGE.replace(/[.']/g, '.')));
  assert.ok(Date.now() - t0 < 400);
  assert.equal(cs.getState().waking, false);
  assert.ok(server.calls.length >= 3);
});

test('a still-waking server answering 503 is retried until the time runs out, then returned', async () => {
  const server = fakeServer([503]);
  const cs = createColdStart(server, { ...opts, maxWaitMs: 100 });
  assert.equal((await cs.fetch(`${API}/expenses`)).status, 503);   // the app shows its own "try again"
  assert.ok(server.calls.length > 2);
});

test('a request the caller cancels is not retried', async () => {
  const server = fakeServer([['delay', 500, 200]]);
  const cs = createColdStart(server, opts);
  const ctrl = new AbortController();
  const p = cs.fetch(`${API}/expenses`, { signal: ctrl.signal });
  setTimeout(() => ctrl.abort(), 20);
  await assert.rejects(p);
  assert.equal(server.calls.length, 1);
});

test('two slow requests keep the banner up until both finish', async () => {
  const cs = createColdStart(fakeServer([['delay', 100, 200], ['delay', 200, 200]]), opts);
  const a = cs.fetch(`${API}/users/me`);
  const b = cs.fetch(`${API}/households`);
  await a;
  assert.equal(cs.getState().waking, true);
  await b;
  assert.equal(cs.getState().waking, false);
});

test('requests to anything other than the API pass straight through', async () => {
  const server = fakeServer(['neterr', 200]);
  const cs = createColdStart(server, opts);
  await assert.rejects(cs.fetch('https://fonts.example/x.css'), /Failed to fetch/);
  assert.equal(server.calls.length, 1);
  assert.equal(cs.getState().waking, false);
});

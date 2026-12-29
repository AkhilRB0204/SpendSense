// Run with: npm test
import { test } from 'node:test';
import assert from 'node:assert/strict';

const store = new Map();
globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) };
const { getView, setView, withView, takeJoinCode } = await import('./view.js');

function fakeHistory() {
  return { state: { a: 1 }, calls: [], replaceState(state, _t, url) { this.calls.push({ state, url }); } };
}

test('join code is read and removed from the URL immediately', () => {
  const hist = fakeHistory();
  const code = takeJoinCode({ href: 'https://app.example/?join=AbC_123-xyz&tab=1#top' }, hist);
  assert.equal(code, 'AbC_123-xyz');
  assert.equal(hist.calls.length, 1);
  assert.equal(hist.calls[0].url, '/?tab=1#top');
  assert.ok(!hist.calls[0].url.includes('AbC_123-xyz'));
  assert.deepEqual(hist.calls[0].state, { a: 1 });
});

test('no join parameter: URL untouched', () => {
  const hist = fakeHistory();
  assert.equal(takeJoinCode({ href: 'https://app.example/dashboard?x=1' }, hist), null);
  assert.equal(hist.calls.length, 0);
});

test('empty join parameter is still stripped', () => {
  const hist = fakeHistory();
  assert.equal(takeJoinCode({ href: 'https://app.example/?join=' }, hist), null);
  assert.equal(hist.calls[0].url, '/');
});

test('withView adds household_id only for a household', () => {
  setView(null);
  assert.equal(getView(), null);
  assert.equal(withView('/expenses'), '/expenses');
  setView(7);
  assert.equal(getView(), 7);
  assert.equal(withView('/expenses'), '/expenses?household_id=7');
  assert.equal(withView('/expenses/summary?month=1&year=2026'), '/expenses/summary?month=1&year=2026&household_id=7');
  setView(null);
});

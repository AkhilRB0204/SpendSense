// Run with: npm test (Node's built-in test runner, no extra dependencies)
import { test } from 'node:test';
import assert from 'node:assert/strict';

process.env.TZ = 'America/Los_Angeles';   // set before any Date is made
const { pluralize, todayMDY } = await import('./format.js');

test('pluralize', () => {
  assert.equal(pluralize(1, 'category'), '1 category');
  assert.equal(pluralize(2, 'category'), '2 categories');
  assert.equal(pluralize(0, 'expense'), '0 expenses');
  assert.equal(pluralize(1, 'day'), '1 day');
  assert.equal(pluralize(3, 'day'), '3 days');
  assert.equal(pluralize(2, 'likely duplicate'), '2 likely duplicates');
  assert.equal(pluralize(2, 'person', 'people'), '2 people');
});

test('date placeholder is today in the local time zone, MM/DD/YYYY', () => {
  // 05:30 UTC on Jan 14 is still the evening of Jan 13 in Los Angeles
  assert.equal(todayMDY(new Date('2026-01-14T05:30:00Z')), '01/13/2026');
  assert.equal(todayMDY(new Date('2026-12-28T20:00:00Z')), '12/28/2026');
  const now = new Date();
  assert.equal(todayMDY(), `${String(now.getMonth() + 1).padStart(2, '0')}/${String(now.getDate()).padStart(2, '0')}/${now.getFullYear()}`);
});

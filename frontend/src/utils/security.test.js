// Run with: npm test
// Expense descriptions, category names, goal names and CSV cells are user-controlled text. They
// must only ever be rendered as React text (which escapes them), never as HTML or code.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';

const SRC = new URL('..', import.meta.url).pathname;

function sources(dir) {
  return readdirSync(dir).flatMap(name => {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) return sources(p);
    return /\.(jsx?|tsx?)$/.test(name) && !name.endsWith('.test.js') ? [p] : [];
  });
}

test('no HTML injection sinks in the frontend', () => {
  const sinks = [/dangerouslySetInnerHTML/, /\.innerHTML\s*=/, /\.outerHTML\s*=/, /insertAdjacentHTML/,
                 /document\.write\(/, /\beval\(/, /new Function\(/];
  const hits = [];
  for (const file of sources(SRC)) {
    const text = readFileSync(file, 'utf8');
    for (const re of sinks) if (re.test(text)) hits.push(`${file.replace(SRC, '')}: ${re}`);
  }
  assert.deepEqual(hits, []);
});

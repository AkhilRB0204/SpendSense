// Run with: npm test
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { categoryItems, pieOrder, clashCount, CATEGORY_COLORS, CUSTOM_COLOR, OTHER_COLOR } from './categoryColors.js';

const DEFAULTS = ['Rent', 'Food', 'Transportation', 'Utilities', 'Entertainment', 'Shopping', 'Health'];

test('every default category has its own fixed color, all distinct', () => {
  const items = categoryItems(Object.fromEntries(DEFAULTS.map((n, i) => [n, 100 + i])));
  const colors = items.map(i => i.color);
  assert.equal(new Set(colors).size, 7);
  assert.equal(items.find(i => i.name === 'Entertainment').color, CATEGORY_COLORS.entertainment);
  assert.notEqual(CATEGORY_COLORS.entertainment, CATEGORY_COLORS.shopping);
  assert.notEqual(CATEGORY_COLORS.rent, CATEGORY_COLORS.shopping);
});

test('colors follow the category, not its rank or which others are present', () => {
  const a = categoryItems({ Food: 500, Rent: 100 });
  const b = categoryItems({ Rent: 900, Food: 10, Health: 3 });
  const color = (items, n) => items.find(i => i.name === n).color;
  assert.equal(color(a, 'Food'), color(b, 'Food'));
  assert.equal(color(a, 'Rent'), color(b, 'Rent'));
  assert.equal(color(categoryItems({ food: 1 }), 'food'), CATEGORY_COLORS.food);   // case-insensitive
});

test('the largest custom category gets slot 8; the rest fold into Other', () => {
  const items = categoryItems({ Food: 50, Pets: 60, Gym: 30, Gifts: 25, Rent: 0 });
  const by = Object.fromEntries(items.map(i => [i.name, i]));
  assert.equal(by.Pets.color, CUSTOM_COLOR);
  assert.equal(by.Other.color, OTHER_COLOR);
  assert.equal(by.Other.value, 55);
  assert.deepEqual(by.Other.includes.sort(), ['Gifts', 'Gym']);
  assert.ok(!by.Rent, 'zero amounts are left out');
  assert.deepEqual(items.map(i => i.name), ['Pets', 'Other', 'Food']);   // largest first
});

// Brute force: the smallest number of clashing neighbours any circular arrangement can have
function minPossible(items) {
  const n = items.length;
  if (n < 3) return clashCount(items);
  let best = Infinity;
  const perm = (arr, rest) => {
    if (!rest.length) { best = Math.min(best, clashCount(arr)); return; }
    rest.forEach((x, i) => perm([...arr, x], rest.filter((_, j) => j !== i)));
  };
  perm([items[0]], items.slice(1));
  return best;
}

test('the pie order always has the fewest clashing neighbours possible', () => {
  const pool = [...DEFAULTS, 'Pets', 'Gym'];   // Gym folds into Other when Pets is present
  let checked = 0, withClash = 0;
  for (let mask = 1; mask < 1 << pool.length; mask++) {
    const byCat = {};
    pool.forEach((n, i) => { if (mask & (1 << i)) byCat[n] = 10 + i; });
    const items = categoryItems(byCat);
    const order = pieOrder(items);
    assert.equal(order.length, items.length);
    if (items.length <= 7) assert.equal(clashCount(order), minPossible(items), order.map(o => o.name).join());
    if (clashCount(order)) withClash++;
    checked++;
  }
  // Every mix of the default categories with 4 or more slices is clash-free. (With 2 or 3
  // slices every slice touches every other, so a clashing pair can't be kept apart.)
  for (let mask = 1; mask < 1 << DEFAULTS.length; mask++) {
    const byCat = {};
    DEFAULTS.forEach((n, i) => { if (mask & (1 << i)) byCat[n] = 1; });
    const order = pieOrder(categoryItems(byCat));
    if (order.length >= 4) assert.equal(clashCount(order), 0, order.map(o => o.name).join());
  }
  // Clashes that remain are the unavoidable ones: small pies (2-5 slices) that include the
  // custom category or "Other". The white gaps between slices and the labelled list cover those.
  assert.ok(checked > 500 && withClash < checked / 2);
});

test('with every category present, the pie follows palette order with no clashes', () => {
  const items = categoryItems({ ...Object.fromEntries(DEFAULTS.map((n, i) => [n, 100 * (i + 1)])), Pets: 5 });
  const order = pieOrder(items);
  assert.equal(clashCount(order), 0);
  assert.equal(order[0].name, 'Rent');
  // palette order, except Food (red) moves away from the custom category (orange)
  assert.deepEqual(order.map(i => i.name), ['Rent', 'Transportation', 'Utilities', 'Entertainment', 'Shopping', 'Food', 'Health', 'Pets']);
});

test('pie order is stable: same categories, same order, whatever the amounts', () => {
  const a = pieOrder(categoryItems({ Food: 1, Shopping: 2, Rent: 3, Health: 4 })).map(i => i.name);
  const b = pieOrder(categoryItems({ Food: 400, Shopping: 2, Rent: 30, Health: 4000 })).map(i => i.name);
  assert.deepEqual(a, b);
});

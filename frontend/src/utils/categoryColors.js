// utils/categoryColors.js — one color per spending category, used by every chart and legend.
//
// The eight hues are a categorical palette validated for color-vision deficiency (protan, deutan,
// tritan) and normal vision against the white card surface. Colors follow the category, never
// its rank: Food is always orange, whatever it costs this month.
//
// - The seven default categories have fixed colors (slots 1-7).
// - The largest custom category this month gets slot 8. Any further categories fold into "Other"
//   (gray) rather than getting a generated ninth hue, which couldn't be told apart.
// - In the pie, slices sit in a fixed order arranged so that no two colors that are hard to tell
//   apart ever touch (see NEVER_ADJACENT), wrap-around included.

// Orange clashes with four other hues when side by side (yellow, magenta, green, red), so it
// goes to the slot that's present least often, the custom category; Food takes red.
export const CATEGORY_COLORS = {
  rent: '#2a78d6',            // blue
  transportation: '#1baf7a',  // aqua
  utilities: '#eda100',       // yellow
  entertainment: '#e87ba4',   // magenta
  shopping: '#008300',        // green
  health: '#6250d6',          // violet
  food: '#e34948',            // red
};
export const CUSTOM_COLOR = '#eb6834';  // orange: the largest custom category
export const OTHER_COLOR = '#8b8f98';   // neutral gray for "Other"
export const OTHER = 'Other';
const SLOT_ORDER = ['rent', 'transportation', 'utilities', 'entertainment', 'shopping', 'health', 'food'];
const CUSTOM = '__custom__';

// Pairs that fail the color check when side by side (normal-vision ΔE < 15 or CVD ΔE < 6, OKLab
// x100), from the palette validator run over every pair. In the default order none of them touch.
const NEVER_ADJACENT = [
  ['rent', 'health'],                                                  // blue / violet
  ['food', 'entertainment'],                                           // red / magenta
  [CUSTOM, 'utilities'], [CUSTOM, 'entertainment'], [CUSTOM, 'shopping'], [CUSTOM, 'food'],   // orange
  ['other', 'transportation'], ['other', 'entertainment'],             // gray / aqua, magenta (CVD)
].map(p => p.sort().join('|'));
const clash = (a, b) => NEVER_ADJACENT.includes([a, b].sort().join('|'));

/**
 * Turn the month's {category: amount} into chart items, largest first:
 * [{ name, value, color, key }] — key is the palette slot ('food', ..., '__custom__', 'other').
 */
export function categoryItems(byCategory = {}) {
  const entries = Object.entries(byCategory)
    .map(([name, value]) => [name, Number(value) || 0])
    .filter(([, v]) => v > 0);
  const items = [];
  const custom = [];
  for (const [name, value] of entries) {
    const key = name.trim().toLowerCase();
    if (CATEGORY_COLORS[key]) items.push({ name, value, color: CATEGORY_COLORS[key], key });
    else custom.push({ name, value });
  }
  custom.sort((a, b) => b.value - a.value || a.name.localeCompare(b.name));
  if (custom[0]) items.push({ ...custom[0], color: CUSTOM_COLOR, key: CUSTOM });
  const rest = custom.slice(1);
  if (rest.length) {
    items.push({ name: OTHER, value: rest.reduce((s, c) => s + c.value, 0), color: OTHER_COLOR, key: 'other',
                 includes: rest.map(c => c.name) });
  }
  return items.sort((a, b) => b.value - a.value || a.name.localeCompare(b.name));
}

/**
 * The same items in pie order: an arrangement with the fewest clashing neighbours (the first and
 * last slice touch too), ties broken by palette order. With the default categories there's always
 * a clash-free arrangement; a clash can only remain in a few small mixes with custom categories,
 * where the white gaps between slices and the labelled legend still tell them apart. Stable: the
 * same categories always get the same order, whatever the amounts.
 */
export function pieOrder(items) {
  const rank = k => (k === CUSTOM ? 7 : k === 'other' ? 8 : SLOT_ORDER.indexOf(k));
  const sorted = [...items].sort((a, b) => rank(a.key) - rank(b.key));
  if (sorted.length < 3) return sorted;
  const n = sorted.length;
  const used = new Array(n).fill(false);
  const path = [sorted[0]];
  used[0] = true;
  let best = null, bestScore = Infinity;
  const dfs = (score) => {
    if (score >= bestScore) return;
    if (path.length === n) {
      const total = score + (clash(path[n - 1].key, path[0].key) ? 1 : 0);
      if (total < bestScore) { bestScore = total; best = [...path]; }
      return;
    }
    for (let i = 1; i < n && bestScore > 0; i++) {
      if (used[i]) continue;
      used[i] = true; path.push(sorted[i]);
      dfs(score + (clash(path[path.length - 2].key, sorted[i].key) ? 1 : 0));
      used[i] = false; path.pop();
    }
  };
  dfs(0);
  return best;
}

/** How many neighbouring slices in this pie order use clashing colors (0 is the goal). */
export function clashCount(order) {
  if (order.length < 2) return 0;
  if (order.length === 2) return clash(order[0].key, order[1].key) ? 1 : 0;
  return order.filter((s, i) => clash(s.key, order[(i + 1) % order.length].key)).length;
}

export const _test = { clash };

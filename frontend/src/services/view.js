// services/view.js — which data the app shows: Personal (null) or one household (its id).
// The choice is a per-browser convenience; the server checks membership and role on every request.

const VIEW_KEY = 'spendsense_view';

export function getView() {
  try {
    const v = Number(localStorage.getItem(VIEW_KEY));
    return Number.isInteger(v) && v > 0 ? v : null;
  } catch { return null; }
}

export function setView(householdId) {
  try {
    if (householdId) localStorage.setItem(VIEW_KEY, String(householdId));
    else localStorage.removeItem(VIEW_KEY);
  } catch { /* storage unavailable: the view just isn't remembered */ }
}

// Add ?household_id= to an API path when a household is selected (Personal: unchanged path)
export function withView(path, householdId = getView()) {
  if (!householdId) return path;
  return `${path}${path.includes('?') ? '&' : '?'}household_id=${encodeURIComponent(householdId)}`;
}

// Invite links look like https://app/?join=CODE. Read the code once at startup and remove it from
// the address bar straight away (history.replaceState), so it isn't left in history, bookmarks or
// referrers. The code is then only ever sent in a POST body.
export function takeJoinCode(loc = window.location, hist = window.history) {
  const url = new URL(loc.href);
  const code = url.searchParams.get('join');
  if (code === null) return null;
  url.searchParams.delete('join');
  hist.replaceState(hist.state, '', url.pathname + (url.search ? url.search : '') + url.hash);
  return code.trim() || null;
}

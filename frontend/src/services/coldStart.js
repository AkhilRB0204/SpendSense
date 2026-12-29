// services/coldStart.js — the API on Render's free plan sleeps when idle; the first request then
// takes 30-60 s. Every API request goes through this wrapper (installed over window.fetch in
// main.jsx), which:
//   - reports "waking" when a request has taken more than 3 s and the server hasn't answered
//     anything recently (so a slow assistant reply on an awake server doesn't count), which shows
//     the banner and disables the sign-in buttons;
//   - retries automatically while the server starts, for up to 2 minutes:
//       reads (GET/HEAD): network errors, a stalled attempt, and 502/503/504;
//       writes (POST/PUT/DELETE): only 502/503/504, which mean the request wasn't processed. A
//       network error on a write isn't retried, since the server may have processed it, and a
//       retry could create a second expense.
// Requests to anything other than the API pass straight through.

export const WAKING_MESSAGE = 'Waking up the server (free hosting sleeps when idle), usually 30-60 seconds';
export const GAVE_UP_MESSAGE = "The server didn't wake up in time. Please try again in a minute.";

const RETRY_STATUSES = new Set([502, 503, 504]);
const READS = new Set(['GET', 'HEAD']);

export function createColdStart(baseFetch, {
  apiBase,
  slowMs = 3000,           // a request this slow, with no recent answer, means the server is waking
  maxWaitMs = 120000,      // give up after this long in total
  attemptTimeoutMs = 75000, // a read that hangs this long is retried
  awakeForMs = 60000,      // after any answer, the server counts as awake for this long
  retryDelaysMs = [1000, 2000, 3000, 5000],
  now = () => Date.now(),
} = {}) {
  const listeners = new Set();
  let state = { waking: false, since: null };
  let slowCount = 0;
  let lastAnswerAt = -Infinity;

  const emit = (next) => { state = next; listeners.forEach(fn => fn(state)); };
  const awake = () => now() - lastAnswerAt < awakeForMs;
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const urlOf = (input) => (typeof input === 'string' ? input : input?.url ?? String(input));

  async function wrappedFetch(input, init = {}) {
    if (!apiBase || !urlOf(input).startsWith(apiBase)) return baseFetch(input, init);
    const method = (init.method || (typeof input === 'object' && input?.method) || 'GET').toUpperCase();
    const isRead = READS.has(method);
    const callerSignal = init.signal;
    const original = typeof Request !== 'undefined' && input instanceof Request ? input.clone() : input;
    const start = now();

    let counted = false;
    const slowTimer = setTimeout(() => {
      if (awake()) return;
      counted = true;
      slowCount += 1;
      if (!state.waking) emit({ waking: true, since: start });
    }, slowMs);

    try {
      for (let attempt = 0; ; attempt++) {
        const left = maxWaitMs - (now() - start);
        const ctrl = new AbortController();
        const onCallerAbort = () => ctrl.abort(callerSignal.reason);
        if (callerSignal) {
          if (callerSignal.aborted) throw callerSignal.reason ?? new DOMException('Aborted', 'AbortError');
          callerSignal.addEventListener('abort', onCallerAbort, { once: true });
        }
        const stall = setTimeout(() => ctrl.abort(new DOMException('Attempt timed out', 'TimeoutError')),
                                 Math.max(1, Math.min(attemptTimeoutMs, left)));
        try {
          const req = typeof Request !== 'undefined' && original instanceof Request ? original.clone() : original;
          const res = await baseFetch(req, { ...init, signal: ctrl.signal });
          lastAnswerAt = now();                      // any answer, even an error, means it's up
          const delay = retryDelaysMs[Math.min(attempt, retryDelaysMs.length - 1)];
          if (RETRY_STATUSES.has(res.status) && now() - start + delay < maxWaitMs) {
            await sleep(delay);
            continue;
          }
          return res;
        } catch (err) {
          if (callerSignal?.aborted) throw err;    // the caller cancelled: never retry
          const delay = retryDelaysMs[Math.min(attempt, retryDelaysMs.length - 1)];
          const outOfTime = now() - start + delay >= maxWaitMs;
          if (!isRead || outOfTime) {
            throw isRead || err?.name === 'TimeoutError' ? new Error(GAVE_UP_MESSAGE) : err;
          }
          await sleep(delay);
        } finally {
          clearTimeout(stall);
          callerSignal?.removeEventListener('abort', onCallerAbort);
        }
      }
    } finally {
      clearTimeout(slowTimer);
      if (counted) {
        slowCount -= 1;
        if (slowCount === 0) emit({ waking: false, since: null });
      }
    }
  }

  return {
    fetch: wrappedFetch,
    getState: () => state,
    subscribe: (fn) => { listeners.add(fn); return () => listeners.delete(fn); },
  };
}

// The app's single instance, installed over window.fetch by installColdStart() in main.jsx
export const API_BASE = import.meta.env?.VITE_API_URL || 'http://127.0.0.1:8000';
let instance = null;

export function installColdStart() {
  if (instance || typeof window === 'undefined') return instance;
  instance = createColdStart(window.fetch.bind(window), { apiBase: API_BASE });
  window.fetch = instance.fetch;
  return instance;
}

export const coldStart = {
  getState: () => (instance ? instance.getState() : { waking: false, since: null }),
  subscribe: (fn) => (instance ? instance.subscribe(fn) : () => {}),
};

// Start waking the server early (e.g. as soon as the sign-in page opens), so it's likely up by
// the time someone taps Login. Errors are ignored; the real request will retry anyway.
export function wakeServer() {
  return fetch(`${API_BASE}/`).catch(() => {});
}

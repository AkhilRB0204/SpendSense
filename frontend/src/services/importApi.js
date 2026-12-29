// services/importApi.js — CSV import endpoints.
// The file is sent as the raw request body; the server reads it in memory and never stores it.
import { readError } from './api';

const API_BASE = import.meta.env.VITE_API_URL || 'http://127.0.0.1:8000';
export const MAX_IMPORT_BYTES = 2 * 1024 * 1024;

function authHeader() {
  const token = localStorage.getItem('access_token');
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request(path, options, fallback) {
  const response = await fetch(`${API_BASE}${path}`, options);
  if (response.status === 401) {
    localStorage.removeItem('access_token');
    window.location.reload();
  }
  if (!response.ok) throw new Error(await readError(response, fallback));
  return response.json();
}

const csvBody = (file) => ({
  method: 'POST',
  headers: { ...authHeader(), 'Content-Type': 'text/csv' },
  body: file,
});

export function previewCsv(file) {
  return request('/expenses/import/preview', csvBody(file), "Couldn't read this file");
}

// amountMode: 'single' (one amount column) or 'debit_credit' (separate debit and credit columns)
// amountFormat: 'dot' ("1,234.56") or 'comma' ("1.234,56")
export function parseCsv(file, mapping, { dayFirst, positiveIsSpending, amountMode, amountFormat }) {
  const cols = amountMode === 'debit_credit'
    ? { debit_col: mapping.debit, credit_col: mapping.credit }
    : { amount_col: mapping.amount };
  const q = new URLSearchParams({
    date_col: mapping.date, description_col: mapping.description, ...cols,
    amount_mode: amountMode, amount_format: amountFormat,
    day_first: dayFirst, positive_is_spending: positiveIsSpending,
  });
  return request(`/expenses/import/parse?${q}`, csvBody(file), "Couldn't parse this file");
}

export function commitImport(rows) {
  return request('/expenses/import/commit', {
    method: 'POST',
    headers: { ...authHeader(), 'Content-Type': 'application/json' },
    body: JSON.stringify({ rows }),
  }, 'Import failed; nothing was saved');
}

export function fetchCategories() {
  return request('/categories', { headers: authHeader() }, "Couldn't load categories");
}

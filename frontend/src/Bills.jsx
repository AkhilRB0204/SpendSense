// Recurring bills: upcoming (next 30 days) with total, mark as paid, manage bills,
// and suggestions detected from expense history (the user confirms each one).
import React, { useCallback, useEffect, useState } from 'react';
import { AlertTriangle, Check, Pause, Pencil, Play, PlusCircle, Trash2, X } from 'lucide-react';
import {
  listBills, upcomingBills, billSuggestions, listCategories,
  createBill, updateBill, deleteBill, payBill,
} from './services/billsApi';
import { formatCurrency, pluralize } from './utils/format';

const MAX_AMOUNT = 1000000; // same limit as expenses (paying a bill creates one)
const FREQ_LABEL = { weekly: 'Weekly', monthly: 'Monthly', yearly: 'Yearly' };
const emptyForm = { name: '', amount: '', category_id: '', frequency: 'monthly', next_due_date: '' };

function fmtDate(iso) {
  const [y, m, d] = iso.split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

function Alert({ message, onDismiss }) {
  if (!message) return null;
  return (
    <div role="alert" className="flex items-start gap-2 p-3 rounded-lg text-sm bg-red-50 text-red-700 border border-red-100">
      <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" /><span className="flex-1">{message}</span>
      <button onClick={onDismiss} aria-label="Dismiss" className="text-red-400 hover:text-red-700"><X className="w-4 h-4" /></button>
    </div>
  );
}

export default function Bills() {
  const [bills, setBills] = useState([]);
  const [upcoming, setUpcoming] = useState({ bills: [], total: 0, days: 30 });
  const [suggestions, setSuggestions] = useState([]);
  const [categories, setCategories] = useState([]);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busyId, setBusyId] = useState(null);
  const [form, setForm] = useState(null);         // null = closed; {…fields, bill_id?}
  const [formError, setFormError] = useState('');

  const load = useCallback(async () => {
    try {
      const [b, u, s, c] = await Promise.all([listBills(), upcomingBills(), billSuggestions(), listCategories()]);
      setBills(b); setUpcoming(u); setSuggestions(s); setCategories(c);
    } catch (err) { setError(err.message); }
  }, []);
  useEffect(() => { load(); }, [load]);

  const act = async (id, fn, msg) => {
    setBusyId(id); setError(''); setNotice('');
    try { await fn(); if (msg) setNotice(msg); await load(); }
    catch (err) { setError(err.message); await load(); }
    finally { setBusyId(null); }
  };

  const onPay = (item) => act(`pay-${item.bill_id}`, () => payBill(item.bill_id, item.due_date),
    `Recorded ${item.name} (${formatCurrency(item.amount)}) as an expense.`);
  const onToggle = (b) => act(b.bill_id, () => updateBill(b.bill_id, { is_active: !b.is_active }));
  const onDelete = (b) => {
    if (!window.confirm(`Delete "${b.name}"? Expenses already recorded for it are kept.`)) return;
    act(b.bill_id, () => deleteBill(b.bill_id));
  };

  const openForm = (initial) => { setFormError(''); setForm({ ...emptyForm, ...initial }); };
  const setField = (k, v) => { setForm(f => ({ ...f, [k]: v })); setFormError(''); };

  const onSave = async (e) => {
    e.preventDefault();
    const amount = parseFloat(form.amount);
    if (!form.name.trim()) return setFormError('Name is required.');
    if (!(amount > 0 && amount <= MAX_AMOUNT)) return setFormError('Amount must be greater than 0 and at most 1,000,000.00');
    if (!form.category_id) return setFormError('Choose a category.');
    if (!form.next_due_date) return setFormError('Choose the next due date.');
    const body = {
      name: form.name.trim(), amount, category_id: Number(form.category_id),
      frequency: form.frequency, next_due_date: form.next_due_date,
    };
    try {
      if (form.bill_id) await updateBill(form.bill_id, body);
      else await createBill(body);
      setForm(null);
      load();
    } catch (err) { setFormError(err.message); }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-3xl font-bold text-gray-900">Bills</h1>
          <p className="text-gray-600 mt-1">Rent, subscriptions and utilities that repeat. Marking one paid records the expense for you.</p>
        </div>
        <button onClick={() => openForm({})} className="flex items-center gap-2 px-4 py-2 bg-indigo-600 text-white rounded-lg hover:bg-indigo-700">
          <PlusCircle className="w-5 h-5" /> Add bill
        </button>
      </div>

      <Alert message={error} onDismiss={() => setError('')} />
      {notice && (
        <div role="status" className="flex items-center gap-2 p-3 rounded-lg text-sm bg-green-50 text-green-800 border border-green-100">
          <Check className="w-4 h-4" /><span className="flex-1">{notice}</span>
          <button onClick={() => setNotice('')} aria-label="Dismiss"><X className="w-4 h-4" /></button>
        </div>
      )}

      {/* Upcoming */}
      <section className="bg-white rounded-xl shadow p-6">
        <div className="flex items-baseline justify-between mb-4">
          <h2 className="text-lg font-semibold">Due in the next {pluralize(upcoming.days, 'day')}</h2>
          <span className="text-lg font-bold text-gray-900">{formatCurrency(upcoming.total)}</span>
        </div>
        {upcoming.bills.length === 0 ? <p className="text-sm text-gray-500">Nothing due.</p> : (
          <ul className="divide-y">
            {upcoming.bills.map(item => (
              <li key={`${item.bill_id}-${item.due_date}`} className="flex flex-wrap items-center gap-3 py-3">
                <div className={`w-28 text-sm ${item.overdue ? 'text-red-600 font-medium' : 'text-gray-600'}`}>
                  {fmtDate(item.due_date)}{item.overdue && <span className="block text-xs">Overdue</span>}
                </div>
                <div className="flex-1 min-w-0">
                  <div className="font-medium text-gray-900 truncate">{item.name}</div>
                  <div className="text-xs text-gray-500">{item.category_name} · {FREQ_LABEL[item.frequency]}</div>
                </div>
                <div className="font-semibold">{formatCurrency(item.amount)}</div>
                {item.is_next ? (
                  <button onClick={() => onPay(item)} disabled={busyId === `pay-${item.bill_id}`}
                    className="px-3 py-1.5 text-sm bg-green-600 text-white rounded-lg hover:bg-green-700 disabled:opacity-50">
                    Mark paid
                  </button>
                ) : <span className="w-[5.5rem] text-xs text-gray-400 text-center">Later</span>}
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Suggestions */}
      {suggestions.length > 0 && (
        <section className="bg-indigo-50 border border-indigo-100 rounded-xl p-6">
          <h2 className="text-lg font-semibold text-indigo-900">Looks recurring</h2>
          <p className="text-sm text-indigo-800 mb-3">These expenses repeat regularly. Add one as a bill to see it coming; nothing is added until you confirm.</p>
          <ul className="space-y-2">
            {suggestions.map(s => (
              <li key={s.name} className="flex flex-wrap items-center gap-3 bg-white rounded-lg p-3">
                <div className="flex-1 min-w-0">
                  <div className="font-medium truncate">{s.name}</div>
                  <div className="text-xs text-gray-500">
                    {FREQ_LABEL[s.frequency]} · {s.occurrences} times · last {fmtDate(s.last_date)} · next {fmtDate(s.next_due_date)}
                  </div>
                </div>
                <div className="font-semibold">{formatCurrency(s.amount)}</div>
                <button onClick={() => openForm({ name: s.name, amount: String(s.amount), category_id: String(s.category_id),
                    frequency: s.frequency, next_due_date: s.next_due_date })}
                  className="px-3 py-1.5 text-sm border border-indigo-300 text-indigo-700 rounded-lg hover:bg-indigo-100">
                  Review &amp; add
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}

      {/* All bills */}
      <section className="bg-white rounded-xl shadow p-6">
        <h2 className="text-lg font-semibold mb-4">All bills</h2>
        {bills.length === 0 ? <p className="text-sm text-gray-500">No bills yet.</p> : (
          <ul className="divide-y">
            {bills.map(b => (
              <li key={b.bill_id} className={`flex flex-wrap items-center gap-3 py-3 ${b.is_active ? '' : 'opacity-60'}`}>
                <div className="flex-1 min-w-0">
                  <div className="font-medium truncate">{b.name}{!b.is_active && <span className="ml-2 text-xs text-gray-500">(paused)</span>}</div>
                  <div className="text-xs text-gray-500">{b.category_name} · {FREQ_LABEL[b.frequency]} · next {fmtDate(b.next_due_date)}</div>
                </div>
                <div className="font-semibold">{formatCurrency(b.amount)}</div>
                <div className="flex gap-1">
                  <button onClick={() => openForm({ bill_id: b.bill_id, name: b.name, amount: String(b.amount),
                      category_id: String(b.category_id), frequency: b.frequency, next_due_date: b.next_due_date })}
                    aria-label={`Edit ${b.name}`} className="p-2 text-gray-500 hover:text-indigo-600"><Pencil className="w-4 h-4" /></button>
                  <button onClick={() => onToggle(b)} disabled={busyId === b.bill_id}
                    aria-label={b.is_active ? `Pause ${b.name}` : `Resume ${b.name}`} className="p-2 text-gray-500 hover:text-amber-600">
                    {b.is_active ? <Pause className="w-4 h-4" /> : <Play className="w-4 h-4" />}
                  </button>
                  <button onClick={() => onDelete(b)} disabled={busyId === b.bill_id}
                    aria-label={`Delete ${b.name}`} className="p-2 text-red-400 hover:text-red-700"><Trash2 className="w-4 h-4" /></button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Add / edit */}
      {form && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center p-4 z-50" role="dialog" aria-modal="true">
          <form onSubmit={onSave} className="bg-white rounded-xl shadow-xl p-6 w-full max-w-md space-y-4">
            <div className="flex justify-between items-center">
              <h3 className="text-lg font-semibold">{form.bill_id ? 'Edit bill' : 'Add bill'}</h3>
              <button type="button" onClick={() => setForm(null)} aria-label="Close"><X className="w-5 h-5" /></button>
            </div>
            {form.bill_id && <p className="text-xs text-gray-500">Changes apply to future payments; expenses already recorded stay as they are.</p>}
            <label className="block text-sm">Name
              <input value={form.name} maxLength={100} onChange={e => setField('name', e.target.value)}
                className="mt-1 w-full px-3 py-2 border border-gray-300 rounded-lg" required />
            </label>
            <label className="block text-sm">Amount ($)
              <input type="number" step="0.01" min="0.01" max={MAX_AMOUNT} value={form.amount}
                onChange={e => setField('amount', e.target.value)} className="mt-1 w-full px-3 py-2 border border-gray-300 rounded-lg" required />
            </label>
            <label className="block text-sm">Category
              <select value={form.category_id} onChange={e => setField('category_id', e.target.value)}
                className="mt-1 w-full px-3 py-2 border border-gray-300 rounded-lg" required>
                <option value="">Choose…</option>
                {categories.map(c => <option key={c.category_id} value={c.category_id}>{c.name}</option>)}
              </select>
            </label>
            <div className="grid grid-cols-2 gap-3">
              <label className="block text-sm">Repeats
                <select value={form.frequency} onChange={e => setField('frequency', e.target.value)}
                  className="mt-1 w-full px-3 py-2 border border-gray-300 rounded-lg">
                  {Object.entries(FREQ_LABEL).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                </select>
              </label>
              <label className="block text-sm">Next due
                <input type="date" value={form.next_due_date} onChange={e => setField('next_due_date', e.target.value)}
                  className="mt-1 w-full px-3 py-2 border border-gray-300 rounded-lg" required />
              </label>
            </div>
            {form.frequency === 'monthly' && Number(form.next_due_date?.slice(8)) > 28 && (
              <p className="text-xs text-gray-500">In shorter months this bill is due on the last day of the month.</p>
            )}
            {formError && <p role="alert" className="text-sm text-red-600">{formError}</p>}
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setForm(null)} className="px-4 py-2 border rounded-lg">Cancel</button>
              <button type="submit" className="px-4 py-2 bg-indigo-600 text-white rounded-lg">Save</button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

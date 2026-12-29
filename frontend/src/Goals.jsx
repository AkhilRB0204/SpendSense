// Savings goals: progress bars, the server's one-sentence forecast, contributions and the
// "how much I can save per month" setting. Every figure shown here is computed on the server.
import React, { useCallback, useEffect, useState } from 'react';
import { AlertTriangle, Check, ChevronDown, ChevronUp, Pencil, PlusCircle, Trash2, X } from 'lucide-react';
import {
  listGoals, getGoal, createGoal, updateGoal, deleteGoal,
  addContribution, updateContribution, deleteContribution, getSavingsSettings, setSavingsSettings,
} from './services/goalsApi';
import { formatCurrency } from './utils/format';
import PrivacyNotice from './PrivacyNotice';
import { DISCLAIMER, STATUS } from './utils/goals';

const today = () => new Date().toLocaleDateString('en-CA');   // YYYY-MM-DD in the user's time zone
const input = 'px-3 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-indigo-500';

function Alert({ message, onDismiss }) {
  if (!message) return null;
  return (
    <div role="alert" className="flex items-start gap-2 p-3 rounded-lg text-sm bg-red-50 text-red-700 border border-red-100">
      <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" /><span className="flex-1">{message}</span>
      {onDismiss && <button onClick={onDismiss} aria-label="Dismiss" className="text-red-400 hover:text-red-700"><X className="w-4 h-4" /></button>}
    </div>
  );
}

export function ProgressBar({ percent, status }) {
  return (
    <div className="h-3 bg-gray-100 rounded-full overflow-hidden" role="progressbar"
      aria-valuenow={Math.round(percent)} aria-valuemin={0} aria-valuemax={100}>
      <div className={`h-full rounded-full transition-all ${STATUS[status]?.bar || 'bg-indigo-500'}`}
        style={{ width: `${Math.min(100, percent)}%` }} />
    </div>
  );
}

function MonthlySetting({ onSaved }) {
  const [value, setValue] = useState('');
  const [saved, setSaved] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    getSavingsSettings().then(s => { setSaved(s.monthly_savings); setValue(s.monthly_savings ?? ''); })
      .catch(e => setError(e.message));
  }, []);
  const save = async (monthly) => {
    setError('');
    try {
      const s = await setSavingsSettings(monthly);
      setSaved(s.monthly_savings); setValue(s.monthly_savings ?? ''); onSaved();
    } catch (e) { setError(e.message); }
  };
  return (
    <div className="bg-white rounded-xl shadow p-6 space-y-3">
      <h2 className="text-lg font-semibold">How much can you save per month?</h2>
      <p className="text-sm text-gray-600">SpendSense doesn't track income, so forecasts use this figure. It's shared across your goals, soonest target date first.</p>
      <form className="flex flex-wrap items-center gap-3" onSubmit={e => { e.preventDefault(); save(value === '' ? null : value); }}>
        <input type="number" step="0.01" min="0.01" max="1000000" value={value} placeholder="e.g. 300"
          onChange={e => setValue(e.target.value)} className={`${input} w-40`} aria-label="Monthly savings" />
        <button className="px-4 py-2 bg-indigo-600 text-white rounded-lg">Save</button>
        {saved != null && <button type="button" onClick={() => save(null)} className="text-sm text-gray-600 underline">Clear</button>}
        <span className="text-sm text-gray-500">{saved != null ? `Currently ${formatCurrency(saved)} a month` : 'Not set'}</span>
      </form>
      <Alert message={error} onDismiss={() => setError('')} />
    </div>
  );
}

function GoalForm({ initial, onSubmit, onCancel, submitLabel }) {
  const [f, setF] = useState(initial);
  const [error, setError] = useState('');
  const submit = async (e) => {
    e.preventDefault(); setError('');
    try { await onSubmit(f); } catch (err) { setError(err.message); }
  };
  return (
    <form onSubmit={submit} className="space-y-3">
      <div className="grid sm:grid-cols-3 gap-3">
        <label className="block text-sm"><span className="font-medium text-gray-700">Name</span>
          <input required maxLength={100} value={f.name} onChange={e => setF({ ...f, name: e.target.value })} className={`${input} mt-1 w-full`} />
        </label>
        <label className="block text-sm"><span className="font-medium text-gray-700">Target amount</span>
          <input required type="number" step="0.01" min="0.01" max="1000000" value={f.target_amount}
            onChange={e => setF({ ...f, target_amount: e.target.value })} className={`${input} mt-1 w-full`} />
        </label>
        <label className="block text-sm"><span className="font-medium text-gray-700">Target date</span>
          <input required type="date" value={f.target_date} onChange={e => setF({ ...f, target_date: e.target.value })} className={`${input} mt-1 w-full`} />
        </label>
      </div>
      <PrivacyNotice />
      <Alert message={error} onDismiss={() => setError('')} />
      <div className="flex gap-2">
        <button className="px-4 py-2 bg-indigo-600 text-white rounded-lg">{submitLabel}</button>
        {onCancel && <button type="button" onClick={onCancel} className="px-4 py-2 border rounded-lg">Cancel</button>}
      </div>
    </form>
  );
}

function Contributions({ goalId, onChanged }) {
  const [items, setItems] = useState(null);
  const [form, setForm] = useState({ amount: '', contributed_on: today(), note: '' });
  const [editing, setEditing] = useState(null);   // {contribution_id, amount, contributed_on, note}
  const [error, setError] = useState('');
  const load = useCallback(() => getGoal(goalId).then(g => setItems(g.contributions)).catch(e => setError(e.message)), [goalId]);
  useEffect(() => { load(); }, [load]);
  const after = async (p) => { setError(''); try { await p; await load(); onChanged(); return true; } catch (e) { setError(e.message); return false; } };

  const add = async (e) => {
    e.preventDefault();
    if (await after(addContribution(goalId, { ...form, note: form.note || null }))) setForm({ amount: '', contributed_on: today(), note: '' });
  };
  const saveEdit = async () => {
    const { contribution_id, ...fields } = editing;
    if (await after(updateContribution(goalId, contribution_id, { ...fields, note: fields.note || null }))) setEditing(null);
  };

  return (
    <div className="mt-4 border-t pt-4 space-y-3">
      <form onSubmit={add} className="flex flex-wrap items-end gap-2">
        <input required type="number" step="0.01" min="0.01" max="1000000" placeholder="Amount" value={form.amount}
          onChange={e => setForm({ ...form, amount: e.target.value })} className={`${input} w-32`} aria-label="Amount" />
        <input required type="date" max={today()} value={form.contributed_on}
          onChange={e => setForm({ ...form, contributed_on: e.target.value })} className={input} aria-label="Date" />
        <input maxLength={255} placeholder="Note (optional)" value={form.note}
          onChange={e => setForm({ ...form, note: e.target.value })} className={`${input} flex-1 min-w-[10rem]`} aria-label="Note" />
        <button className="px-3 py-2 bg-indigo-600 text-white rounded-lg flex items-center gap-1"><PlusCircle className="w-4 h-4" />Add</button>
      </form>
      <PrivacyNotice />
      <Alert message={error} onDismiss={() => setError('')} />
      {items && items.length === 0 && <p className="text-sm text-gray-500">No contributions yet.</p>}
      {items && items.length > 0 && (
        <ul className="divide-y text-sm">
          {items.map(c => editing?.contribution_id === c.contribution_id ? (
            <li key={c.contribution_id} className="py-2 flex flex-wrap items-center gap-2">
              <input type="number" step="0.01" value={editing.amount} onChange={e => setEditing({ ...editing, amount: e.target.value })} className={`${input} w-28`} aria-label="Amount" />
              <input type="date" max={today()} value={editing.contributed_on} onChange={e => setEditing({ ...editing, contributed_on: e.target.value })} className={input} aria-label="Date" />
              <input maxLength={255} value={editing.note ?? ''} onChange={e => setEditing({ ...editing, note: e.target.value })} className={`${input} flex-1`} aria-label="Note" />
              <button onClick={saveEdit} aria-label="Save" className="p-2 text-green-700"><Check className="w-4 h-4" /></button>
              <button onClick={() => setEditing(null)} aria-label="Cancel" className="p-2 text-gray-500"><X className="w-4 h-4" /></button>
            </li>
          ) : (
            <li key={c.contribution_id} className="py-2 flex items-center gap-3">
              <span className="w-24 text-gray-600">{c.contributed_on}</span>
              <span className="w-24 font-medium">{formatCurrency(c.amount)}</span>
              <span className="flex-1 text-gray-600 truncate" title={c.note || ''}>{c.note}</span>
              <button onClick={() => setEditing({ contribution_id: c.contribution_id, amount: c.amount, contributed_on: c.contributed_on, note: c.note })}
                aria-label="Edit contribution" className="p-1 text-gray-500 hover:text-indigo-600"><Pencil className="w-4 h-4" /></button>
              <button onClick={() => window.confirm('Delete this contribution?') && after(deleteContribution(goalId, c.contribution_id))}
                aria-label="Delete contribution" className="p-1 text-gray-500 hover:text-red-600"><Trash2 className="w-4 h-4" /></button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function GoalCard({ goal, onChanged, setError }) {
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const st = STATUS[goal.forecast.status];
  const remove = async () => {
    if (!window.confirm(`Delete "${goal.name}" and its contributions?`)) return;
    try { await deleteGoal(goal.goal_id); onChanged(); } catch (e) { setError(e.message); }
  };
  return (
    <div className="bg-white rounded-xl shadow p-6">
      {editing ? (
        <GoalForm submitLabel="Save" onCancel={() => setEditing(false)}
          initial={{ name: goal.name, target_amount: goal.target_amount, target_date: goal.target_date }}
          onSubmit={async (f) => { await updateGoal(goal.goal_id, f); setEditing(false); onChanged(); }} />
      ) : (
        <>
          <div className="flex items-start justify-between gap-3">
            <div>
              <h3 className="text-lg font-semibold text-gray-900">{goal.name}</h3>
              <p className="text-sm text-gray-600">{formatCurrency(goal.saved)} of {formatCurrency(goal.target_amount)} · target {goal.target_date}</p>
            </div>
            <div className="flex items-center gap-1">
              <span className={`px-2 py-1 rounded-full text-xs font-medium ${st.cls}`}>{st.label}</span>
              <button onClick={() => setEditing(true)} aria-label="Edit goal" className="p-2 text-gray-500 hover:text-indigo-600"><Pencil className="w-4 h-4" /></button>
              <button onClick={remove} aria-label="Delete goal" className="p-2 text-gray-500 hover:text-red-600"><Trash2 className="w-4 h-4" /></button>
            </div>
          </div>
          <div className="mt-3"><ProgressBar percent={goal.percent} status={goal.forecast.status} /></div>
          <div className="mt-1 text-xs text-gray-500">{goal.percent.toFixed(0)}% saved · {formatCurrency(goal.remaining)} to go</div>
          <p className="mt-3 text-sm text-gray-800">{goal.forecast.sentence}</p>
          <button onClick={() => setOpen(o => !o)} className="mt-3 text-sm text-indigo-600 flex items-center gap-1">
            {open ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />} Contributions
          </button>
          {open && <Contributions goalId={goal.goal_id} onChanged={onChanged} />}
        </>
      )}
    </div>
  );
}

export default function Goals() {
  const [goals, setGoals] = useState(null);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState('');
  const load = useCallback(() => listGoals().then(setGoals).catch(e => setError(e.message)), []);
  useEffect(() => { load(); }, [load]);

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-gray-900">Savings goals</h1>
          <p className="text-gray-600 mt-1">{DISCLAIMER}</p>
        </div>
        {!adding && <button onClick={() => setAdding(true)} className="px-4 py-2 bg-indigo-600 text-white rounded-lg flex items-center gap-2"><PlusCircle className="w-4 h-4" />New goal</button>}
      </div>
      <Alert message={error} onDismiss={() => setError('')} />
      <MonthlySetting onSaved={load} />
      {adding && (
        <div className="bg-white rounded-xl shadow p-6">
          <h2 className="text-lg font-semibold mb-3">New goal</h2>
          <GoalForm submitLabel="Create goal" onCancel={() => setAdding(false)}
            initial={{ name: '', target_amount: '', target_date: '' }}
            onSubmit={async (f) => { await createGoal(f); setAdding(false); load(); }} />
        </div>
      )}
      {goals && goals.length === 0 && !adding && <p className="text-gray-500">No goals yet. Create one to see a forecast.</p>}
      {goals && goals.map(g => <GoalCard key={g.goal_id} goal={g} onChanged={load} setError={setError} />)}
    </div>
  );
}

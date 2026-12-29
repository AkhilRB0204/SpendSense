// CSV import page: upload -> preview & map columns -> review rows & categories -> save.
// Every cell from the file is untrusted. It is only ever rendered as React text children /
// attribute values (which React escapes) — never as HTML.
import React, { useEffect, useState } from 'react';
import { Upload, AlertTriangle, Check, X } from 'lucide-react';
import { previewCsv, parseCsv, commitImport, fetchCategories, MAX_IMPORT_BYTES } from './services/importApi';
import { formatCurrency, pluralize } from './utils/format';

const BASE_FIELDS = [
  { key: 'date', label: 'Date' },
  { key: 'description', label: 'Description' },
];
const AMOUNT_FIELDS = {
  single: [{ key: 'amount', label: 'Amount' }],
  debit_credit: [{ key: 'debit', label: 'Debit (spending)' }, { key: 'credit', label: 'Credit (refunds)' }],
};
const EMPTY_MAPPING = { date: '', description: '', amount: '', debit: '', credit: '' };

function Alert({ message, onDismiss }) {
  if (!message) return null;
  return (
    <div role="alert" className="flex items-start gap-2 p-3 rounded-lg text-sm bg-red-50 text-red-700 border border-red-100">
      <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" /><span className="flex-1">{message}</span>
      {onDismiss && <button onClick={onDismiss} aria-label="Dismiss" className="text-red-400 hover:text-red-700"><X className="w-4 h-4" /></button>}
    </div>
  );
}

export default function ImportExpenses() {
  const [file, setFile] = useState(null);
  const [preview, setPreview] = useState(null);       // {headers, rows, total_rows, mapping}
  const [mapping, setMapping] = useState(EMPTY_MAPPING);
  const [amountMode, setAmountMode] = useState('single');   // 'single' | 'debit_credit'
  const [amountFormat, setAmountFormat] = useState('dot');  // 'dot' (1,234.56) | 'comma' (1.234,56)
  const [dayFirst, setDayFirst] = useState(false);
  const [positiveIsSpending, setPositiveIsSpending] = useState(false);
  const [parsed, setParsed] = useState(null);         // {rows, errors, duplicates}
  const [categories, setCategories] = useState([]);
  const [result, setResult] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => { fetchCategories().then(setCategories).catch(e => setError(e.message)); }, []);

  const reset = () => {
    setFile(null); setPreview(null); setParsed(null); setResult(null); setError('');
    setMapping(EMPTY_MAPPING); setAmountMode('single'); setAmountFormat('dot');
  };

  // The amount format follows the guess for the chosen amount (or debit) column; the user can override it
  const guessFormat = (p, col) => (col === '' || col == null ? null : p?.amount_formats?.[col]) || 'dot';

  const onFile = async (e) => {
    const f = e.target.files?.[0];
    e.target.value = '';
    reset();
    if (!f) return;
    if (!f.name.toLowerCase().endsWith('.csv')) { setError('Choose a .csv file.'); return; }
    if (f.size > MAX_IMPORT_BYTES) { setError('File is larger than 2 MB.'); return; }
    setBusy(true);
    try {
      const p = await previewCsv(f);
      setFile(f);
      setPreview(p);
      const split = p.debit_credit;
      const m = {
        date: p.mapping.date ?? '', description: p.mapping.description ?? '', amount: p.mapping.amount ?? '',
        debit: split?.debit ?? '', credit: split?.credit ?? '',
      };
      setMapping(m);
      setAmountMode(split ? 'debit_credit' : 'single');
      setAmountFormat(guessFormat(p, split ? m.debit : m.amount));
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  };

  const fields = [...BASE_FIELDS, ...AMOUNT_FIELDS[amountMode]];
  const setMap = (key, value) => {
    const col = value === '' ? '' : Number(value);
    setMapping(m => ({ ...m, [key]: col }));
    if (key === 'amount' || key === 'debit') setAmountFormat(guessFormat(preview, col));
    setParsed(null);
  };
  const changeMode = (mode) => {
    setAmountMode(mode);
    setAmountFormat(guessFormat(preview, mode === 'debit_credit' ? mapping.debit : mapping.amount));
    setParsed(null);
  };
  const mappingReady = fields.every(f => mapping[f.key] !== '') &&
    new Set(fields.map(f => mapping[f.key])).size === fields.length;

  const onReview = async () => {
    setBusy(true); setError('');
    try { setParsed(await parseCsv(file, mapping, { dayFirst, positiveIsSpending, amountMode, amountFormat })); }
    catch (err) { setError(err.message); }
    finally { setBusy(false); }
  };

  const setCategory = (rowNo, value) => setParsed(p => ({
    ...p, rows: p.rows.map(r => (r.row === rowNo ? { ...r, category_id: value ? Number(value) : null } : r)),
  }));

  // Flagged duplicates (already in your expenses, or repeated in this file) are skipped unless kept
  const setKeep = (rowNo, keep) => setParsed(p => ({
    ...p, rows: p.rows.map(r => (r.row === rowNo ? { ...r, keep } : r)),
  }));
  const toSave = parsed ? parsed.rows.filter(r => !r.duplicate || r.keep) : [];
  const skippedDuplicates = parsed ? parsed.rows.filter(r => r.duplicate && !r.keep).length : 0;
  const missingCategory = toSave.filter(r => !r.category_id).length;

  const onSave = async () => {
    setBusy(true); setError('');
    try {
      const rows = toSave.map(({ row, date, description, amount, category_id, duplicate }) =>
        ({ row, date, description, amount, category_id, keep_duplicate: Boolean(duplicate) }));
      setResult(await commitImport(rows));
      setParsed(null); setPreview(null); setFile(null);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-bold text-gray-900">Import expenses</h1>
        <p className="text-gray-600 mt-1">Upload a CSV export from your bank or card. The file itself is never stored, and card and account numbers are masked.</p>
      </div>

      <Alert message={error} onDismiss={() => setError('')} />

      {result && (
        <div role="status" className="p-4 rounded-lg bg-green-50 border border-green-100 text-green-800 flex items-start gap-2">
          <Check className="w-5 h-5 mt-0.5" />
          <div className="flex-1">
            Imported {pluralize(result.imported, 'expense')}.
            {result.skipped_duplicates > 0 && ` Skipped ${pluralize(result.skipped_duplicates, 'likely duplicate')}.`}
          </div>
          <button onClick={reset} className="text-sm font-medium underline">Import another file</button>
        </div>
      )}

      {/* Step 1: choose a file */}
      <div className="bg-white rounded-xl shadow p-6">
        <label className="flex flex-col items-center justify-center gap-2 border-2 border-dashed border-gray-300 rounded-lg p-8 cursor-pointer hover:border-indigo-400">
          <Upload className="w-8 h-8 text-indigo-500" />
          <span className="font-medium text-gray-800">{file ? file.name : 'Choose a .csv file'}</span>
          <span className="text-sm text-gray-500">Up to 2 MB</span>
          <input type="file" accept=".csv,text/csv" className="sr-only" onChange={onFile} disabled={busy} />
        </label>
      </div>

      {/* Step 2: preview and map columns */}
      {preview && (
        <div className="bg-white rounded-xl shadow p-6 space-y-4">
          <h2 className="text-lg font-semibold">Preview <span className="text-sm font-normal text-gray-500">(first {preview.rows.length} of {pluralize(preview.total_rows, 'row')})</span></h2>
          <div className="overflow-x-auto border rounded-lg">
            <table className="min-w-full text-sm">
              <thead className="bg-gray-50">
                <tr>{preview.headers.map((h, i) => <th key={i} className="px-3 py-2 text-left font-medium text-gray-700 whitespace-nowrap">{h || `Column ${i + 1}`}</th>)}</tr>
              </thead>
              <tbody>
                {preview.rows.map((cells, r) => (
                  <tr key={r} className="border-t">
                    {preview.headers.map((_, c) => <td key={c} className="px-3 py-1.5 text-gray-800 whitespace-nowrap max-w-xs truncate" title={cells[c] ?? ''}>{cells[c] ?? ''}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="flex flex-wrap gap-6 text-sm" role="radiogroup" aria-label="Amount columns">
            <label className="flex items-center gap-2">
              <input type="radio" name="amountMode" checked={amountMode === 'single'} onChange={() => changeMode('single')} />
              One amount column
            </label>
            <label className="flex items-center gap-2">
              <input type="radio" name="amountMode" checked={amountMode === 'debit_credit'} onChange={() => changeMode('debit_credit')} />
              Separate debit and credit columns
            </label>
          </div>
          <div className={`grid gap-4 ${amountMode === 'single' ? 'sm:grid-cols-3' : 'sm:grid-cols-4'}`}>
            {fields.map(f => (
              <label key={f.key} className="block text-sm">
                <span className="font-medium text-gray-700">{f.label} column</span>
                <select value={mapping[f.key]} onChange={e => setMap(f.key, e.target.value)}
                  className="mt-1 w-full px-3 py-2 border border-gray-300 rounded-lg">
                  <option value="">Choose…</option>
                  {preview.headers.map((h, i) => <option key={i} value={i}>{h || `Column ${i + 1}`}</option>)}
                </select>
              </label>
            ))}
          </div>
          <div className="flex flex-wrap gap-6 text-sm">
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={dayFirst} onChange={e => { setDayFirst(e.target.checked); setParsed(null); }} />
              Dates are day-first (DD/MM/YYYY)
            </label>
            <label className="flex items-center gap-2">
              Amount format
              <select value={amountFormat} onChange={e => { setAmountFormat(e.target.value); setParsed(null); }}
                className="px-2 py-1 border border-gray-300 rounded">
                <option value="dot">1,234.56</option>
                <option value="comma">1.234,56</option>
              </select>
            </label>
            {amountMode === 'single' && <label className="flex items-center gap-2">
              Spending is shown as
              <select value={positiveIsSpending ? 'pos' : 'neg'} onChange={e => { setPositiveIsSpending(e.target.value === 'pos'); setParsed(null); }}
                className="px-2 py-1 border border-gray-300 rounded">
                <option value="neg">negative amounts (most bank exports)</option>
                <option value="pos">positive amounts (most card exports)</option>
              </select>
            </label>}
          </div>
          {!mappingReady && <p className="text-sm text-gray-500">
            {amountMode === 'single'
              ? 'Pick three different columns for date, description and amount.'
              : 'Pick four different columns for date, description, debit and credit.'}
          </p>}
          <button onClick={onReview} disabled={!mappingReady || busy}
            className="px-4 py-2 bg-indigo-600 text-white rounded-lg disabled:opacity-50">Review rows</button>
        </div>
      )}

      {/* Step 3: review, fix categories, save */}
      {parsed && (
        <div className="bg-white rounded-xl shadow p-6 space-y-4">
          <h2 className="text-lg font-semibold">Review</h2>
          <p className="text-sm text-gray-700">
            {toSave.length} to import · {pluralize(skippedDuplicates, 'likely duplicate')} will be skipped · {pluralize(parsed.errors.length, 'row')} couldn't be read
          </p>

          {parsed.errors.length > 0 && (
            <details className="text-sm bg-amber-50 border border-amber-100 rounded-lg p-3" open={parsed.errors.length <= 10}>
              <summary className="cursor-pointer font-medium text-amber-800">Rows that will not be imported</summary>
              <ul className="mt-2 space-y-1 text-amber-900">
                {parsed.errors.map(e => <li key={e.row}>Row {e.row}: {e.reason}</li>)}
              </ul>
            </details>
          )}

          {parsed.rows.length > 0 && (
            <div className="overflow-x-auto border rounded-lg max-h-[32rem]">
              <table className="min-w-full text-sm">
                <thead className="bg-gray-50 sticky top-0">
                  <tr>
                    <th className="px-3 py-2 text-left">Row</th><th className="px-3 py-2 text-left">Date</th>
                    <th className="px-3 py-2 text-left">Description</th><th className="px-3 py-2 text-right">Amount</th>
                    <th className="px-3 py-2 text-left">Category</th>
                  </tr>
                </thead>
                <tbody>
                  {parsed.rows.map(r => (
                    <tr key={r.row} className={`border-t ${r.duplicate && !r.keep ? 'text-gray-400' : ''}`}>
                      <td className="px-3 py-1.5">{r.row}</td>
                      <td className="px-3 py-1.5 whitespace-nowrap">{r.date}</td>
                      <td className="px-3 py-1.5 max-w-sm truncate" title={r.description}>{r.description}</td>
                      <td className="px-3 py-1.5 text-right whitespace-nowrap">{formatCurrency(r.amount)}</td>
                      <td className="px-3 py-1.5">
                        <div className="flex items-center gap-3">
                          {(!r.duplicate || r.keep) && (
                            <select value={r.category_id ?? ''} onChange={e => setCategory(r.row, e.target.value)}
                              className={`px-2 py-1 border rounded ${r.category_id ? 'border-gray-300' : 'border-red-400'}`}>
                              <option value="">Choose…</option>
                              {categories.map(c => <option key={c.category_id} value={c.category_id}>{c.name}</option>)}
                            </select>
                          )}
                          {r.duplicate && (
                            <label className="flex items-center gap-1 text-xs whitespace-nowrap">
                              <input type="checkbox" checked={Boolean(r.keep)} onChange={e => setKeep(r.row, e.target.checked)} />
                              {r.duplicate === 'file' ? 'Repeated in this file' : 'Already in your expenses'} — {r.keep ? 'keeping' : 'keep anyway?'}
                            </label>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {missingCategory > 0 && <p className="text-sm text-red-600">Choose a category for {pluralize(missingCategory, 'row')}.</p>}
          <button onClick={onSave} disabled={busy || toSave.length === 0 || missingCategory > 0}
            className="px-4 py-2 bg-indigo-600 text-white rounded-lg disabled:opacity-50">
            Import {pluralize(toSave.length, 'expense')}
          </button>
        </div>
      )}
    </div>
  );
}

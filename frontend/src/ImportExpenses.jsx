// CSV import page: upload -> preview & map columns -> review rows & categories -> save.
// Every cell from the file is untrusted. It is only ever rendered as React text children /
// attribute values (which React escapes) — never as HTML.
import React, { useEffect, useState } from 'react';
import { Upload, AlertTriangle, Check, X } from 'lucide-react';
import { previewCsv, parseCsv, commitImport, fetchCategories, MAX_IMPORT_BYTES } from './services/importApi';
import { formatCurrency } from './utils/format';

const FIELDS = [
  { key: 'date', label: 'Date' },
  { key: 'description', label: 'Description' },
  { key: 'amount', label: 'Amount' },
];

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
  const [mapping, setMapping] = useState({ date: '', description: '', amount: '' });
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
    setMapping({ date: '', description: '', amount: '' });
  };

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
      setMapping({
        date: p.mapping.date ?? '', description: p.mapping.description ?? '', amount: p.mapping.amount ?? '',
      });
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  };

  const setMap = (key, value) => { setMapping(m => ({ ...m, [key]: value === '' ? '' : Number(value) })); setParsed(null); };
  const mappingReady = FIELDS.every(f => mapping[f.key] !== '') &&
    new Set(FIELDS.map(f => mapping[f.key])).size === FIELDS.length;

  const onReview = async () => {
    setBusy(true); setError('');
    try { setParsed(await parseCsv(file, mapping, { dayFirst, positiveIsSpending })); }
    catch (err) { setError(err.message); }
    finally { setBusy(false); }
  };

  const setCategory = (rowNo, value) => setParsed(p => ({
    ...p, rows: p.rows.map(r => (r.row === rowNo ? { ...r, category_id: value ? Number(value) : null } : r)),
  }));

  const toSave = parsed ? parsed.rows.filter(r => !r.duplicate) : [];
  const missingCategory = toSave.filter(r => !r.category_id).length;

  const onSave = async () => {
    setBusy(true); setError('');
    try {
      const rows = toSave.map(({ row, date, description, amount, category_id }) => ({ row, date, description, amount, category_id }));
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
            Imported {result.imported} expense{result.imported === 1 ? '' : 's'}.
            {result.skipped_duplicates > 0 && ` Skipped ${result.skipped_duplicates} likely duplicate${result.skipped_duplicates === 1 ? '' : 's'}.`}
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
          <h2 className="text-lg font-semibold">Preview <span className="text-sm font-normal text-gray-500">(first {preview.rows.length} of {preview.total_rows} rows)</span></h2>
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

          <div className="grid sm:grid-cols-3 gap-4">
            {FIELDS.map(f => (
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
              Spending is shown as
              <select value={positiveIsSpending ? 'pos' : 'neg'} onChange={e => { setPositiveIsSpending(e.target.value === 'pos'); setParsed(null); }}
                className="px-2 py-1 border border-gray-300 rounded">
                <option value="neg">negative amounts (most bank exports)</option>
                <option value="pos">positive amounts (most card exports)</option>
              </select>
            </label>
          </div>
          {!mappingReady && <p className="text-sm text-gray-500">Pick three different columns for date, description and amount.</p>}
          <button onClick={onReview} disabled={!mappingReady || busy}
            className="px-4 py-2 bg-indigo-600 text-white rounded-lg disabled:opacity-50">Review rows</button>
        </div>
      )}

      {/* Step 3: review, fix categories, save */}
      {parsed && (
        <div className="bg-white rounded-xl shadow p-6 space-y-4">
          <h2 className="text-lg font-semibold">Review</h2>
          <p className="text-sm text-gray-700">
            {toSave.length} to import · {parsed.duplicates} likely duplicate{parsed.duplicates === 1 ? '' : 's'} will be skipped · {parsed.errors.length} row{parsed.errors.length === 1 ? '' : 's'} couldn't be read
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
                    <tr key={r.row} className={`border-t ${r.duplicate ? 'text-gray-400' : ''}`}>
                      <td className="px-3 py-1.5">{r.row}</td>
                      <td className="px-3 py-1.5 whitespace-nowrap">{r.date}</td>
                      <td className="px-3 py-1.5 max-w-sm truncate" title={r.description}>{r.description}</td>
                      <td className="px-3 py-1.5 text-right whitespace-nowrap">{formatCurrency(r.amount)}</td>
                      <td className="px-3 py-1.5">
                        {r.duplicate ? <span className="text-xs">{r.duplicate === 'file' ? 'Repeated in this file — skipped' : 'Already in your expenses — skipped'}</span> : (
                          <select value={r.category_id ?? ''} onChange={e => setCategory(r.row, e.target.value)}
                            className={`px-2 py-1 border rounded ${r.category_id ? 'border-gray-300' : 'border-red-400'}`}>
                            <option value="">Choose…</option>
                            {categories.map(c => <option key={c.category_id} value={c.category_id}>{c.name}</option>)}
                          </select>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {missingCategory > 0 && <p className="text-sm text-red-600">Choose a category for {missingCategory} row{missingCategory === 1 ? '' : 's'}.</p>}
          <button onClick={onSave} disabled={busy || toSave.length === 0 || missingCategory > 0}
            className="px-4 py-2 bg-indigo-600 text-white rounded-lg disabled:opacity-50">
            Import {toSave.length} expense{toSave.length === 1 ? '' : 's'}
          </button>
        </div>
      )}
    </div>
  );
}

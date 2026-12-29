// Shared budgets: create or join a household, manage members, roles and invites.
// Every permission is enforced by the server; the UI only hides what a role can't do.
import React, { useCallback, useEffect, useState } from 'react';
import { AlertTriangle, Check, Copy, LogOut, PlusCircle, Trash2, Users, X } from 'lucide-react';
import {
  listHouseholds, getHousehold, createHousehold, renameHousehold, deleteHousehold, setMemberRole,
  removeMember, leaveHousehold, transferOwnership, createInvite, listInvites, revokeInvite, joinHousehold,
} from './services/householdsApi';

const input = 'px-3 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-indigo-500';
const ROLE_LABEL = { owner: 'Owner', editor: 'Editor', viewer: 'Viewer' };

function Alert({ message, onDismiss, tone = 'error' }) {
  if (!message) return null;
  const cls = tone === 'ok' ? 'bg-green-50 text-green-800 border-green-100' : 'bg-red-50 text-red-700 border-red-100';
  return (
    <div role={tone === 'ok' ? 'status' : 'alert'} className={`flex items-start gap-2 p-3 rounded-lg text-sm border ${cls}`}>
      {tone === 'ok' ? <Check className="w-4 h-4 mt-0.5" /> : <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" />}
      <span className="flex-1">{message}</span>
      {onDismiss && <button onClick={onDismiss} aria-label="Dismiss"><X className="w-4 h-4" /></button>}
    </div>
  );
}

function JoinBox({ pendingCode, onJoined, clearPending }) {
  const [code, setCode] = useState('');
  const [error, setError] = useState('');
  const join = async (c) => {
    setError('');
    try { const h = await joinHousehold(c); clearPending(); setCode(''); onJoined(h); }
    catch (e) { setError(e.message); }
  };
  return (
    <div className="bg-white rounded-xl shadow p-6 space-y-3">
      {pendingCode ? (
        <>
          <h2 className="text-lg font-semibold">You've been invited to a household</h2>
          <p className="text-sm text-gray-600">Join it to see and add shared expenses. Your personal expenses stay private.</p>
          <div className="flex gap-2">
            <button onClick={() => join(pendingCode)} className="px-4 py-2 bg-indigo-600 text-white rounded-lg">Join household</button>
            <button onClick={clearPending} className="px-4 py-2 border rounded-lg">Not now</button>
          </div>
        </>
      ) : (
        <form className="flex flex-wrap items-center gap-2" onSubmit={e => { e.preventDefault(); if (code.trim()) join(code.trim()); }}>
          <span className="text-sm font-medium text-gray-700">Have an invite code?</span>
          <input value={code} onChange={e => setCode(e.target.value)} placeholder="Paste code" autoComplete="off"
            className={`${input} flex-1 min-w-[12rem]`} aria-label="Invite code" />
          <button className="px-4 py-2 bg-indigo-600 text-white rounded-lg">Join</button>
        </form>
      )}
      <Alert message={error} onDismiss={() => setError('')} />
    </div>
  );
}

function Manage({ householdId, me, onChanged, onLeft }) {
  const [h, setH] = useState(null);
  const [invites, setInvites] = useState([]);
  const [newInvite, setNewInvite] = useState(null);   // shown once: {code, link, role, expires_at}
  const [inviteRole, setInviteRole] = useState('editor');
  const [transferTo, setTransferTo] = useState('');
  const [name, setName] = useState('');
  const [error, setError] = useState('');
  const isOwner = h?.role === 'owner';

  const load = useCallback(() => getHousehold(householdId)
    .then(async d => {
      setH(d); setName(d.name);
      setInvites(d.role === 'owner' ? await listInvites(householdId) : []);
    })
    .catch(e => setError(e.message)), [householdId]);
  useEffect(() => { load(); }, [load]);   // remounted per household (key), so a shown invite code never carries over

  const act = async (p, after) => {
    setError('');
    try { const r = await p; if (after) after(r); await load(); onChanged(); } catch (e) { setError(e.message); }
  };

  if (!h) return <Alert message={error} />;
  const others = h.members.filter(m => m.user_id !== me);

  return (
    <div className="bg-white rounded-xl shadow p-6 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        {isOwner ? (
          <form className="flex gap-2" onSubmit={e => { e.preventDefault(); act(renameHousehold(householdId, name)); }}>
            <input value={name} maxLength={100} onChange={e => setName(e.target.value)} className={input} aria-label="Household name" />
            <button className="px-3 py-2 border rounded-lg text-sm">Rename</button>
          </form>
        ) : <h2 className="text-xl font-semibold">{h.name}</h2>}
        <span className="text-sm text-gray-600">You are {ROLE_LABEL[h.role].toLowerCase()}</span>
      </div>
      <Alert message={error} onDismiss={() => setError('')} />

      <div>
        <h3 className="font-medium mb-2 flex items-center gap-2"><Users className="w-4 h-4" />Members</h3>
        <ul className="divide-y border rounded-lg">
          {h.members.map(m => (
            <li key={m.user_id} className="px-4 py-2 flex items-center gap-3 text-sm">
              <span className="flex-1">{m.name}{m.user_id === me && ' (you)'}</span>
              {isOwner && m.role !== 'owner' ? (
                <select value={m.role} onChange={e => act(setMemberRole(householdId, m.user_id, e.target.value))}
                  className="px-2 py-1 border rounded" aria-label={`Role for ${m.name}`}>
                  <option value="editor">Editor</option><option value="viewer">Viewer</option>
                </select>
              ) : <span className="text-gray-600">{ROLE_LABEL[m.role]}</span>}
              {isOwner && m.role !== 'owner' && (
                <button onClick={() => window.confirm(`Remove ${m.name}? They lose access right away; expenses they added stay.`)
                  && act(removeMember(householdId, m.user_id))} aria-label={`Remove ${m.name}`}
                  className="p-1 text-gray-500 hover:text-red-600"><Trash2 className="w-4 h-4" /></button>
              )}
            </li>
          ))}
        </ul>
        <p className="mt-2 text-xs text-gray-500">Owner: members, invites, budgets and settings. Editor: add and edit shared expenses (delete only their own). Viewer: read only.</p>
      </div>

      {isOwner && (
        <div className="space-y-2">
          <h3 className="font-medium">Invite someone</h3>
          <div className="flex flex-wrap items-center gap-2">
            <select value={inviteRole} onChange={e => setInviteRole(e.target.value)} className="px-2 py-2 border rounded-lg" aria-label="Invite role">
              <option value="editor">as editor</option><option value="viewer">as viewer</option>
            </select>
            <button onClick={() => act(createInvite(householdId, inviteRole), setNewInvite)}
              className="px-4 py-2 bg-indigo-600 text-white rounded-lg flex items-center gap-1"><PlusCircle className="w-4 h-4" />Create invite</button>
          </div>
          {newInvite && (
            <div className="p-3 rounded-lg bg-indigo-50 border border-indigo-100 text-sm space-y-1">
              <p>Share this link (or code) once. It works one time and expires {new Date(newInvite.expires_at + 'Z').toLocaleDateString()}.</p>
              <div className="flex items-center gap-2">
                <code className="flex-1 truncate bg-white px-2 py-1 rounded border">{newInvite.link}</code>
                <button onClick={() => navigator.clipboard?.writeText(newInvite.link)} aria-label="Copy link" className="p-2"><Copy className="w-4 h-4" /></button>
              </div>
              <p className="text-xs text-gray-600">You won't be able to see this code again.</p>
            </div>
          )}
          {invites.length > 0 && (
            <ul className="text-sm divide-y border rounded-lg">
              {invites.map(i => (
                <li key={i.invite_id} className="px-4 py-2 flex items-center gap-3">
                  <span className="flex-1">{ROLE_LABEL[i.role]} invite · expires {new Date(i.expires_at + 'Z').toLocaleDateString()}</span>
                  <button onClick={() => act(revokeInvite(householdId, i.invite_id))} className="text-red-600 text-xs underline">Revoke</button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3 pt-2 border-t">
        {isOwner && others.length > 0 && (
          <form className="flex items-center gap-2" onSubmit={e => {
            e.preventDefault();
            const target = others.find(m => String(m.user_id) === transferTo);
            if (target && window.confirm(`Make ${target.name} the owner? You'll become an editor.`)) act(transferOwnership(householdId, target.user_id));
          }}>
            <select value={transferTo} onChange={e => setTransferTo(e.target.value)} className="px-2 py-2 border rounded-lg" aria-label="New owner">
              <option value="">Transfer ownership to…</option>
              {others.map(m => <option key={m.user_id} value={m.user_id}>{m.name}</option>)}
            </select>
            <button disabled={!transferTo} className="px-3 py-2 border rounded-lg text-sm disabled:opacity-50">Transfer</button>
          </form>
        )}
        {!isOwner && (
          <button onClick={() => window.confirm('Leave this household?') && act(leaveHousehold(householdId), onLeft)}
            className="px-3 py-2 border rounded-lg text-sm flex items-center gap-1"><LogOut className="w-4 h-4" />Leave household</button>
        )}
        {isOwner && others.length === 0 && (
          <button onClick={() => window.confirm('Delete this household and hide its shared data?') && act(deleteHousehold(householdId), onLeft)}
            className="px-3 py-2 border border-red-200 text-red-700 rounded-lg text-sm">Delete household</button>
        )}
      </div>
    </div>
  );
}

export default function Households({ user, pendingCode, clearPending, onHouseholdsChanged, onSwitch }) {
  const [list, setList] = useState(null);
  const [selected, setSelected] = useState(null);
  const [name, setName] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback(() => listHouseholds().then(l => {
    setList(l); setSelected(s => (l.some(h => h.household_id === s) ? s : l[0]?.household_id ?? null));
  }).catch(e => setError(e.message)), []);
  useEffect(() => { load(); }, [load]);
  const changed = () => { load(); onHouseholdsChanged(); };

  if (user.is_guest) {
    return (
      <div className="space-y-4">
        <h1 className="text-3xl font-bold text-gray-900">Shared budgets</h1>
        <Alert message="Create an account to use shared budgets. Demo accounts can't create or join households." />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-bold text-gray-900">Shared budgets</h1>
        <p className="text-gray-600 mt-1">Share expenses and budgets with roommates or a partner. Your personal data never appears in a household.</p>
      </div>
      <Alert message={error} onDismiss={() => setError('')} />
      <Alert message={notice} onDismiss={() => setNotice('')} tone="ok" />
      <JoinBox pendingCode={pendingCode} clearPending={clearPending}
        onJoined={(h) => { setNotice(`You joined ${h.name} as ${h.role}.`); changed(); setSelected(h.household_id); }} />
      <form className="bg-white rounded-xl shadow p-6 flex flex-wrap items-center gap-2" onSubmit={async e => {
        e.preventDefault(); setError('');
        try { const h = await createHousehold(name); setName(''); changed(); setSelected(h.household_id); }
        catch (err) { setError(err.message); }
      }}>
        <span className="text-sm font-medium text-gray-700">New household</span>
        <input required maxLength={100} value={name} onChange={e => setName(e.target.value)} placeholder="e.g. Flat 4B"
          className={`${input} flex-1 min-w-[12rem]`} aria-label="New household name" />
        <button className="px-4 py-2 bg-indigo-600 text-white rounded-lg">Create</button>
      </form>
      {list && list.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {list.map(h => (
            <button key={h.household_id} onClick={() => setSelected(h.household_id)}
              className={`px-3 py-2 rounded-lg text-sm border ${selected === h.household_id ? 'bg-indigo-100 border-indigo-300 text-indigo-800' : 'bg-white'}`}>
              {h.name} · {ROLE_LABEL[h.role]}
            </button>
          ))}
          {selected && <button onClick={() => onSwitch(selected)} className="px-3 py-2 text-sm text-indigo-700 underline">Open this household's view</button>}
        </div>
      )}
      {selected && <Manage key={selected} householdId={selected} me={user.user_id} onChanged={changed}
        onLeft={() => { setSelected(null); changed(); }} />}
    </div>
  );
}

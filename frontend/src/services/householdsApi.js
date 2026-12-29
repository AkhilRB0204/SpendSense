// services/householdsApi.js — shared budgets. Roles are enforced by the server.
import { readError } from './api';

const API_BASE = import.meta.env.VITE_API_URL || 'http://127.0.0.1:8000';

function headers() {
  const token = localStorage.getItem('access_token');
  return { 'Content-Type': 'application/json', ...(token && { Authorization: `Bearer ${token}` }) };
}

async function request(path, options = {}, fallback = 'Something went wrong') {
  const response = await fetch(`${API_BASE}${path}`, { ...options, headers: headers() });
  if (response.status === 401) {
    localStorage.removeItem('access_token');
    window.location.reload();
  }
  if (!response.ok) throw new Error(await readError(response, fallback));
  return response.status === 204 ? null : response.json();
}

const send = (method, body) => ({ method, body: JSON.stringify(body) });

export const listHouseholds = () => request('/households', {}, "Couldn't load households");
export const getHousehold = (id) => request(`/households/${id}`, {}, "Couldn't load the household");
export const createHousehold = (name) => request('/households', send('POST', { name }), "Couldn't create the household");
export const renameHousehold = (id, name) => request(`/households/${id}`, send('PUT', { name }), "Couldn't rename the household");
export const deleteHousehold = (id) => request(`/households/${id}`, { method: 'DELETE' }, "Couldn't delete the household");
export const setMemberRole = (id, userId, role) =>
  request(`/households/${id}/members/${userId}`, send('PUT', { role }), "Couldn't change the role");
export const removeMember = (id, userId) =>
  request(`/households/${id}/members/${userId}`, { method: 'DELETE' }, "Couldn't remove the member");
export const leaveHousehold = (id) => request(`/households/${id}/leave`, { method: 'POST' }, "Couldn't leave the household");
export const transferOwnership = (id, userId) =>
  request(`/households/${id}/transfer`, send('POST', { user_id: userId }), "Couldn't transfer ownership");
export const createInvite = (id, role) => request(`/households/${id}/invites`, send('POST', { role }), "Couldn't create the invite");
export const listInvites = (id) => request(`/households/${id}/invites`, {}, "Couldn't load invites");
export const revokeInvite = (id, inviteId) =>
  request(`/households/${id}/invites/${inviteId}`, { method: 'DELETE' }, "Couldn't revoke the invite");
// The code goes in the body only, never in the URL
export const joinHousehold = (code) => request('/households/join', send('POST', { code }), "Couldn't join the household");

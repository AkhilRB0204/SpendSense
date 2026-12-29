// services/goalsApi.js — savings goals endpoints. Progress and forecasts are computed on the server.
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

export const listGoals = () => request('/goals', {}, "Couldn't load goals");
export const goalsSummary = () => request('/goals/summary', {}, "Couldn't load goals");
export const getGoal = (id) => request(`/goals/${id}`, {}, "Couldn't load the goal");
export const createGoal = (goal) => request('/goals', send('POST', goal), "Couldn't save the goal");
export const updateGoal = (id, fields) => request(`/goals/${id}`, send('PUT', fields), "Couldn't update the goal");
export const deleteGoal = (id) => request(`/goals/${id}`, { method: 'DELETE' }, "Couldn't delete the goal");

export const addContribution = (goalId, c) =>
  request(`/goals/${goalId}/contributions`, send('POST', c), "Couldn't add the contribution");
export const updateContribution = (goalId, id, fields) =>
  request(`/goals/${goalId}/contributions/${id}`, send('PUT', fields), "Couldn't update the contribution");
export const deleteContribution = (goalId, id) =>
  request(`/goals/${goalId}/contributions/${id}`, { method: 'DELETE' }, "Couldn't delete the contribution");

export const getSavingsSettings = () => request('/users/me/savings-settings', {}, "Couldn't load your settings");
export const setSavingsSettings = (monthly) =>
  request('/users/me/savings-settings', send('PUT', { monthly_savings: monthly }), "Couldn't save your settings");

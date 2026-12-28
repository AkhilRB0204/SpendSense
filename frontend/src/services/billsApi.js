// services/billsApi.js — recurring bills endpoints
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
  return response.json();
}

export const listBills = () => request('/bills', {}, "Couldn't load bills");
export const upcomingBills = (days = 30) => request(`/bills/upcoming?days=${days}`, {}, "Couldn't load upcoming bills");
export const billSuggestions = () => request('/bills/suggestions', {}, "Couldn't load suggestions");
export const listCategories = () => request('/categories', {}, "Couldn't load categories");

export const createBill = (bill) =>
  request('/bills', { method: 'POST', body: JSON.stringify(bill) }, "Couldn't save the bill");
export const updateBill = (id, fields) =>
  request(`/bills/${id}`, { method: 'PUT', body: JSON.stringify(fields) }, "Couldn't update the bill");
export const deleteBill = (id) =>
  request(`/bills/${id}`, { method: 'DELETE' }, "Couldn't delete the bill");
// dueDate guards against paying the same occurrence twice (double click, two tabs)
export const payBill = (id, dueDate) =>
  request(`/bills/${id}/pay`, { method: 'POST', body: JSON.stringify({ due_date: dueDate }) }, "Couldn't mark the bill paid");

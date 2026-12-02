// utils/format.js

const dollarsAndCents = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const wholeDollars = new Intl.NumberFormat('en-US', {
  style: 'currency', currency: 'USD', minimumFractionDigits: 0, maximumFractionDigits: 0
});

// Every currency value in the app goes through here: 1568.14 -> "$1,568.14".
// { whole: true } drops the cents, for chart axes and other tight spaces: "$1,568".
export function formatCurrency(value, { whole = false } = {}) {
  const n = Number(value);
  return (whole ? wholeDollars : dollarsAndCents).format(Number.isFinite(n) ? n : 0);
}

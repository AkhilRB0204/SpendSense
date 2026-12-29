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

// pluralize(1, 'category') -> "1 category"; pluralize(2, 'category') -> "2 categories".
// Pass the plural yourself for irregular words: pluralize(n, 'person', 'people').
export function pluralize(count, word, plural) {
  if (count === 1) return `${count} ${word}`;
  if (!plural) {
    if (/[^aeiou]y$/.test(word)) plural = word.slice(0, -1) + 'ies';
    else if (/(s|x|z|ch|sh)$/.test(word)) plural = word + 'es';
    else plural = word + 's';
  }
  return `${count} ${plural}`;
}

// A date as MM/DD/YYYY in the user's local time zone (the format the expense form accepts).
// Used for the expense form's date placeholder, so it always shows today.
export function todayMDY(now = new Date()) {
  const pad = n => String(n).padStart(2, '0');
  return `${pad(now.getMonth() + 1)}/${pad(now.getDate())}/${now.getFullYear()}`;
}

// Shared by the Goals page and the dashboard card
export const DISCLAIMER = 'Forecasts are estimates, not financial advice.';

export const STATUS = {
  reached:            { label: 'Reached',          cls: 'bg-green-100 text-green-800', bar: 'bg-green-500' },
  ahead:              { label: 'Ahead',            cls: 'bg-green-100 text-green-800', bar: 'bg-green-500' },
  on_track:           { label: 'On track',         cls: 'bg-indigo-100 text-indigo-800', bar: 'bg-indigo-500' },
  behind:             { label: 'Behind',           cls: 'bg-yellow-100 text-yellow-800', bar: 'bg-yellow-500' },
  target_date_passed: { label: 'Target date passed', cls: 'bg-red-100 text-red-800', bar: 'bg-red-500' },
  no_forecast:        { label: 'No forecast yet',  cls: 'bg-gray-100 text-gray-700', bar: 'bg-gray-400' },
};

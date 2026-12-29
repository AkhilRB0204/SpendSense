// Shown while the API is waking up from Render's free-plan sleep (see services/coldStart.js).
import React, { useEffect, useState } from 'react';
import { WAKING_MESSAGE } from './services/coldStart';
import { useColdStart } from './services/useColdStart';

export default function ColdStartBanner() {
  const { waking, since } = useColdStart();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!waking) return undefined;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [waking]);
  if (!waking) return null;
  const seconds = Math.max(3, Math.round((now - since) / 1000));   // it only appears after 3 s
  return (
    <div role="status" aria-live="polite"
      className="fixed inset-x-0 top-0 z-[60] bg-amber-50 border-b border-amber-200 text-amber-900 shadow-sm">
      <div className="max-w-7xl mx-auto px-4 py-3 flex items-start gap-3 text-sm">
        <span aria-hidden="true" className="mt-0.5 h-4 w-4 flex-shrink-0 rounded-full border-2 border-amber-600 border-t-transparent animate-spin" />
        <p className="min-w-0 flex-1">
          {WAKING_MESSAGE}
          <span className="whitespace-nowrap text-amber-700"> · {seconds} s</span>
        </p>
      </div>
    </div>
  );
}

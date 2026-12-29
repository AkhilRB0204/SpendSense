// React hook for the wake-up state in services/coldStart.js
import { useSyncExternalStore } from 'react';
import { coldStart } from './coldStart';

export function useColdStart() {
  return useSyncExternalStore(coldStart.subscribe, coldStart.getState, coldStart.getState);
}

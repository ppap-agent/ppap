import { lazy } from 'react';
import type { Host } from './host';
import { mountEntry } from './mount-entry';

const App = lazy(() => import('./App'));

export function mount(host: Host) {
  return mountEntry(<App host={host} />, 'app');
}

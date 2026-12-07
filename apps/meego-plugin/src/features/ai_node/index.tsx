import { lazy } from 'react';
import { mountEntry } from '../ppap_tab/mount-entry';
import { setHostApp } from '../ppap_tab/ppap';

const App = lazy(() => import('./App'));
export default function main() {
  // Auth codes belong to the independently built AI node resource.
  setHostApp('ai_node');
  return mountEntry(<App />);
}

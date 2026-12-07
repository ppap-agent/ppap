import { lazy } from 'react';
import { mountEntry } from '../ppap_tab/mount-entry';

const Card = lazy(() => import('./Card'));
export default function main() {
  return mountEntry(<Card />);
}

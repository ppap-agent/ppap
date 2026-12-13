import { lazy } from 'react';
import { mountEntry } from '../../shared/mount-entry';
import type { Layout, Props } from './Control';

const Control = lazy(() => import('./Control'));

// The host selects the desktop or mobile resource.
const context: Props['context'] = () => window.JSSDK.control.getContext();
const watch: Props['watch'] = (options, callback) => window.JSSDK.control.onWorkItemFormValueChanged(options as never, callback);

export const mountControl = (layout: Layout) => mountEntry(<Control context={context} watch={watch} layout={layout} />);

export default function main() {
  return mountControl('web');
}

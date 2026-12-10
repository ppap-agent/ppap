import { lazy } from 'react';
import { mountEntry } from '../../shared/mount-entry';
import type { Layout, Props } from './Submit';

const Submit = lazy(() => import('./Submit'));

// The node form control: the supplier submits from the node where the files are handed in. The layout follows the
// resource the host loads, never a guess from the browser: this entry is the web resource; mobile.tsx is the mobile one.
const context: Props['context'] = () => window.JSSDK.control.getContext();
const watch: Props['watch'] = (options, callback) => window.JSSDK.control.onWorkItemFormValueChanged(options as never, callback);

export const mountControl = (layout: Layout) => mountEntry(<Submit context={context} watch={watch} layout={layout} />);

export default function main() {
  return mountControl('web');
}

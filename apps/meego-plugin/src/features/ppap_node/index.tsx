import { lazy } from 'react';
import { mountEntry } from '../../shared/mount-entry';
import type { Props } from './Submit';

const Submit = lazy(() => import('./Submit'));

// The node form control: the supplier submits from the node where the files are handed in.
const context: Props['context'] = () => window.JSSDK.control.getContext();
const watch: Props['watch'] = (options, callback) => window.JSSDK.control.onWorkItemFormValueChanged(options as never, callback);

export default function main() {
  return mountEntry(<Submit context={context} watch={watch} />);
}

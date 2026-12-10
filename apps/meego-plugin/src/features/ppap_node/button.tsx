import { lazy } from 'react';
import { mountEntry } from '../../shared/mount-entry';
import type { Props } from './Submit';

const Submit = lazy(() => import('./Submit'));

// A button in the work item's or node's 「更多」 or on node transition opens the same card in the host's modal.
const context: Props['context'] = () => window.JSSDK.button.getContext();
const watch: Props['watch'] = (options, callback) => window.JSSDK.button.onWorkItemFormValueChanged(options as never, callback);
const close = () => window.JSSDK.containerModal.close();

export default function main() {
  return mountEntry(<Submit context={context} watch={watch} close={close} />);
}

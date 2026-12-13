import { lazy } from 'react';
import { mountEntry } from '../../shared/mount-entry';
import type { Reading } from './Reader';
import type { Layout, Props } from './Control';

const Control = lazy(() => import('./Control'));

// The host selects the desktop or mobile resource.
const context: Props['context'] = () => window.JSSDK.control.getContext();
const watch: Props['watch'] = (options, callback) => window.JSSDK.control.onWorkItemFormValueChanged(options as never, callback);

export const mountControl = (layout: Layout) => mountEntry(<Control context={context} watch={watch} layout={layout} />);

export default function main() {
  return mountControl('web');
}

// Named UI entry for JSSDK.modal.open. Never mount submission controls in the reader.
export async function AuditReader() {
  try {
    const host = await window.JSSDK.Context.load();
    const { item, round } = await host.getCustomContext<Reading>();
    const target = { spaceId: item.project_key, workObjectId: item.work_item_type_key, workItemId: item.work_item_id };
    return mountEntry(<Control context={async () => target} layout="reader" readerRound={round} />, true);
  } catch {
    return mountEntry(<p role="alert">无法读取本轮结果，请关闭后从工作项重新打开。</p>);
  }
}

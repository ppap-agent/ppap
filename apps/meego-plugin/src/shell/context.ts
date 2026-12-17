import type { Entry } from '../shared/channel';
import { type Item, workItem } from '../shared/host';
import { PpapError } from '../shared/ppap';

export type Reading = { item: Item; round: string; node?: string };
type Context = { viewer: string; space: string; item?: Item; node?: string; readerRound?: string };
type Off = () => void;

export async function current(entry: Entry): Promise<Context> {
  const sdk = window.JSSDK;
  const host = await sdk.Context.load();
  const viewer = JSON.stringify([host.loginUser?.tenantId, host.loginUser?.id]);
  if (entry === 'configuration') {
    const { spaceId } = await sdk.configuration.getContext();
    if (!spaceId) throw new PpapError('space_unknown', 0);
    return { viewer, space: spaceId };
  }
  if (entry === 'reader') {
    const { item, round, node } = await host.getCustomContext<Reading>();
    const target = workItem({ spaceId: item.project_key, workObjectId: item.work_item_type_key, workItemId: item.work_item_id });
    if (!round) throw new PpapError('work_item_context_changed', 409);
    return { viewer, space: target.project_key, item: target, readerRound: round, node };
  }
  const where = entry === 'tab' ? await sdk.tab.getContext() : await sdk.control.getContext();
  return { viewer, space: where.spaceId, item: where.workItemId ? workItem(where) : undefined,
    node: entry !== 'tab' && 'nodeId' in where && where.nodeId ? String(where.nodeId) : undefined };
}

// The host accepts up to ten attachment fields per subscription. Changes only
// invalidate the current view. The server reads actual persisted materials.
export function watchFields(entry: Entry, keys: string[], reset: Off, changed: Off): Off {
  const form = entry === 'tab' ? window.JSSDK.tab : window.JSSDK.control;
  const stops: Off[] = [];
  let live = true;
  const listen = async (watchKeys: { key: string; type: string }[], handler: Off) => {
    const off = await form.onWorkItemFormValueChanged({ watchKeys } as never, () => { if (live) handler(); });
    if (live) stops.push(off);
    else off();
  };
  void listen([{ key: 'role_owners', type: 'control' }], reset).catch(() => undefined);
  for (let i = 0; i < keys.length; i += 10) {
    void listen(keys.slice(i, i + 10).map(key => ({ key, type: 'multi_file' })), changed).catch(() => undefined);
  }
  return () => { live = false; stops.forEach(off => off()); };
}

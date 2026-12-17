// The embedded page can request actions for its own entry. SDK handles, auth codes,
// session tokens, request URLs and authority to choose the work item stay in the shell.
import type { Plan, Scope, Settings } from '../features/configuration/settings';
import type { RoundItems, Submission, Summary } from '../features/ppap_node/status';

export const protocol = 'ppap.meego/1';
export type Entry = 'control' | 'mobile' | 'tab' | 'reader' | 'configuration';
export type Presentation = { entry: Entry; readerRound?: string; fullScreen: boolean; dark: boolean; downloads?: boolean };
export type Configuration = {
  work_item_type_key?: string; scope?: Scope; operation: 'read' | 'save' | 'disable';
  expected_revision?: number; settings?: Settings; confirm_delivery?: true;
};
type Receipt = { submission: Submission };
type Actions = {
  configuration: [Configuration, Plan];
  /** Only the work-item tab selects a node. Controls and readers are pinned by the host. */
  summary: [string | undefined, Summary | null];
  items: [string, RoundItems];
  submit: [{ request_id: string; expected_basis: string }, Receipt];
  receipt: [string, Receipt];
  report: [string, void];
  download: [{ round_id: string; report_id: string }, void];
  reader: [string, void];
  closeReader: [undefined, void];
  toast: [{ kind: 'success' | 'warning' | 'error'; text: string }, void];
  height: [number, void];
};
export type Action = keyof Actions;
export type Input<K extends Action> = Actions[K][0];
export type Output<K extends Action> = Actions[K][1];
export type Command = { [K in Action]: { op: K; value: Input<K>; id: number } }[Action];
export type Signal = 'change' | 'refresh' | 'readerClosed';
export type Reply = { id: number; result?: unknown; error?: { code: string; status: number; text: string } }
  | { event: Signal } | { dark: boolean };

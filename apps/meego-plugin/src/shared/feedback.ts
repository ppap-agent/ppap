import { request } from '../hosted/client';
import type { Input } from './channel';

export function toast(kind: Input<'toast'>['kind'], text: string) {
  void request('toast', { kind, text }).catch(() => undefined);
}

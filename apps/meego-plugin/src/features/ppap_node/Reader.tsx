import { IconFullScreenStroked } from '@douyinfe/semi-icons';
import { Button } from '@douyinfe/semi-ui';
import { useEffect, useLayoutEffect, useRef } from 'react';
import { toast } from '../../shared/feedback';
import { onHost, request } from '../../hosted/client';
import type { Summary } from './status';

export type CheckTarget = 'customer' | 'technical' | 'checks';

// Installed shells cannot pass a section to the reader. Share only a one-use
// scroll hint within this tab. The reader authorizes its own requests.
function hintKey(summary: Summary) {
  return `ppap:reader:${summary.submission_basis}:${summary.node_id ?? ''}:${summary.items_round}`;
}

function takeHint(key: string) {
  try {
    const hint = sessionStorage.getItem(key);
    sessionStorage.removeItem(key);
    if (hint === 'customer' || hint === 'technical' || hint === 'checks') return hint;
  } catch { /* The browser may block storage in an embedded page. */ }
  return undefined;
}

export function takeCheckTarget(summary: Summary) {
  return takeHint(hintKey(summary));
}

export function useReader(summary: Summary, enabled: boolean) {
  const round = enabled ? summary.items_round : null;
  const key = round && hintKey(summary);
  const trigger = useRef<CheckTarget | 'reader'>();
  const restore = useRef<{ key: string; id: string }>();
  useLayoutEffect(() => {
    const button = restore.current;
    if (button && button.key === key) document.getElementById(button.id)?.focus({ preventScroll: true });
    restore.current = undefined;
  }, [key, summary]);
  useEffect(() => {
    if (!key) return;
    const stop = onHost('readerClosed', () => {
      if (!trigger.current) return;
      takeHint(key);
      restore.current = { key, id: `ppap-open-${trigger.current}` };
      trigger.current = undefined;
    });
    return () => {
      stop();
      if (trigger.current) {
        trigger.current = undefined;
        takeHint(key);
        void request('closeReader');
      }
    };
  }, [key]);
  return round && key ? async (target: CheckTarget | 'reader' = 'reader') => {
    if (trigger.current) return;
    trigger.current = target;
    if (target !== 'reader') {
      try { sessionStorage.setItem(key, target); }
      catch { toast('warning', '无法自动定位，请在全屏摘要中选择核对项。'); }
    } else takeHint(key);
    try {
      await request('reader', round);
    } catch {
      if (trigger.current !== target) return;
      takeHint(key);
      trigger.current = undefined;
      toast('warning', '无法打开全屏，请在工作项的「PPAP 审核」页签查看明细。');
    }
  } : undefined;
}

export function ReadButton({ open, disabled }: { open: () => void; disabled: boolean }) {
  return <Button disabled={disabled} id="ppap-open-reader" className="ppap-read" icon={<IconFullScreenStroked />} theme="borderless" size="small" onClick={() => open()}>全屏阅读</Button>;
}

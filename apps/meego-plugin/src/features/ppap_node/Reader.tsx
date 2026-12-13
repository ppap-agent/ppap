import { Button } from '@douyinfe/semi-ui';
import { useEffect, useRef } from 'react';
import { toast } from '../../shared/feedback';
import type { Item } from '../../shared/host';

export type Reading = { item: Item; round: string };

/** The modal gets identifiers only. Its own control reads the result as the current viewer. */
export function ReadButton({ item, round }: Reading) {
  const modal = useRef<{ close: () => void }>();
  const pending = useRef(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      modal.current?.close();
    };
  }, []);

  async function open(trigger: HTMLElement) {
    if (pending.current || modal.current) return;
    pending.current = true;
    try {
      const opened = await window.JSSDK.modal.open<Reading>({
        entry: 'AuditReader', fullScreen: true, context: { item, round },
        afterClose() {
          modal.current = undefined;
          if (mounted.current) trigger.focus({ preventScroll: true });
        },
      });
      if (opened) {
        if (mounted.current) modal.current = opened;
        else opened.close();
      }
    } catch {
      toast('warning', '无法打开全屏，请在原工作项继续阅读。');
    } finally {
      pending.current = false;
    }
  }

  return <Button className="ppap-read" theme="borderless" size="small" onClick={event => void open(event.currentTarget)}>全屏阅读</Button>;
}

import { IconFullScreenStroked } from '@douyinfe/semi-icons';
import { Button } from '@douyinfe/semi-ui';
import { useEffect, useRef } from 'react';
import { toast } from '../../shared/feedback';
import { onHost, request } from '../../hosted/client';

export function ReadButton({ round, disabled }: { round: string; disabled: boolean }) {
  const trigger = useRef<HTMLElement>();
  useEffect(() => {
    const stop = onHost('readerClosed', () => {
      trigger.current?.focus({ preventScroll: true });
      trigger.current = undefined;
    });
    return () => {
      stop();
      if (trigger.current) void request('closeReader');
    };
  }, []);
  async function open(button: HTMLElement) {
    if (trigger.current) return;
    trigger.current = button;
    try {
      await request('reader', round);
    } catch {
      trigger.current = undefined;
      toast('warning', '无法打开全屏，请在原工作项继续阅读。');
    }
  }
  return <Button disabled={disabled} className="ppap-read" icon={<IconFullScreenStroked />} theme="borderless" size="small" onClick={event => void open(event.currentTarget)}>全屏阅读</Button>;
}

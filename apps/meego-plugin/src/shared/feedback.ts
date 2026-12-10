// The host's own feedback: toasts and confirmations drawn by Feishu Project outside the plugin's frame.
import { Modal } from '@douyinfe/semi-ui';
import { useEffect, useRef } from 'react';

type Kind = 'success' | 'warning' | 'error' | 'info';

/** A short note from the host, cut to the about 40 characters it shows. A host without toasts shows nothing. */
export function toast(kind: Kind, text: string) {
  const shown = text.length > 40 ? text.slice(0, 39) + '…' : text;
  void Promise.resolve().then(() => window.JSSDK.toast[kind](shown)).catch(() => undefined);
}

export type Confirmation = { title: string; content: string; confirmText: string; danger?: boolean };

/** The host's confirmation; Semi's when the host has none. Resolves whether the person confirmed. */
export function confirm({ title, content, confirmText, danger }: Confirmation): Promise<boolean> {
  return new Promise(resolve => {
    let asked = false;
    const fallback = () => {
      if (asked) return;
      asked = true;
      Modal.confirm({
        title, content, okText: confirmText, cancelText: '取消', okButtonProps: danger ? { type: 'danger' } : undefined,
        onOk: () => resolve(true), onCancel: () => resolve(false),
      });
    };
    const host = window.JSSDK?.modal;
    if (typeof host?.confirm !== 'function') return fallback();
    try {
      void Promise.resolve(host.confirm({ title, content, confirmText, cancelText: '取消', showCancel: true }, result => {
        asked = true;
        resolve(Boolean(result?.confirmed));
      })).catch(fallback);
    } catch {
      fallback();
    }
  });
}

/** Read again when the person comes back to the page (another tab, the host's own pages): the host has no event for
 * it. Bursts of focus and visibility events make one read, at most one every `gap` ms. */
export function useReturn(read: () => void, gap = 5000) {
  const latest = useRef(read);
  latest.current = read;
  useEffect(() => {
    let last = Date.now();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const back = () => {
      if (document.visibilityState !== 'visible' || timer !== undefined) return;
      timer = setTimeout(() => {
        timer = undefined;
        if (Date.now() - last < gap) return;
        last = Date.now();
        latest.current();
      }, 150);
    };
    document.addEventListener('visibilitychange', back);
    window.addEventListener('focus', back);
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', back);
      window.removeEventListener('focus', back);
    };
  }, [gap]);
}

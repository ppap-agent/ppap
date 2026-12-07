// Preserve a real, copyable URL. Prefer host navigation, but let the user open the
// same URL as an ordinary link if this client rejects the host API.
import { useState, type ReactNode } from 'react';

export function HostLink({ href, open, children }: { href: string; open?: () => unknown; children: ReactNode }) {
  const [failed, setFailed] = useState('');
  return <>
    <a href={href} target="_blank" rel="noopener noreferrer" onClick={event => {
      if (failed === href || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      if (!open && typeof window.JSSDK?.navigation?.open !== 'function') return;
      event.preventDefault();
      void Promise.resolve().then(open ?? (() => window.JSSDK.navigation.open(href, '_blank'))).catch(() => setFailed(href));
    }}>{children}</a>
    {failed === href && <span role="status"> · 宿主导航不可用，可再次点击用普通链接打开。</span>}
  </>;
}

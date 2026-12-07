import React, { Suspense } from 'react';
import ReactDOM from 'react-dom';
import { createRoot } from 'react-dom/client';
import { isMobileHost } from './host';

/** Mobile resources bundle React; desktop may opt in to host-supplied modules and themes. */
export async function mountEntry(view: React.ReactNode, containerId?: string) {
  const mobile = isMobileHost();
  if (!mobile) {
    // LPM can share React in Web; the mobile runtime doesn't offer this API.
    try {
      await window.JSSDK.shared?.setSharedModules({ React, ReactDOM });
    } catch {
      // The bundle can still use its own React and default Semi theme.
    }
  }
  const container = document.createElement('div');
  if (containerId) container.id = containerId;
  document.body.appendChild(container);
  const root = createRoot(container);
  root.render(
    <Suspense fallback={<p role="status" style={{ padding: 16 }}>正在加载 PPAP 审核…</p>}>
      {view}
    </Suspense>,
  );
  if (!mobile) void Promise.resolve().then(() => window.JSSDK.utils.overwriteThemeForSemiUI()).catch(() => undefined);
  const applyScheme = (scheme: string) => {
    if (scheme === 'dark') document.body.setAttribute('theme-mode', 'dark');
    else document.body.removeAttribute('theme-mode');
  };
  let stopWatching: (() => void) | undefined;
  let live = true;
  void Promise.resolve().then(() => window.JSSDK.Context.load()).then(context => {
    if (!live) return;
    applyScheme(context.colorScheme);
    stopWatching = context.watch(next => applyScheme(next.colorScheme));
  }).catch(() => undefined);
  window.addEventListener('pagehide', event => {
    if (event.persisted) return;
    live = false;
    stopWatching?.();
    root.unmount();
  });
}

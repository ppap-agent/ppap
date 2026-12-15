import React, { Suspense } from 'react';
import ReactDOM from 'react-dom';
import { createRoot } from 'react-dom/client';
import { isMobileHost } from './host';
import './base.css';

export const ClientUI = React.createContext<typeof import('@lark-project/ui-kit-plugin') | null>(null);

/** Mobile resources bundle React; desktop may opt in to host-supplied modules and the host's Semi theme. */
export async function mountEntry(view: React.ReactNode, clientUI = false) {
  const mobile = isMobileHost();
  if (!mobile) {
    // LPM can share React in Web; the mobile runtime doesn't offer this API.
    try {
      if (window.JSSDK.shared) {
        await window.JSSDK.shared.setSharedModules({ React, ReactDOM });
        if (clientUI) {
          const kit = await import('@lark-project/ui-kit-plugin');
          view = <ClientUI.Provider value={kit}>{view}</ClientUI.Provider>;
        }
      }
    } catch {
      // The bundle can still use its own React and default Semi theme.
    }
  }
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  root.render(
    <Suspense fallback={<p role="status" style={{ padding: 16 }}>正在加载…</p>}>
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

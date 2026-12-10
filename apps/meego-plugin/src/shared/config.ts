// PPAP Product API base URL for this build. Production serves the API under /ppap.
export const PPAP_API_URL = 'https://ppap.icoastline.com/ppap';

// Feishu Project serves each plugin from /b/plugin/pkg/<plugin id>/...; each customer enterprise may run its own
// copy of this plugin, and its auth codes can only be exchanged with that copy's own credentials.
export function pluginId(): string {
  return /\/pkg\/(MII_[A-Za-z0-9]+)\//.exec(window.location.pathname)?.[1] ?? '';
}

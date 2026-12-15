type Kind = 'success' | 'warning' | 'error';

/** A short note from the host, cut to the about 40 characters it shows. A host without toasts shows nothing. */
export function toast(kind: Kind, text: string) {
  const shown = text.length > 40 ? text.slice(0, 39) + '…' : text;
  void Promise.resolve().then(() => window.JSSDK.toast[kind](shown)).catch(() => undefined);
}

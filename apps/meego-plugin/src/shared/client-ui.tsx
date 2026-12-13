import { createContext, useContext } from 'react';

type Kit = typeof import('@lark-project/ui-kit-plugin');
export const ClientUI = createContext<Kit | null>(null);

export function Help({ label, text }: { label: string; text: string }) {
  const kit = useContext(ClientUI);
  if (!kit?.Popover) return <details className="ppap-help"><summary>{label}</summary>{text}</details>;
  return <kit.Popover trigger="click" content={text}>
    <button className="ppap-help" type="button">{label}</button>
  </kit.Popover>;
}

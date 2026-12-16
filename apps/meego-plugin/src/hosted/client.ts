import { protocol, type Action, type Input, type Output, type Presentation, type Reply, type Signal } from '../shared/channel';
import { PpapError } from '../shared/ppap';

let port: MessagePort;
let downloads = false;
export const supportsDownloads = () => downloads;
let sequence = 0;
const waiting = new Map<number, { resolve: (result: any) => void; reject: (error: Error) => void }>();
const events = new EventTarget();

export function onHost(event: Signal, callback: () => void) {
  events.addEventListener(event, callback);
  return () => events.removeEventListener(event, callback);
}

export function request<K extends Action>(op: K, ...args: Input<K> extends undefined ? [] : [Input<K>]): Promise<Output<K>> {
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    waiting.set(id, { resolve, reject });
    port.postMessage({ op, value: args[0], id });
  });
}

function theme(dark: boolean) {
  if (dark) document.body.setAttribute('theme-mode', 'dark');
  else document.body.removeAttribute('theme-mode');
}

export function connect(render: (view: Presentation) => void) {
  const receive = (message: MessageEvent) => {
    if (message.origin !== 'https://projectplg.feishupkg.com' || message.source !== window.parent || message.data?.protocol !== protocol || !message.ports[0]) return;
    window.removeEventListener('message', receive);
    port = message.ports[0];
    downloads = message.data.downloads === true;
    port.onmessage = ({ data }: MessageEvent<Reply>) => {
      if ('event' in data) return events.dispatchEvent(new Event(data.event));
      if ('dark' in data) return theme(data.dark);
      const task = waiting.get(data.id);
      if (!task) return;
      waiting.delete(data.id);
      if (data.error) task.reject(new PpapError(data.error.code, data.error.status, data.error.text));
      else task.resolve(data.result);
    };
    theme(message.data.dark);
    render(message.data);
  };
  if (window.parent === window) {
    document.getElementById('root')!.textContent = '请在飞书项目中打开 PPAP。';
    return;
  }
  window.addEventListener('message', receive);
  // The only broadcast is a static readiness signal. The shell sends a private port
  // to the exact URL origin and only accepts the child it mounted.
  window.parent.postMessage(protocol, 'https://projectplg.feishupkg.com');
}

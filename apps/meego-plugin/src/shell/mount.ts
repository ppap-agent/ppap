import { protocol, type Command, type Entry, type Presentation, type Reply } from '../shared/channel';
import { itemPath } from '../shared/host';
import { PpapError } from '../shared/ppap';
import type { RoundItems, Summary } from '../features/ppap_node/status';
import { current, watchFields, type Reading } from './context';
import { call, configure, reportFile, startSession } from './api';

const ui = new URL('https://ppap.icoastline.com/meego-ui/');

function save(file: Blob, name: string) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(file);
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

export function mount(entry: Entry) {
  const sdk = window.JSSDK;
  const panel = document.createElement('div');
  document.body.style.margin = '0';
  document.body.appendChild(panel);
  let dispose: () => void;
  let pending: Promise<unknown> | undefined;

  function open() {
    dispose?.();
    const frame = document.createElement('iframe');
    frame.title = entry === 'configuration' ? 'PPAP 审核设置' : 'PPAP 审核';
    frame.referrerPolicy = 'no-referrer';
    frame.sandbox.add('allow-scripts', 'allow-same-origin');
    const fit = entry === 'control' || entry === 'tab';
    frame.style.cssText = 'border:none;display:block;width:100%;height:' + (fit ? '72px' : '100vh');
    let live = true;
    let channel: MessagePort | undefined;
    let reader: { close: () => void } | undefined;
    let stop: (() => void) | undefined;
    let cancelFields: (() => void) | undefined;
    let fields = '';
    let session: Promise<void> | undefined;
    let latest: Summary | undefined;
    let activeNode: string | null;
    let accessEpoch = 0;
    function invalidate() {
      ++accessEpoch;
      latest = undefined;
    }
    let read = 0;
    const here = current(entry);
    const host = sdk.Context.load();
    const notify = (reply: Reply) => channel?.postMessage(reply);
    const changed = new PpapError('work_item_context_changed', 409);
    const check = async () => {
      const initial = await here;
      if (!live) throw changed;
      if (JSON.stringify(await current(entry)) !== JSON.stringify(initial)) {
        if (live) open();
        throw changed;
      }
      if (!live) throw changed;
    };

    function unavailable() {
      if (!live) return;
      dispose();
      const status = document.createElement('p');
      status.setAttribute('role', 'alert');
      status.style.cssText = 'font:14px/1.6 system-ui;margin:12px';
      status.textContent = 'PPAP 页面暂时无法加载。';
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = '重新加载';
      retry.onclick = open;
      status.appendChild(retry);
      panel.replaceChildren(status);
    }

    async function execute(request: Command, port: MessagePort) {
      if (port !== channel || !live) throw changed;
      if (request.op === 'height') {
        if (fit && Number.isFinite(request.value)) frame.style.height = Math.max(32, request.value) + 'px';
        return;
      }
      if (request.op === 'toast') {
        const { kind, text } = request.value;
        if (['success', 'warning', 'error'].includes(kind)) await sdk.toast[kind](text.length > 40 ? text.slice(0, 39) + '…' : text);
        return;
      }
      const write = request.op === 'submit' || request.op === 'configuration' && request.value.operation !== 'read';
      if (write && navigator.userActivation && !navigator.userActivation.isActive) throw changed;
      const guard = async () => {
        await check();
        if (channel !== port) throw changed;
      };
      await guard();
      const { item, space, node, readerRound } = await here;
      if (request.op === 'configuration') {
        if (entry !== 'configuration') throw changed;
        return configure(space, request.value, guard);
      }
      if (!item && request.op === 'summary' && entry !== 'configuration') return null;
      if (!item) throw changed;
      const path = itemPath(item);
      // Only a tab can choose between accessible nodes. All subsequent requests
      // use the scope PPAP confirmed, including a retry after an unknown receipt.
      const selected = request.op === 'summary' ? (entry === 'tab' ? request.value ?? '' : node) : activeNode;
      const endpoint = (suffix: string) => path + suffix + (selected == null ? '' :
        (suffix.includes('?') ? '&' : '?') + 'node_id=' + encodeURIComponent(selected));
      switch (request.op) {
        case 'summary': {
          const id = ++read;
          if (latest?.node_id && selected !== latest.node_id) invalidate();
          if (pending) await pending.catch(() => undefined);
          await (session ??= startSession().catch(error => { session = undefined; throw error; }));
          const result = await call<Summary>(endpoint('/summary'), { beforeWrite: guard });
          if (id !== read || !live) throw changed;
          if (selected && result.node_id && result.node_id !== selected) {
            invalidate();
            throw changed;
          }
          if (latest?.round?.id !== result.round?.id || !result.report_available && latest?.report_available) ++accessEpoch;
          activeNode = result.node_id;
          latest = result;
          const keys = result.watch_field_keys ?? [];
          if (!readerRound && fields !== JSON.stringify(keys)) {
            cancelFields?.();
            fields = JSON.stringify(keys);
            cancelFields = watchFields(entry, keys, open, () => {
              ++read;
              invalidate();
              notify({ event: 'change' });
            });
          }
          return result;
        }
        case 'items': {
          if (request.value !== latest?.items_round || (readerRound && request.value !== readerRound)) throw changed;
          const items = await call<RoundItems>(endpoint('/items?round_id=' + encodeURIComponent(request.value)), { beforeWrite: guard });
          if (request.value === latest?.items_round && (items.state !== 'shown' || items.round?.id !== request.value)) invalidate();
          return items;
        }
        case 'submit': {
          const { request_id, expected_basis } = request.value;
          if (readerRound || pending || !latest?.can_submit || !expected_basis || latest.submission_basis !== expected_basis) throw changed;
          pending = call(endpoint('/submissions'), { method: 'POST', body: { request_id, expected_basis }, beforeWrite: guard });
          try { return await pending; } finally { pending = undefined; }
        }
        case 'receipt':
          if (readerRound || !/^[a-zA-Z0-9_-]+$/.test(request.value)) throw changed;
          return call(endpoint('/submissions/' + request.value), { beforeWrite: guard });
        case 'report':
        case 'download': {
          const epoch = accessEpoch;
          const round = latest?.round;
          const id = request.op === 'report' ? request.value : request.value.round_id;
          const target = request.op === 'download' ? request.value.report_id : null;
          const allowed = () => {
            if (epoch !== accessEpoch || readerRound || !round || round.id !== id || latest?.round?.id !== id) return false;
            if (request.op === 'report') return latest.report_available;
            if (target === 'bundle') return latest.bundle_available;
            return typeof target === 'string' && target.length > 0 && latest.materials?.entries?.some(f => !f.reference && f.report_id === target);
          };
          if (!round || !allowed()) throw changed;
          const query = new URLSearchParams({ round_id: round.id });
          if (target) query.set('report_id', target);
          const archive = target === 'bundle';
          const { file, name } = await reportFile(endpoint('/report?' + query), guard, archive);
          await guard();
          if (!allowed()) throw changed;
          const prefix = 'PPAP-' + item.work_item_id + '-第' + round.number + '轮';
          if (!target) return save(file, prefix + (selected ? '节点报告.pdf' : '整包报告.pdf'));
          // A package-only endpoint can ignore report_id and still return HTTP 200 and a PDF.
          if (!name.toLowerCase().endsWith(archive ? '.zip' : '.pdf') || name === 'PPAP-' + round.number + '.pdf') {
            throw new PpapError('report_unavailable', 0);
          }
          return save(file, name);
        }
        case 'reader': {
          if (readerRound || reader || !latest?.round || request.value !== latest.round.id) throw changed;
          const opened = await sdk.modal.open<Reading>({
            entry: 'AuditReader', fullScreen: true, context: { item, round: request.value, node: selected ?? undefined },
            afterClose() { reader = undefined; notify({ event: 'readerClosed' }); },
          });
          if (!opened) throw changed;
          if (live && channel === port) reader = opened;
          else opened.close();
          return;
        }
        case 'closeReader':
          reader?.close();
          return;
        default: throw changed;
      }
    }

    const ready = async (message: MessageEvent) => {
      if (message.source !== frame.contentWindow || message.origin !== ui.origin || message.data !== protocol) return;
      const child = frame.contentWindow;
      const [target, context] = await Promise.all([here, host]);
      if (!child || !live) return;
      clearTimeout(timer);
      channel?.close();
      const { port1, port2 } = new MessageChannel();
      channel = port1;
      port1.onmessage = async ({ data }: MessageEvent<Command>) => {
        const epoch = accessEpoch;
        try {
          const result = await execute(data, port1);
          if (result !== undefined) await check();
          port1.postMessage({ id: data.id, result });
        } catch (error) {
          const { code, status, text } = error instanceof PpapError ? error : new PpapError('unavailable', 0);
          if (port1 === channel && epoch === accessEpoch && error !== changed && ['summary', 'items', 'report', 'download'].includes(data.op)
            && [401, 403, 404, 409].includes(status)) invalidate();
          port1.postMessage({ id: data.id, error: { code, status, text } });
        }
      };
      const view: Presentation = { entry, readerRound: target.readerRound, downloads: true,
        fullScreen: typeof sdk.modal?.open === 'function', dark: context.colorScheme === 'dark' };
      child.postMessage({ protocol, ...view }, ui.origin, [port2]);
    };
    const timer = setTimeout(unavailable, 15000);
    dispose = () => {
      live = false;
      clearTimeout(timer);
      window.removeEventListener('message', ready);
      channel?.close();
      stop?.();
      cancelFields?.();
      reader?.close();
    };
    window.addEventListener('message', ready);
    void Promise.all([here, host]).then(([, context]) => {
      if (!live) return;
      stop = context.watch(next => {
        notify({ dark: next.colorScheme === 'dark' });
        void check().then(() => notify({ event: 'refresh' })).catch(() => {
          if (live) unavailable();
        });
      });
    }).catch(unavailable);
    frame.src = ui.href;
    panel.replaceChildren(frame);
  }

  open();
  window.addEventListener('pagehide', event => { if (!event.persisted) dispose(); });
}

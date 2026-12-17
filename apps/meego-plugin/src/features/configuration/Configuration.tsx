// Configuration uses a fresh auth code per request and never creates a host session.
import { Button, Checkbox, ConfigProvider, Spin, Tag } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { request as host } from '../../hosted/client';
import { useVisiblePanel } from '../../shared/visible-panel';
import { toast } from '../../shared/feedback';
import { PpapError, refused, say } from '../../shared/ppap';
import { edit, emptySettings, problem, same, sameInputs, sameScope, type Plan, type SavedScope, type Scope, type Settings } from './settings';
import { Choice, Destinations, Mappings } from './Mappings';
import './style.css';

type Target = { work_item_type_key?: string; scope?: Scope };
type Operation = 'read' | 'save' | 'disable';
type Change = { operation: Operation; expected_revision?: number; settings?: Settings; confirm_delivery?: true };

async function request(target: Target, change: Change): Promise<Plan> {
  const plan = await host('configuration', { ...target, ...change });
  if (target.work_item_type_key && plan.work_item_type_key !== target.work_item_type_key) throw new PpapError('configuration_mismatch', 0);
  return plan;
}

/** Failures that end the page: nothing on it can be done by this person. */
function closed(error: unknown): string {
  if (!(error instanceof PpapError)) return '';
  // Only PPAP registers a space; its admins cannot.
  if (error.code === 'meego_space_not_registered') return '这个空间还没开通 PPAP，请联系 PPAP 开通。';
  if (error.status === 403 && ['meego_access_denied', 'meego_space_admin_required', 'access_denied'].includes(error.code)) return '只有本空间管理员可以修改 PPAP 设置。';
  return '';
}

function failureText(error: unknown): string {
  if (!(error instanceof PpapError)) return '没有读到飞书项目里的设置，请稍后重试。';
  if (error.code === 'space_unknown') return '没有取得当前空间，请从空间的插件管理里重新打开设置。';
  if (error.code === 'space_switched') return '当前空间已切换，请重新打开设置。';
  if (error.code === 'configuration_mismatch') return '读到的设置不是所选的工作项类型，请重试。';
  return closed(error) || say(error);
}

export default function Configuration() {
  const panel = useVisiblePanel<HTMLElement>();
  const [plan, setPlan] = useState<Plan | null>(null);
  const [target, setTarget] = useState<Target>({});
  const [draft, setDraft] = useState<Settings | null>(null);
  const [deliver, setDeliver] = useState(false);
  const [busy, setBusy] = useState<Operation | null>('read');
  const [failure, setFailure] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmDisable, setConfirmDisable] = useState<SavedScope | null>(null);
  const [final, setFinal] = useState(false);
  const latest = useRef(0);
  const writing = useRef(false);
  const { work_item_type_key: type, scope } = target;
  const template = scope?.kind === 'node' ? scope.template_id : undefined;
  const node = scope?.kind === 'node' ? scope.node_id : undefined;
  const complete = scope?.kind === 'work_item' || !!node;
  const saved = plan?.settings && scope && sameScope(plan.settings.scope, scope) ? plan.settings : null;
  const incompatible = scope && plan?.configured_scopes.some(row => row.scope.kind !== scope.kind);
  const revision = saved?.revision ?? 0;
  const selected = draft ?? saved;
  const issue = selected && plan ? problem(plan, selected) : '';
  const canDeliver = saved && draft && !issue && sameInputs(saved, draft);

  function change(next: Settings | null) {
    setDeliver(false); setConfirmDisable(null); setDraft(next); setFailure(''); setNotice('');
  }

  async function run(next: Target, operation: Operation = 'read') {
    if (writing.current) return;
    const id = ++latest.current;
    writing.current = operation !== 'read';
    setConfirmDisable(null); setFailure(''); setNotice(''); setBusy(operation);
    const command: Change = { operation };
    // A removed node cannot be opened again. Its binding is still listed in the type overview.
    const after = operation === 'disable' ? { work_item_type_key: next.work_item_type_key } : next;
    if (operation === 'save' && draft) {
      command.settings = edit(draft);
      command.expected_revision = revision;
      if (canDeliver && deliver) command.confirm_delivery = true;
    }
    setDeliver(false);
    if (operation === 'disable') command.expected_revision = confirmDisable?.revision;
    try {
      let result: Plan;
      let stale = false;
      try {
        result = await request(next, command);
      } catch (error) {
        stale = error instanceof PpapError && error.code === 'settings_changed';
        if (operation === 'read' || (refused(error) && !stale)) throw error;
        // Never replay a write after a lost receipt or a version conflict.
        result = await request(after, { operation: 'read' });
      }
      if (latest.current !== id) return;
      setTarget(after);
      setPlan(result);
      const current = result.settings && next.scope && sameScope(result.settings.scope, next.scope) ? result.settings : null;
      setDraft(null);
      if (stale) {
        setNotice('生效配置已变更，请核对重新读取的内容后再修改。');
      } else {
        if (command.settings) {
          if (current && current.revision > revision && same(current, command.settings)) toast('success', '已保存');
          else setNotice('当前生效的配置与提交内容不一致，已重新读取。请核对后再修改。');
        }
        if (operation === 'disable') {
          if (!result.configured_scopes.some(row => next.scope && sameScope(row.scope, next.scope))) toast('success', '已停用');
          else setNotice('未确认停用，已重新读取当前配置。');
        }
      }
    } catch (error) {
      if (latest.current !== id) return;
      const end = Boolean(closed(error)) || (error instanceof PpapError && error.code === 'space_switched');
      if (end || (error instanceof PpapError && [401, 403].includes(error.status))) { setPlan(null); setDraft(null); }
      if (operation !== 'read' && !refused(error)) {
        setPlan(null); setTarget(after); setDraft(null);
        setNotice('未确认操作结果，请重新读取配置。');
      }
      setFailure(failureText(error)); setFinal(end);
    } finally {
      if (latest.current === id) { writing.current = false; setBusy(null); }
    }
  }

  useEffect(() => { void run({}); return () => { ++latest.current; }; }, []);

  const remaining = plan?.space.points.remaining;
  const locked = busy !== null;
  const readOnly = !draft;
  const chooseScope = (scope: Scope) => void run({ work_item_type_key: type, scope });
  const enabled = plan?.configured_scopes ?? [];
  const nodeName = (id?: string) => plan?.nodes.find(n => n.key === id)?.name ?? id;
  const otherNodes = enabled.filter(({ scope: s }) => s.kind === 'node' && s.template_id === template && s.node_id !== node && plan?.nodes.some(n => n.key === s.node_id));
  const unavailable = scope?.kind === 'node' && !draft ? enabled.filter(({ scope: s }) => s.kind === 'node' && (template
    ? s.template_id === template && !plan?.nodes.some(n => n.key === s.node_id)
    : !plan?.templates.some(t => t.key === s.template_id))) : [];
  const describe = (s: Scope) => s.kind === 'work_item' ? '此工作项类型' : `模板 ${s.template_id} · 节点 ${s.node_id}`;
  const reset = () => change(null);
  const props = plan && selected ? { plan, draft: selected, busy: locked, readOnly, change } : null;
  return <main ref={panel} className="ppap-page ppap-configuration">
    <header className="configuration-context">
      <div>
        <div className="ppap-row">
          <h1>PPAP 审核配置</h1>
          {draft ? <Tag color="blue">编辑中</Tag> : saved && <Tag color={issue ? 'orange' : 'green'}>{issue ? '需要修改' : '已启用'}</Tag>}
          {locked && <span role="status" aria-label="正在处理"><Spin size="small" /></span>}
        </div>
        {plan && <p>{plan.space.name}</p>}
      </div>
      {plan && <p className="configuration-balance">企业余额 <strong>
        {remaining == null ? '待确认' : remaining.toLocaleString('zh-CN') + ' 点'}
      </strong></p>}
    </header>
    {plan && <ConfigProvider getPopupContainer={() => panel.current ?? document.body}>
      <section>
        <h2>送审范围与审核标准</h2>
        {!plan.work_item_types.length ? <p>这个空间没有可用的工作项类型。</p> :
          <div className="configuration-grid configuration-target">
            <Choice label="工作项类型" busy={locked} options={plan.work_item_types} selected={type}
              onChange={key => { if (key !== type) void run({ work_item_type_key: key }); }} />
            {type && <Choice label="资料范围" busy={locked} selected={scope?.kind} options={[
              { key: 'work_item', name: '工作项' }, { key: 'node', name: '指定节点' },
            ]} onChange={kind => { if (scope?.kind !== kind) chooseScope(kind === 'node' ? { kind } : { kind: 'work_item' }); }} />}
            {scope?.kind === 'node' && <Choice label="流程模板" busy={locked} options={plan.templates} selected={template}
              onChange={template_id => { if (template !== template_id) chooseScope({ kind: 'node', template_id }); }} />}
            {template && <Choice label="资料节点" busy={locked} options={plan.nodes} selected={node}
              onChange={node_id => { if (node !== node_id) chooseScope({ kind: 'node', template_id: template, node_id }); }} />}
            {complete && !incompatible && <Choice label="审核标准" busy={locked} readOnly={!!saved && readOnly} selected={selected?.customer}
              options={plan.customers.map(c => ({ key: c.code, name: c.name }))}
              onChange={key => { if (key !== selected?.customer) change(key === saved?.customer ? edit(saved) : emptySettings(key)); }} />}
          </div>}
        {incompatible && <p className="configuration-warning">工作项与指定节点不能同时启用。如需切换，请先停用已启用的配置。</p>}
        {type && !template && (!complete || incompatible) && !!enabled.length && <div className="ppap-row">
          {enabled[0].scope.kind === 'work_item' ?
            <Button disabled={locked} onClick={() => chooseScope({ kind: 'work_item' })}>工作项已启用</Button> :
            scope?.kind !== 'node' ?
              <Button disabled={locked} onClick={() => chooseScope({ kind: 'node' })}>已启用 {enabled.length} 个资料节点</Button> :
              plan.templates.map(t => {
                const count = enabled.filter(row => row.scope.kind === 'node' && row.scope.template_id === t.key).length;
                return count > 0 && <Button className="configuration-scope" key={t.key} disabled={locked}
                  onClick={() => chooseScope({ kind: 'node', template_id: t.key })}>{t.name} · 已启用 {count} 个节点</Button>;
              })}
        </div>}
        {!!otherNodes.length && <div className="ppap-row">
          <p>{saved ? '其他已启用节点' : '已启用节点'}</p>
          {otherNodes.map(({ scope, customer }) => scope.kind === 'node' &&
            <Button className="configuration-scope" key={scope.node_id} disabled={locked} onClick={() => chooseScope(scope)}>
              {nodeName(scope.node_id)} · {plan.customers.find(c => c.code === customer)?.name ?? customer}
            </Button>)}
        </div>}
        {unavailable.map(row => <div key={describe(row.scope)} className="ppap-row">
          <p>{describe(row.scope)} · 飞书当前未列出此{template ? '节点' : '模板'}</p>
          <Button disabled={locked} theme="borderless" type="danger" onClick={() => setConfirmDisable(row)}>停用此绑定</Button>
        </div>)}
        {draft && !!otherNodes.length && <p>同一附件栏只能在一个节点送审，其他节点可用它比对。每个节点须使用独立的结果字段。</p>}
        {draft && <p>保存后生效。切换范围或标准会清除未保存的修改。</p>}
      </section>
      {props && <>
        <Mappings {...props} />
        <Destinations {...props} />
      </>}
    </ConfigProvider>}
    <footer className="configuration-actions">
      {notice && <p role="status" className="configuration-warning">{notice}</p>}
      {failure && <p role="alert">{failure}</p>}
      {failure && !final && <Button disabled={locked} onClick={() => void run(target)}>重新读取</Button>}
      {plan && (confirmDisable ? <>
          <p className="configuration-warning">停用后，{confirmDisable === saved && node ? '「' + nodeName(node) + '」' : describe(confirmDisable.scope)}将不能发起新审核。</p>
          <div className="ppap-row">
            <Button disabled={locked} type="tertiary" onClick={() => setConfirmDisable(null)}>取消</Button>
            <Button disabled={locked} type="danger" theme="solid" onClick={() => void run({ work_item_type_key: type, scope: confirmDisable.scope }, 'disable')}>确认停用</Button>
          </div>
        </> : selected && <>
          {issue && <p role="status" className="configuration-warning">{issue}</p>}
          {canDeliver && <Checkbox checked={deliver} disabled={locked} onChange={event => setDeliver(!!event.target.checked)}>
            将此范围内各工作项最新有效的审核结果补写到所选字段
          </Checkbox>}
          <div className="ppap-row">
            {draft ? <>
              <Button disabled={locked} type="tertiary" onClick={reset}>取消</Button>
              <Button loading={busy === 'save'} theme="solid" disabled={locked || !!issue || (!!saved && same(saved, draft) && !deliver)} onClick={() => void run(target, 'save')}>保存并启用</Button>
            </> : saved && <>
              <Button loading={busy === 'disable'} disabled={locked} theme="borderless" type="danger" onClick={() => setConfirmDisable(saved)}>停用</Button>
              <Button disabled={locked} theme="solid" onClick={() => change(edit(saved))}>修改配置</Button>
            </>}
          </div>
        </>)}
    </footer>
  </main>;
}

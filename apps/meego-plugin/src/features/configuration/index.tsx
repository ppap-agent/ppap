// Configuration uses a fresh auth code per request and never creates a host session.
import { Button, Checkbox, Spin, Tag } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { pluginId, PPAP_API_URL } from '../../shared/config';
import { useVisiblePanel } from '../../shared/visible-panel';
import { toast } from '../../shared/feedback';
import { mountEntry } from '../../shared/mount-entry';
import { PpapError, refused, replyError, say } from '../../shared/ppap';
import { edit, emptySettings, problem, same, sameInputs, sameScope, type Plan, type Scope, type Settings } from './settings';
import { Choice, Destinations, Mappings } from './Mappings';
import './style.css';

type Target = { work_item_type_key?: string; scope?: Scope };
type Operation = 'read' | 'save' | 'disable' | 'create_outputs';
type Change = { operation: Operation; expected_revision?: number; settings?: Settings; confirm_delivery?: true };
const allowanceText = {
  none: '本空间未统一授权用点。',
  available: '本空间已授权用点。',
  exhausted: '本空间用点额度已用完。',
};

async function request(space: string, target: Target, change: Change): Promise<Plan> {
  const { code } = await window.JSSDK.utils.getAuthCode();
  const plugin = pluginId();
  const response = await fetch(PPAP_API_URL + '/integrations/meego/configuration', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'omit',
    body: JSON.stringify({ code, ...(plugin && { plugin_id: plugin }), project_key: space, ...target, ...change }),
  });
  if (!response.ok) throw await replyError(response, 'configuration_failed');
  const plan: Plan = await response.json();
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

function Configuration() {
  const panel = useVisiblePanel<HTMLElement>();
  const [plan, setPlan] = useState<Plan | null>(null);
  const [target, setTarget] = useState<Target>({});
  const [draft, setDraft] = useState<Settings | null>(null);
  const [deliver, setDeliver] = useState(false);
  const [busy, setBusy] = useState<Operation | null>('read');
  const [failure, setFailure] = useState('');
  const [notice, setNotice] = useState('');
  const [confirm, setConfirm] = useState<'disable' | 'create_outputs' | null>(null);
  const [final, setFinal] = useState(false);
  const latest = useRef(0);
  const writing = useRef(false);
  const space = useRef('');
  const { work_item_type_key: type, scope } = target;
  const template = scope?.kind === 'node' ? scope.template_id : undefined;
  const node = scope?.kind === 'node' ? scope.node_id : undefined;
  const complete = scope?.kind === 'work_item' || !!node;
  const saved = plan?.settings && scope && sameScope(plan.settings.scope, scope) ? plan.settings : null;
  const configured = (plan: Plan) => plan.configured_scopes.find(row => row.scope.kind === 'work_item'
    ? scope?.kind === 'work_item' : template && row.scope.template_id === template);
  const active = plan && configured(plan);
  const activeNode = active?.scope.kind === 'node' ? active.scope.node_id : null;
  const incompatible = scope && plan?.configured_scopes.some(row => row.scope.kind !== scope.kind);
  const revision = saved?.revision ?? active?.revision ?? 0;
  const selected = draft ?? saved;
  const issue = selected && plan ? problem(plan, selected) : '';
  const canDeliver = saved && draft && !issue && sameInputs(saved, draft);

  function change(next: Settings | null) {
    setDeliver(false); setConfirm(null); setDraft(next); setFailure(''); setNotice('');
  }

  async function run(next: Target, operation: Operation = 'read') {
    if (writing.current) return;
    const id = ++latest.current;
    writing.current = operation !== 'read';
    setConfirm(null); setFailure(''); setNotice(''); setBusy(operation);
    const command: Change = { operation };
    if (operation === 'save' && draft) {
      command.settings = edit(draft);
      if (canDeliver && deliver) command.confirm_delivery = true;
    }
    setDeliver(false);
    if (operation === 'save' || operation === 'disable') command.expected_revision = revision;
    try {
      const { spaceId } = await window.JSSDK.configuration.getContext();
      if (!spaceId) throw new PpapError('space_unknown', 0);
      if (space.current && space.current !== spaceId) throw new PpapError('space_switched', 0);
      space.current = spaceId;
      let result: Plan;
      let stale = false;
      try {
        result = await request(spaceId, next, command);
      } catch (error) {
        stale = error instanceof PpapError && error.code === 'settings_changed';
        if (operation === 'read' || (refused(error) && !stale)) throw error;
        // Never replay a write after a lost receipt or a version conflict.
        result = await request(spaceId, next, { operation: 'read' });
      }
      if (latest.current !== id) return;
      setTarget(next); setPlan(result);
      const current = result.settings && next.scope && sameScope(result.settings.scope, next.scope) ? result.settings : null;
      if (stale || (operation === 'create_outputs' && (configured(result)?.revision ?? 0) !== revision)) {
        setDraft(null);
        setNotice('生效配置已变更，请核对重新读取的内容后再修改。');
      } else if (operation === 'create_outputs' && draft) {
        if (result.created_outputs) {
          setDraft({ ...draft, outputs: { ...result.created_outputs, feedback: draft.outputs.feedback } });
          setNotice('已读取标准结果字段，请核对写入位置和结论选项后保存。');
        } else {
          const issues = result.fields?.filter(f => f.detail && !['created', 'ready'].includes(f.state)) ?? [];
          setNotice(issues.length ? issues.map(f => f.name + ' · ' + f.detail).join(' ') : '未确认创建结果。请从当前字段中手动选择，不要重复创建。');
        }
      } else {
        setDraft(null);
        if (command.settings) {
          if (current && current.revision > revision && same(current, command.settings)) toast('success', '已保存');
          else setNotice('当前生效的配置与提交内容不一致，已重新读取。请核对后再修改。');
        }
        if (operation === 'disable') {
          if (!configured(result)) toast('success', '已停用');
          else setNotice('未确认停用，已重新读取当前配置。');
        }
      }
    } catch (error) {
      if (latest.current !== id) return;
      const end = Boolean(closed(error)) || (error instanceof PpapError && error.code === 'space_switched');
      if (end || (error instanceof PpapError && [401, 403].includes(error.status))) { setPlan(null); setDraft(null); }
      if (operation !== 'read' && !refused(error)) {
        setPlan(null); setTarget(next); setDraft(null);
        setNotice('未确认操作结果，请重新读取配置。');
      }
      setFailure(failureText(error)); setFinal(end);
    } finally {
      if (latest.current === id) { writing.current = false; setBusy(null); }
    }
  }

  useEffect(() => { void run({}); return () => { ++latest.current; }; }, []);

  const locked = busy !== null;
  const readOnly = !draft;
  const chooseScope = (scope: Scope) => void run({ work_item_type_key: type, scope });
  const reset = () => change(null);
  const props = plan && selected ? { plan, draft: selected, busy: locked, readOnly, change } : null;
  return <main ref={panel} className="ppap-page ppap-configuration">
    <div className="ppap-row">
      <h1>PPAP 审核设置</h1>
      {locked && <span role="status" aria-label="正在处理"><Spin /></span>}
      {draft ? <Tag color="blue">编辑中</Tag> : saved && <Tag color={issue ? 'orange' : 'green'}>{issue ? '需要修改' : '已启用'}</Tag>}
    </div>
    {plan && <>
      <p>{plan.space.name} · {plan.space.allowance && allowanceText[plan.space.allowance]}额度与申请见「PPAP 用点授权」。</p>
      <section>
        <h2>范围与标准</h2>
        {!plan.work_item_types.length && <p>这个空间没有可用的工作项类型。</p>}
        <div className="configuration-grid">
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
        </div>
        {incompatible && <p>工作项与指定节点不能同时启用。如需切换，请先打开并停用下列配置。</p>}
        {type && (!complete || incompatible) && !!plan.configured_scopes.length && <div className="ppap-row">
          <p>已启用</p>
          {plan.configured_scopes.map(({ scope, customer }) => {
            const name = scope.kind === 'work_item' ? '工作项' : (plan.templates.find(t => t.key === scope.template_id)?.name ?? '模板 ' + scope.template_id);
            return <Button className="configuration-scope" key={JSON.stringify(scope)} disabled={locked} onClick={() => chooseScope(scope)}>
              {name} · {plan.customers.find(c => c.code === customer)?.name ?? customer}
            </Button>;
          })}
        </div>}
        {complete && activeNode && !saved && <p>
          保存后将替换此模板的资料节点「{plan.nodes.find(n => n.key === activeNode)?.name ?? activeNode}」。
        </p>}
        {!!draft && <p>修改仅在保存后生效。切换范围或标准会重置当前编辑。</p>}
      </section>
      {props && <>
        <Mappings {...props} />
        <Destinations {...props} create={() => { setDeliver(false); setConfirm('create_outputs'); }} />
      </>}
    </>}
    <div className="configuration-actions">
      {notice && <p role="status">{notice}</p>}
      {failure && <p role="alert">{failure}</p>}
      {failure && !final && <Button disabled={locked} onClick={() => void run(target)}>重新读取</Button>}
      {plan && selected && <>
        {issue && <p role="status">{issue}</p>}
        {confirm ? <div className="ppap-row">
          <span>{confirm === 'disable' ? '停用后，此范围将不能发起新审核。' : '在飞书项目创建或补齐标准字段，并填入三个结果位置。'}</span>
          <Button disabled={locked} type={confirm === 'disable' ? 'danger' : 'primary'} onClick={() => void run(target, confirm)}>
            {confirm === 'disable' ? '确认停用' : '确认创建'}
          </Button>
          <Button disabled={locked} type="tertiary" onClick={() => setConfirm(null)}>取消</Button>
        </div> : <div className="ppap-row">
          {draft ? <>
            {canDeliver && <Checkbox checked={deliver} disabled={locked} onChange={event => setDeliver(!!event.target.checked)}>
              将此范围内各工作项最新有效的审核结果补写到所选字段
            </Checkbox>}
            <Button theme="solid" disabled={locked || !!issue || (!!saved && same(saved, draft) && !deliver)} onClick={() => void run(target, 'save')}>保存并启用</Button>
            <Button disabled={locked} type="tertiary" onClick={reset}>取消</Button>
          </> : saved && <>
            <Button disabled={locked} onClick={() => change(edit(saved))}>修改配置</Button>
            <Button disabled={locked} theme="borderless" type="danger" onClick={() => setConfirm('disable')}>停用</Button>
          </>}
        </div>}
      </>}
    </div>
  </main>;
}

export default function main() {
  return mountEntry(<Configuration />, true);
}

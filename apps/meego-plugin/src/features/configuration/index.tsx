import { useEffect, useRef, useState } from 'react';
import { Button } from '@douyinfe/semi-ui';
import { mountEntry } from '../ppap_tab/mount-entry';
import { pluginId, PPAP_API_URL } from '../ppap_tab/config';
import './style.css';

const states = { ready: '可复用', missing: '待创建', conflict: '需处理冲突', created: '已创建', unknown: '结果待核实', failed: '未完成' };

type Plan = {
  project_key: string; project_name: string;
  types: { key: string; name: string }[]; work_item_type_key: string | null;
  fields: { alias: string; name: string; state: keyof typeof states; detail: string }[];
  layout_verified: false;
};

class ConfigurationError extends Error {
  constructor(message: string, readonly denied = false) { super(message); }
}

async function request(space: string, type: string | null, apply: boolean): Promise<Plan> {
  const { code } = await window.JSSDK.utils.getAuthCode();
  const plugin = pluginId();
  const response = await fetch(PPAP_API_URL + '/integrations/meego/configuration', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'omit',
    body: JSON.stringify({ code, project_key: space, ...(plugin && { plugin_id: plugin }),
      ...(type && { work_item_type_key: type }), ...(apply && { apply: true }) }),
  });
  if (!response.ok) {
    if (response.status === 403) throw new ConfigurationError('没有此空间的配置权限，或插件未获授权。请让空间管理员检查插件权限。', true);
    throw new ConfigurationError('未能读取飞书字段配置，请检查连接和插件权限后重新检查。');
  }
  const result: Plan = await response.json();
  if (result.project_key !== space || (type && result.work_item_type_key !== type)) {
    throw new ConfigurationError('返回的配置不属于当前空间或所选工作项类型，请重新检查。');
  }
  return result;
}

function Configuration() {
  const [plan, setPlan] = useState<Plan | null>(null);
  const [selected, select] = useState<string | null>(null);
  const [busy, setBusy] = useState<'read' | 'write' | null>('read');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const latest = useRef(0);
  const writing = useRef(false);

  async function load(type: string | null, apply = false) {
    if (writing.current) return;
    const id = ++latest.current;
    writing.current = apply;
    setBusy(apply ? 'write' : 'read'); setError(''); setNotice(''); select(type);
    try {
      const { spaceId } = await window.JSSDK.configuration.getContext();
      if (!spaceId) throw new ConfigurationError('未取得当前空间，请从空间的插件管理中重新打开配置。');
      if (plan && spaceId !== plan.project_key) throw new ConfigurationError('当前空间已切换，请重新检查后选择工作项类型。');
      let result: Plan;
      try {
        result = await request(spaceId, type, apply);
      } catch (err) {
        if (!apply || (err instanceof ConfigurationError && err.denied)) throw err;
        // The external write may have succeeded. Recover by reading only, never replay it.
        if (latest.current === id) setNotice('提交回执未确认，已改为只读核对。');
        result = await request(spaceId, type, false);
      }
      if (latest.current !== id) return;
      if (!type && !result.work_item_type_key && result.types.length === 1) {
        result = await request(spaceId, result.types[0].key, false);
      }
      if (latest.current !== id) return;
      setPlan(result); select(result.work_item_type_key);
    } catch (err) {
      if (latest.current === id) {
        setPlan(null);
        setError(err instanceof ConfigurationError ? err.message : '未能核对当前空间，请从插件管理重新打开配置。');
      }
    } finally {
      if (latest.current === id) { writing.current = false; setBusy(null); }
    }
  }

  useEffect(() => { void load(null); return () => { ++latest.current; }; }, []);
  const fields = plan?.work_item_type_key === selected ? plan?.fields ?? [] : [];
  const allReady = fields.length > 0 && fields.every(f => f.state === 'ready' || f.state === 'created');
  const canCreate = fields.some(f => f.state === 'missing');

  return <main className="ppap-configuration">
    <header><h1>配置 PPAP 审核字段</h1><p>为本空间要送审的工作项准备资料、结论和报告字段。不会开始审核或扣点。</p></header>
    {plan && <section aria-label="配置范围">
      <h2>{plan.project_name}</h2>
      {plan.types.length > 1 ? <label>选择要接入的工作项类型
        <select value={selected ?? ''} disabled={busy === 'write'} onChange={e => void load(e.target.value)}>
          <option disabled value="">请选择</option>
          {plan.types.map(t => <option key={t.key} value={t.key}>{t.name}</option>)}
        </select></label> : <p>{plan.types[0]?.name ?? '当前空间没有可配置的工作项类型。'}</p>}
    </section>}
    {busy && <p role="status">{busy === 'write' ? '正在补齐字段，随后核对飞书中的实际结果…' : '正在读取飞书中的字段配置…'}</p>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
    {fields.length > 0 && <section aria-label="标准字段"><h2>标准字段</h2>
      <ul>{fields.map(f => <li key={f.alias}><div><strong>{f.name}</strong><span>{states[f.state]}</span></div>{f.detail && <p>{f.detail}</p>}</li>)}</ul>
      {allReady && <p role="status"><strong>字段已就绪。</strong> 请回到工作项详情检查布局。如未显示，请到「空间配置 → 工作项管理 → 详情页布局」加入相应字段。</p>}
    </section>}
    <div className="configuration-actions">
      {canCreate && <Button theme="solid" disabled={!!busy} onClick={() => void load(selected, true)}>补齐 PPAP 标准字段</Button>}
      {!busy && <Button onClick={() => void load(plan ? selected : null)}>重新检查</Button>}
    </div>
  </main>;
}

export default function main() {
  return mountEntry(<Configuration />);
}

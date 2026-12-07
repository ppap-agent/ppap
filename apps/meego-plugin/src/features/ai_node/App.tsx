// The PPAP AI node's card. It is built for the AI node app (apps/meego-ai-node) from this project, so it
// shows the same conclusion as the plugin's node card: one implementation, one wording. Above it, where
// the flow stands; the shared card offers an actionable next step even when the tab is unavailable.
import { Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useState } from 'react';
import Card from '../ppap_node/Card';

const { Text } = Typography;
type Props = { ai_node_running?: string };

const view: Record<string, { label: string; color: 'blue' | 'green' | 'grey' | 'orange' }> = {
  idle: { label: '未开始', color: 'grey' }, running: { label: '等待审核', color: 'blue' },
  done: { label: '已完成', color: 'green' }, stopped: { label: '已停止', color: 'grey' }, error: { label: '出错', color: 'orange' },
};

// Stable across renders, so the card reads its work item once.
const where = () => window.JSSDK.aiNode.getContext();

export default function App() {
  const [status, setStatus] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    let off: undefined | (() => void);
    window.JSSDK.aiNode.getProps().then(async props => {
      if (!live) return;
      setStatus((props as Props).ai_node_running ?? null);
      const stop = await window.JSSDK.aiNode.watch((next: Props) => {
        if (live) setStatus(next.ai_node_running ?? null);
      }, ['ai_node_running' as never]);
      if (live) off = stop;
      else stop();
    }).catch(() => { /* The PPAP summary does not depend on a live node-status signal. */ });
    return () => { live = false; off?.(); };
  }, []);

  const shown = status ? view[status] : null;
  const lead = shown && <Text size="small"><Tag size="small" color={shown.color}>{shown.label}</Tag> 流程节点</Text>;
  return <Card context={where} lead={lead} />;
}

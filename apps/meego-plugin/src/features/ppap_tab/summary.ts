import { conclusionLabel, executionLabel, noConclusionLabel, noRoundLabel } from '../../shared/audit-display';
import type { AiNode, Release } from './data';
import type { Submission } from './confirmation-intent';
import type { AuditSummary, Task } from './model';

export type SummaryTask = AuditSummary & {
  creator: Task['creator'];
  // Submitted with the Feishu Project identity alone and not yet accepted (#388).
  submission?: Submission | null;
  conclusion: Task['conclusion'];
  progress: { completed: number; total: number } | null;
  attention_count: number | null;
};
export type ItemSummary = {
  work_item_url: string;
  active: SummaryTask | null;
  last: SummaryTask | null;
  attachment_count: number;
  attachment_field_keys: string[];
  materials_changed: boolean | null;
  comment_written: boolean | null;
  last_release: Release | null;
  ai_node: AiNode;
};

/** Both cards and the tab read this one projection, never a conclusion calculated from a document list. */
export function summaryLines({ active, last, materials_changed, comment_written }: ItemSummary) {
  const progress = active?.progress;
  const activeText = active?.state === 'matching' ? '本轮正在匹配规则'
    : active?.state === 'pending_confirm' ? (active.submission?.state === 'waiting' ? '本轮已提交，等待企业批准' : '本轮待确认')
    : active ? `本轮${executionLabel.running}${progress && progress.total > 0 ? ` · 已完成 ${progress.completed} / ${progress.total} 份` : ''}` : null;
  const lastText = last ? [
    `${active ? '上轮' : '本轮'} ${last.conclusion ? conclusionLabel[last.conclusion] : noConclusionLabel}`,
    last.attention_count === null ? '待处理数量暂不可用' : `待处理 ${last.attention_count} 项`,
  ].join(' · ') : null;
  return {
    current: activeText ?? lastText ?? noRoundLabel,
    previous: activeText ? lastText : null,
    stale: !last || materials_changed === false ? null : materials_changed
      ? '附件有变：该轮结论仅适用于变更前的资料。'
      : '暂无法核对工作项附件与该轮资料是否一致。',
    receipt: last ? `${active ? '上轮' : '本轮'}评论${comment_written === null ? '写回状态暂不可用' : comment_written ? '已写回' : '尚未写回'}` : null,
  };
}

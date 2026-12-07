import { Banner, Button, Input, Radio, RadioGroup, Select, Space, Tag, TextArea, Typography } from '@douyinfe/semi-ui';
import { useId, useRef, useState } from 'react';
import { judgmentLabel, reviewOf } from './model';
import type { Check, Citation, Review, TaskFile } from './model';
import { call, PpapError, say } from './ppap';
import { canCite, citationKey, CITATION_LIMIT, CITATION_TEXT_LIMIT, machineReviewCitations } from './review-evidence';

const { Paragraph, Text } = Typography;
const judgments = ['confirm', 'disagree', 'unknown', 'manual-satisfied', 'manual-unsatisfied'] as const;
const emptyCitation: Citation = { file_version_id: '', location: '', excerpt: '' };

export type ReviewDraft = {
  version: number; judgment: string; rationale: string; nextStep: string;
  citations: Citation[]; citationsEdited: boolean; manual: Citation;
};
export const reviewDraftKey = (roundId: string, itemKey: string) => JSON.stringify([roundId, itemKey]);

function newDraft(saved: Review | null): ReviewDraft {
  return { version: saved?.version ?? 0, judgment: saved?.judgment ?? '', rationale: saved?.rationale ?? '',
    nextStep: saved?.next_step ?? '', citations: saved?.citations ?? [], citationsEdited: false, manual: emptyCitation };
}

export function ReviewForm({ roundId, itemKey, check, files, editable, drafts, onChanged }: {
  roundId: string; itemKey: string; check: Check; files: TaskFile[]; editable: boolean; drafts: Map<string, ReviewDraft>; onChanged: () => Promise<void>;
}) {
  const key = reviewDraftKey(roundId, itemKey);
  const [localSaved, setLocalSaved] = useState<Review | null>(null);
  const current = reviewOf(check);
  const saved = localSaved && localSaved.version > (current?.version ?? 0) ? localSaved : current;
  const id = useId();
  const [draft, setDraft] = useState<ReviewDraft | null>(() => editable ? drafts.get(key) ?? (saved ? null : newDraft(null)) : null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const sending = useRef(false);
  const sources = new Map(files.map(row => [row.file.id, row.file.original_filename]));
  const sourceIds = new Set(sources.keys());

  function change(next: ReviewDraft) {
    drafts.set(key, next);
    setDraft(next);
  }
  function cancel() {
    drafts.delete(key);
    setDraft(saved ? null : newDraft(null));
    setNotice('');
  }

  function showCitations(citations: Citation[], remove?: (index: number) => void) {
    return citations.length > 0 && <ul className="writeback-destinations">
      {citations.map((cit, index) => <li key={citationKey(cit) + index}>
        <Text strong>{sources.get(cit.file_version_id) ?? '本轮不可用的原件'} · {cit.location}</Text>
        <Paragraph className="pre">{cit.excerpt}</Paragraph>
        {remove && <Button size="small" theme="borderless" disabled={busy} onClick={() => remove(index)} aria-label={`移除引用 ${cit.location}`}>移除引用</Button>}
      </li>)}
    </ul>;
  }
  function showSaved(review: Review) {
    return <>
      <div><Tag color="blue" type="light">{judgmentLabel[review.judgment] || review.judgment}</Tag></div>
      <Paragraph className="pre">{review.rationale}</Paragraph>
      {review.next_step && <Paragraph className="pre" type="tertiary">下一步：{review.next_step}</Paragraph>}
      {showCitations(review.citations ?? [])}
    </>;
  }

  if (!editable || !draft) return saved ? <section className="review" aria-label="人工复核">
    <Text strong className="label">人工复核</Text>
    {notice && <Banner type="warning" fullMode={false} closeIcon={null} description={notice} />}
    {showSaved(saved)}
    {editable && <div><Button size="small" onClick={() => { setDraft(newDraft(saved)); setNotice(''); }}>修改复核</Button></div>}
  </section> : null;

  const selected = new Set(draft.citations.map(citationKey));
  const suggested = machineReviewCitations(check.evidence, sourceIds);
  const pendingManual = Boolean(draft.manual.location.trim() || draft.manual.excerpt.trim());
  const atLimit = draft.citations.length >= CITATION_LIMIT;
  const stale = draft.version !== (saved?.version ?? 0);
  const manual = draft.judgment.startsWith('manual-');
  const valid = Boolean(draft.judgment && draft.rationale.trim() && !stale && !pendingManual
    && Array.from(draft.rationale.trim()).length <= 2000 && Array.from(draft.nextStep.trim()).length <= 2000
    && draft.citations.length <= CITATION_LIMIT && draft.citations.every(cite => canCite(cite, sourceIds))
    && (!manual || draft.citations.length > 0));

  function dismissCitation(index: number) {
    change({ ...draft!, citationsEdited: true, citations: draft!.citations.filter((_, i) => i !== index) });
  }
  function addCitation(cite: Citation, fromManual = false) {
    if (!canCite(cite, sourceIds) || atLimit || selected.has(citationKey(cite))) return;
    change({ ...draft!, citations: [...draft!.citations, cite], citationsEdited: true, manual: fromManual ? emptyCitation : draft!.manual });
  }
  const manualCitation = { ...draft.manual, location: draft.manual.location.trim(), excerpt: draft.manual.excerpt.trim() };

  async function submit() {
    if (!draft || !valid || sending.current) return;
    sending.current = true;
    setBusy(true);
    setNotice('');
    const body = { item_key: itemKey, version: draft.version, judgment: draft.judgment, rationale: draft.rationale.trim(),
      next_step: draft.nextStep.trim(), citations: draft.citations };
    try {
      await call(`/rounds/${roundId}/reviews`, { method: 'PUT', body });
      if (drafts.get(key) === draft) drafts.delete(key);
      setLocalSaved({ ...body, version: draft.version + 1 });
      setDraft(null);
      void window.JSSDK.toast?.success('复核已保存');
      await onChanged().catch(() => setNotice('复核已保存；暂未刷新审核详情。'));
    } catch (failure) {
      setNotice(say(failure));
      if (failure instanceof PpapError && failure.code === 'review_conflict') await onChanged().catch(() => undefined);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  return (
    <section className="review" aria-label="人工复核">
      <Text strong className="label">人工复核</Text>
      {notice && <Banner type="warning" fullMode={false} closeIcon={null} description={notice} />}
      {stale && saved && <details>
        <summary>已有更新的复核，先核对再保存草稿</summary>
        {showSaved(saved)}
        <Button disabled={busy} size="small" onClick={() => {
          change({ ...draft, version: saved.version, citations: draft.citationsEdited ? draft.citations : saved.citations ?? [] });
          setNotice('');
        }}>已核对，继续修改最新版本</Button>
      </details>}
      <RadioGroup direction="vertical" aria-label="人工判断" value={draft.judgment} disabled={busy} onChange={event => change({ ...draft, judgment: String(event.target.value) })}>
        {judgments.map(value => <Radio key={value} value={value}>{judgmentLabel[value]}</Radio>)}
      </RadioGroup>
      <label htmlFor={`${id}-why`}>理由</label>
      <TextArea id={`${id}-why`} value={draft.rationale} maxLength={2000} autosize={{ minRows: 2, maxRows: 8 }} disabled={busy}
        onChange={rationale => change({ ...draft, rationale })} placeholder="说明你的判断依据" />
      <label htmlFor={`${id}-next`}>下一步（选填）</label>
      <TextArea id={`${id}-next`} value={draft.nextStep} maxLength={2000} autosize={{ minRows: 1, maxRows: 6 }} disabled={busy}
        onChange={nextStep => change({ ...draft, nextStep })} placeholder="例如：请供应商更正后重新提交" />
      <section aria-label="人工复核引用">
        <Text strong>已选原件引用（{draft.citations.length}/{CITATION_LIMIT}）</Text>
        {showCitations(draft.citations, dismissCitation)}
        {manual && !draft.citations.length && <div><Text type="tertiary" size="small">人工确认须指出所依据的原件位置和原文。</Text></div>}
        {!!suggested.length && <details><summary>从机器证据选择要引用的原件</summary>
          <ul className="writeback-destinations">{suggested.map(cite => {
            const key = citationKey(cite);
            const added = selected.has(key);
            return <li key={key}>
              <Text strong>{sources.get(cite.file_version_id)} · {cite.location}</Text>
              <Paragraph className="pre">{cite.excerpt}</Paragraph>
              <Button size="small" disabled={busy || atLimit || added} onClick={() => addCitation(cite)}
                aria-label={`引用原件 ${cite.location}`}>{added ? '已引用' : '引用此处原件'}</Button>
            </li>;
          })}</ul>
        </details>}
        <details open={pendingManual || undefined}>
          <summary>自行填写原件引用</summary>
          <Text id={`${id}-source`}>本轮原件</Text>
          <Select aria-labelledby={`${id}-source`} value={draft.manual.file_version_id || undefined} disabled={busy || atLimit} placeholder="选择本轮送审或比对资料"
            optionList={files.map(row => ({ value: row.file.id, label: sources.get(row.file.id)! + (row.audit ? '（送审）' : '（比对）') }))}
            onChange={value => change({ ...draft, manual: { ...draft.manual, file_version_id: String(value) } })} />
          <label htmlFor={`${id}-where`}>原件位置</label>
          <Input id={`${id}-where`} value={draft.manual.location} maxLength={CITATION_TEXT_LIMIT} disabled={busy || atLimit}
            onChange={location => change({ ...draft, manual: { ...draft.manual, location } })} placeholder="例如：工作表 PFD 第 12 行" />
          <label htmlFor={`${id}-quote`}>原文摘录</label>
          <TextArea id={`${id}-quote`} value={draft.manual.excerpt} maxLength={CITATION_TEXT_LIMIT} autosize={{ minRows: 1, maxRows: 4 }} disabled={busy || atLimit}
            onChange={excerpt => change({ ...draft, manual: { ...draft.manual, excerpt } })} />
          <Space>
            <Button size="small" disabled={busy || atLimit || !canCite(manualCitation, sourceIds) || selected.has(citationKey(manualCitation))}
              onClick={() => addCitation(manualCitation, true)}>添加这条原件引用</Button>
            {pendingManual && <Button size="small" theme="borderless" disabled={busy} onClick={() => change({ ...draft, manual: emptyCitation })}>清空未添加的引用</Button>}
          </Space>
        </details>
      </section>
      <Space>
        <Button theme="solid" type="primary" disabled={!valid} loading={busy} onClick={() => void submit()}>保存复核</Button>
        {(saved || drafts.has(key)) && <Button disabled={busy} onClick={cancel}>放弃未保存修改</Button>}
      </Space>
    </section>
  );
}

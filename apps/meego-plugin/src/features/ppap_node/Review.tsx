import { Button, Radio, RadioGroup, TextArea, Typography } from '@douyinfe/semi-ui';
import { useEffect, useState } from 'react';
import { itemPath } from '../../shared/host';
import { call, evidenceUnavailable, lostAccess, newId, refused, say } from '../../shared/ppap';
import { beijingMinute } from '../../shared/time';
import type { Face } from './Frame';

type Fact = { file_name: string; field: string; prompt: string; label: string };
type Question = Fact & {
  file_version_id: string;
  answer_type: 'boolean' | 'text';
  clause_ids: string[];
  fingerprint: string;
};
type Answer = { value: boolean | string; rationale: string };
type Decision = Fact & Answer & { operation_id: string; reviewed_at: string; reviewer: string };
type ReviewView = {
  round_id: string;
  revision: number;
  pending: number;
  questions: Question[];
  records: Decision[];
};

function FactInput({ question, busy, submit }: { question: Question; busy: boolean; submit: (answer: Answer) => void }) {
  const [value, setValue] = useState<boolean | string>('');
  const [reason, setReason] = useState('');
  const answer = typeof value === 'string' ? value.trim() : value;
  const rationale = reason.trim();
  return <section className="ppap-fact" aria-label={question.prompt}>
    <div className="ppap-file-name">
      <strong>{question.file_name}</strong>
      <span className="ppap-file-meta">{[question.label, ...question.clause_ids].filter(Boolean).join(' · ')}</span>
    </div>
    <div className="ppap-check-text">{question.prompt}</div>
    {question.answer_type === 'boolean'
      ? <RadioGroup aria-label={question.prompt} value={value === '' ? undefined : String(value)} disabled={busy}
          onChange={event => setValue(event.target.value === 'true')}>
          <Radio value="true">是</Radio>
          <Radio value="false">否</Radio>
        </RadioGroup>
      : <TextArea aria-label={question.prompt} placeholder="请输入原件记载的内容" value={String(value)} onChange={setValue}
          disabled={busy} maxLength={2000} autosize rows={1} />}
    <TextArea aria-label="原件依据与理由" placeholder="请写明原件位置、依据与理由" maxLength={2000} rows={2}
      autosize value={reason} onChange={setReason} disabled={busy} />
    <Button theme="solid" disabled={busy || answer === '' || !rationale}
      onClick={() => submit({ value: answer, rationale })}>提交复核结果</Button>
  </section>;
}

type Props = Pick<Face, 'summary' | 'item' | 'beforeWrite' | 'reload' | 'onRefused'> & { round: string; onReviewing: (active: boolean) => void };

export function Review({ summary, item, onReviewing, round, beforeWrite, reload, onRefused }: Props) {
  const [shown, setShown] = useState<ReviewView>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [uncertain, setUncertain] = useState('');
  const path = itemPath(item) + '/review';

  useEffect(() => {
    if (shown && (summary.review_revision ?? 0) > shown.revision) {
      setShown(undefined);
      setError('复核内容已更新。请查看最新记录。');
    }
  }, [shown, summary.review_revision]);

  async function read() {
    const next = await call<ReviewView>(path + '?round_id=' + encodeURIComponent(round));
    if (next.round_id !== round) throw new Error('Review round mismatch');
    await beforeWrite();
    return next;
  }

  function failed(cause: unknown) {
    if (lostAccess(cause)) return onRefused(say(cause), evidenceUnavailable(cause));
    if (refused(cause)) {
      setShown(undefined);
      void reload();
    }
    setError(say(cause));
  }

  // Never resend an ambiguous decision. Read the original operation back in this round first.
  async function refresh(operation = '') {
    setBusy(true);
    setError('');
    try {
      const next = await read();
      setShown(next);
      setUncertain('');
      if (operation) {
        if (!next.records.some(record => record.operation_id === operation))
          setError('未查到本次复核记录，请核对当前问题后再提交。');
        void reload();
      }
    } catch (cause) {
      setUncertain(operation);
      failed(cause);
    } finally {
      setBusy(false);
    }
  }

  async function submit(question: Question, answer: Answer) {
    if (!shown || busy || uncertain) return;
    const operation_id = newId();
    setBusy(true);
    setError('');
    try {
      const next = await call<ReviewView>(path, { method: 'POST', beforeWrite, body: {
        round_id: round, operation_id, expected_revision: shown.revision,
        file_version_id: question.file_version_id, field: question.field,
        expected_question_fingerprint: question.fingerprint, ...answer,
      } });
      if (next.round_id !== round || !next.records.some(record => record.operation_id === operation_id)) {
        throw new Error('Missing review receipt');
      }
      await beforeWrite();
      setShown(next);
      void reload();
    } catch (cause) {
      if (refused(cause)) failed(cause);
      else await refresh(operation_id);
    } finally {
      setBusy(false);
    }
  }

  const readonly = summary.work_item?.ended || !summary.pending;
  const waiting = summary.writeback === 'pending';
  const answering = !readonly && !!shown?.questions.length;
  useEffect(() => {
    onReviewing(answering);
    return () => onReviewing(false);
  }, [answering, onReviewing]);
  return <section className="ppap-review" aria-label="SQE 复核">
    {error && <Typography.Text type="danger" role="alert">{error}</Typography.Text>}
    {(!shown || uncertain) && <Button disabled={busy || waiting} loading={busy} onClick={() => void refresh(uncertain)}>
      {uncertain ? '核对提交结果' : readonly ? '查看复核记录' : '复核待核实项'}
    </Button>}
    {shown && <>
      {answering && <Typography.Text type="secondary">请按原件核实。提交后将重新计算审核结论，节点仍由飞书项目流转。</Typography.Text>}
      {answering && shown.questions.map(question => <FactInput key={question.file_version_id + '/' + question.fingerprint}
        question={question} busy={busy || !!uncertain || waiting} submit={answer => void submit(question, answer)} />)}
      {!shown.questions.length && !summary.work_item?.ended && <div role="status">{shown.pending
        ? '仍有需要判断的事项，当前没有可在此复核的问题。' : '本轮已无待复核项。'}</div>}
      {!!shown.records.length && <details open={readonly}>
        <summary>复核记录（{shown.records.length}）</summary>
        <ul>{shown.records.map(record => <li key={record.operation_id} className="ppap-fact">
          <div className="ppap-file-name">
            <strong>{record.file_name}</strong>
            <span className="ppap-file-meta">{record.label}</span>
            <span className="ppap-file-meta">{record.reviewer} · {beijingMinute(record.reviewed_at)}</span>
          </div>
          <div className="ppap-check-text">{record.prompt}</div>
          <dl className="ppap-opinion">
            <dt>核实结果</dt>
            <dd className="ppap-check-text">{typeof record.value === 'boolean' ? record.value ? '是' : '否' : record.value}</dd>
            <dt>依据与理由</dt><dd className="ppap-check-text">{record.rationale}</dd>
          </dl>
        </li>)}</ul>
      </details>}
    </>}
  </section>;
}

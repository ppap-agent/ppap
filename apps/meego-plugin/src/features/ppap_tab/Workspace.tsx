// One surface for a work item's PPAP package: what is attached, what the latest round
// concluded about it, and which work remains. Only the selected view loads its details.
import { IconDownload, IconEyeOpened, IconMore } from '@douyinfe/semi-icons';
import { Banner, Button, Dropdown, Empty, Input, Modal, Progress, Select, Space, Spin, Table, Tag, TextArea, Tooltip, Typography } from '@douyinfe/semi-ui';
import { HostLink } from './HostLink';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { Data, Item, WorkspaceView } from './data';
import { itemPath, outsideText } from './data';
import { Confirm, ConfirmRow, useRevise } from './Confirm';
import type { Revise } from './Confirm';
import { PdfView } from './Evidence';
import { Guide } from './Guide';
import { PageButtons, ReviewPane } from './ReviewPane';
import type { ReviewDraft } from './ReviewForm';
import { FrozenReview, RoundHistory } from './RoundHistory';
import { executionLabel, noConclusionLabel } from '../../shared/audit-display';
import { WritebackReceipt } from './WritebackReceipt';
import './workspace-layout.css';
import { buildPackage, currentTemplate, customerName, documentTypeName, pendingStart, rectification, rememberedTemplate, rememberStart, rememberTemplate, requiredTypes, standing, templateName, templateOwner, templates, verdict } from './ledger';
import type { Doc } from './ledger';
import { bucketColor, conclusionLabel, openCount, pendingNote, verdictLabel, when, withRuleVersion } from './model';
import type { Attachment, Choice, FileVersion, Job, Task, TaskFile } from './model';
import { bytes, call, newId, PpapError, save, say, taskLink, waitFor } from './ppap';

const { Text } = Typography;
export type { WorkspaceView } from './data';
export type WorkspaceTarget = { view: WorkspaceView; taskId?: string; roundId?: string; fileId?: string; clauseId?: string };
type Props = { reviewDrafts: Map<string, ReviewDraft>; initial?: WorkspaceTarget; onViewChange: (view: WorkspaceView) => void; onExpand?: (target: WorkspaceTarget) => void; item: Item; data: Data; user: string; stalled: boolean; refresh: () => Promise<void>; onDisconnect: () => void };
type FileInput = { file_version_id: string; validation_id: string | null; selection: TaskFile['selection']; removal_reason: string | null; preferred_rule_version_id?: string; reference_only?: boolean; replacement_of_file_version_id?: string };
type Carried = { file: FileVersion; validation_id?: string; validation?: { state?: string }; preferred_rule_version_id?: string; reference_only?: boolean; rule_options?: Choice[] };

const reportReady = (row: TaskFile) => Boolean(row.audit?.report.state === 'ready' && row.audit.report.report_id && row.audit.report.artifact && row.audit.result_attempt !== null);
const reportPath = (task: Task, row: TaskFile) => {
  const audit = row.audit!;
  const query = new URLSearchParams({ round_id: audit.round_id, file_version_id: row.file.id, result_attempt: String(audit.result_attempt), artifact_id: audit.report.artifact!.artifact_id });
  return `/audit-tasks/${task.id}/reports/${audit.report.report_id}/pdf?${query}`;
};

export function Workspace({ reviewDrafts, initial, onExpand, onViewChange, item, data, user, stalled, refresh, onDisconnect }: Props) {
  const pack = useMemo(() => buildPackage(data.attachments, data.tasks, data.sources), [data]);
  const { docs, flight, latest } = pack;
  const view = useMemo(() => standing(latest, pack.previous), [latest, pack.previous]);
  const total = verdict(latest);
  // Before the first audit the person may pick the audit template; after that each round keeps its own.
  // The first audit starts from the template last used in this space, else the enterprise's default customer.
  // Every audit names its customer; without one the person picks a template before starting.
  const allTemplates = useMemo(() => templates(data.rules), [data.rules]);
  const [chosenTemplate, setChosenTemplate] = useState<string | null>(() => {
    const remembered = rememberedTemplate(item.project_key);
    return remembered && allTemplates.has(remembered) ? remembered : null;
  });
  const customer = (flight ?? latest)?.customer_preference ?? (chosenTemplate && templateOwner(chosenTemplate)) ?? data.defaultCustomer;
  const shownTemplate = chosenTemplate ?? currentTemplate(allTemplates, customer, null);
  const missing = useMemo(() => {
    const have = new Set(docs.map(doc => doc.type).filter(Boolean));
    return requiredTypes(data.customers, customer).filter(type => !have.has(type));
  }, [data.customers, customer, docs]);
  const unknownDocs = docs.filter(doc => !doc.type && ['new', 'added', 'matching'].includes(doc.state)).length;

  const [showMissing, setShowMissing] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const seen = useRef<Set<string>>(new Set());
  const [busy, setBusy] = useState('');
  const [notice, setNotice] = useState('');
  const [guide, setGuide] = useState(false);
  const [panel, setPanel] = useState<WorkspaceView>(initial?.view ?? 'materials');
  const [fileQuery, setFileQuery] = useState('');
  const [fileOffset, setFileOffset] = useState(0);
  const [liveAttachmentsFor, setLiveAttachmentsFor] = useState<string>();
  const [readback, setReadback] = useState<{ round: string; attempt: number }>();
  const writing = useRef(false);
  const [reportId, setReportId] = useState<{ round: string; file: string; artifact: string } | null>(null);
  const report = latest?.round_id === reportId?.round && reportId
    ? latest?.files.find(row => row.file.id === reportId.file && reportReady(row) && row.audit!.report.artifact!.artifact_id === reportId.artifact)
    : null;
  const [reviewFile, setReviewFile] = useState<{ round: string; file: string } | null>(null);
  const [draftTarget, setDraftTarget] = useState(initial?.view === 'confirm' ? initial.taskId : undefined);
  const [reselectTask, setReselectTask] = useState<string | null>(null);
  const revise = useRevise(refresh, setBusy, setNotice);
  const changed = data.summary.materials_changed;
  function switchPanel(next: WorkspaceView) {
    setReportId(null);
    if (next === 'confirm') setDraftTarget(data.summary.active?.id);
    setPanel(next);
    onViewChange(next);
  }
  const confirmationAttachmentSet = useRef<{ key:string; uids:Set<string> } | null>(null);
  useEffect(() => {
    if (panel !== 'confirm') { confirmationAttachmentSet.current = null; return; }
    if (data.view !== 'confirm' || !flight) return;
    const key = JSON.stringify([flight.id, flight.input_revision, flight.confirmation_basis_digest]);
    if (confirmationAttachmentSet.current?.key !== key)
      confirmationAttachmentSet.current = { key, uids: new Set(data.attachments.map(file => file.uid)) };
  }, [panel, data, flight]);
  async function verifyMaterials() {
    const baseline = confirmationAttachmentSet.current;
    if (!baseline || !flight || baseline.key !== JSON.stringify([flight.id, flight.input_revision, flight.confirmation_basis_digest])) return false;
    const fresh = await call<{ files: Attachment[] }>(`${itemPath(item)}/files`);
    const now = new Set(fresh.files.map(file => file.uid));
    // A refresh of the summary must not replace the inventory this person saw.
    return now.size === baseline.uids.size && [...baseline.uids].every(uid => now.has(uid)) &&
      flight.files.filter(row => row.selection === 'selected').every(row => now.has(data.sources[row.file.id]));
  }

  // A package is everything attached, so each attachment starts selected; a person's own choices are kept.
  useEffect(() => {
    const fresh = docs.filter(doc => !seen.current.has(doc.attachment.uid) && doc.state !== 'unsupported');
    if (fresh.length) setPicked(previous => new Set([...previous, ...fresh.map(doc => doc.attachment.uid)]));
    docs.forEach(doc => seen.current.add(doc.attachment.uid));
  }, [docs]);

  // One first task belongs to this work item, whichever entry point prepared it.
  const foreign = Boolean(flight && !flight.creator.mine);
  const revising = flight?.id === reselectTask && flight.state === 'pending_confirm' && flight.creator.mine ? flight : null;
  const choosing = reselectTask ? Boolean(revising) : !flight || Boolean(latest?.round_id && flight.state === 'pending_confirm' && foreign);
  const mine = Boolean(latest?.creator.mine);
  const chosen = docs.filter(doc => picked.has(doc.attachment.uid));
  const nodeWaiting = data.aiNode?.status === 'running';
  const [releasing, setReleasing] = useState(false);
  const [reason, setReason] = useState('');

  // When the flow is waiting on PPAP and nobody has audited this work item yet, the first audit is
  // prepared without a click: the whole package is read and matched, and stops at confirmation.
  // Nothing is accepted or charged until the person confirms. Once anyone has a task here, every
  // further audit is a person's own choice.
  const autoStarted = useRef(false);
  const preparing = useRef(false);
  useEffect(() => {
    if (panel !== 'materials' || data.view !== 'materials' || !nodeWaiting || autoStarted.current || data.tasks.length || busy || !chosen.length || !customer) return;
    autoStarted.current = true;
    void start();
  });

  async function validated(version: FileVersion, name: string, skipped: string[]): Promise<string | null> {
    const job = await call<Job>('/file-validations', { method: 'POST', body: { request_id: newId(), source_file_id: version.file_id, source_file_version_id: version.id } });
    const checked = await waitFor(() => call<Job>(`/file-validations/${job.id}`), value => !['queued', 'leased', 'running'].includes(value.status));
    if (checked.status !== 'succeeded') throw new PpapError('validation_failed', 0);
    // A file that cannot be audited is left out, with its reason shown.
    if (checked.result?.state !== 'valid') {
      skipped.push(`${name}（${(checked.result?.reasons ?? []).join('；') || '无法审核'}）`);
      return null;
    }
    return checked.id;
  }

  // Every audit covers the whole chosen package. After a first round this is a re-audit of that
  // round: files it already froze keep their version and rule (its newer version when the rule has
  // one), new attachments join as new files, so cross-file requirements are checked against the
  // complete set again.
  async function start() {
    setNotice('');
    if (!customer) {
      setNotice('请先选择审核客户：在「审核模板」中选一个客户的模板。');
      return;
    }
    if (preparing.current) return;
    preparing.current = true;
    // The work item owns the first task from creation; a lost reply is read back by exact item and task.
    const first = !latest?.round_id;
    const key = itemPath(item);
    const from = JSON.stringify([revising?.id, latest?.round_id, customer, chosen.map(doc => doc.attachment.uid).sort()]);
    try {
      const pending = pendingStart(key);
      if (pending?.from === from) {
        setBusy('正在提交…');
        const recovered = pending.request
          ? call<{ state: string; task: Task | null }>(`/audit-tasks/${pending.task}/recognitions/${pending.request}`).then(reply => reply.state === 'accepted' ? reply.task : null)
          : first
          ? call<{ task: Task }>(`${key}/tasks/${pending.task}`).then(reply => reply.task)
          : call<Task>(`/audit-tasks/${pending.task}`);
        const found = await recovered.then(
          task => task?.id === pending.task && task.creator.mine,
          failure => {
            // PPAP answers a task that does not exist as not accessible; this id was this person's own.
            if (failure instanceof PpapError && (failure.status === 403 || failure.status === 404)) return false;
            throw failure;
          },
        );
        if (found) {
          if (!first && !pending.request) await call(`/integrations/meego/tasks/${pending.task}/work-item`, { method: 'PUT', body: item });
          rememberStart(key, null);
          setReselectTask(null);
          await refresh();
          return;
        }
      }
      rememberStart(key, null);
      const earlier = !revising && latest?.round_id ? await call<{ customer_preference: string | null; files: Carried[] }>(`/rounds/${latest.round_id}/reaudit-inputs`) : null;
      const carried = new Map((earlier?.files ?? []).map(entry => [entry.file.id, entry]));
      const original = new Map(revising?.files.map(entry => [data.sources[entry.file.id], entry]));
      const provenance = (entry: TaskFile) => ({
        ...(entry.preferred_rule_version_id ? { preferred_rule_version_id: entry.preferred_rule_version_id } : {}),
        ...(entry.reference_only ? { reference_only: true } : {}),
        ...(entry.replacement_of_file_version_id ? { replacement_of_file_version_id: entry.replacement_of_file_version_id } : {}),
      });
      const inputs: FileInput[] = [];
      const skipped: string[] = [];
      for (const [index, doc] of chosen.entries()) {
        setBusy(`正在准备资料 ${index + 1}/${chosen.length}…`);
        const retained = original.get(doc.attachment.uid);
        if (retained) {
          const validation = retained.selection !== 'removed' && retained.validation_id ? retained.validation_id : await validated(retained.file, doc.attachment.name, skipped);
          if (validation) inputs.push({ file_version_id: retained.file.id, validation_id: validation, selection: 'selected', removal_reason: null, ...provenance(retained) });
          continue;
        }
        // A rule with a newer version is audited with it unless the person keeps the earlier one at confirmation.
        const found = doc.row && latest?.files.includes(doc.row) ? carried.get(doc.row.file.id) : undefined;
        const known = found && withRuleVersion(found, 'newer');
        if (known) {
          const validation = known.validation_id && known.validation?.state === 'valid' ? known.validation_id : await validated(known.file, doc.attachment.name, skipped);
          if (validation) inputs.push({ file_version_id: known.file.id, validation_id: validation, selection: 'selected', removal_reason: null, ...(known.preferred_rule_version_id ? { preferred_rule_version_id: known.preferred_rule_version_id } : known.reference_only ? { reference_only: true } : {}) });
          continue;
        }
        const version = await call<FileVersion>('/integrations/meego/files/import', { method: 'POST', body: { request_id: newId(), ...item, uid: doc.attachment.uid } });
        const validation = await validated(version, doc.attachment.name, skipped);
        if (validation) inputs.push({ file_version_id: version.id, validation_id: validation, selection: 'selected', removal_reason: null });
      }
      if (skipped.length) setNotice(`以下附件无法审核，已跳过：${skipped.join('、')}`);
      if (!inputs.length) return;
      if (revising) {
        const kept = new Set(inputs.map(row => row.file_version_id));
        const attached = new Set(data.attachments.map(file => file.uid));
        for (const row of revising.files) {
          if (kept.has(row.file.id)) continue;
          const gone = !attached.has(data.sources[row.file.id]);
          const removal = row.selection === 'removed' ? row.removal_reason : gone ? '该附件已不在当前工作项' : null;
          inputs.push({ file_version_id: row.file.id, validation_id: row.validation_id ?? null, selection: removal ? 'removed' : 'unselected', removal_reason: removal ?? null, ...provenance(row) });
        }
      }
      setBusy('正在提交…');
      const taskId = newId();
      // Rules are matched for the one customer the audit names; a re-audit keeps the earlier round's.
      const audited = earlier?.customer_preference ?? customer;
      const predecessor = revising?.predecessor_id ?? (earlier ? latest!.round_id : null);
      rememberStart(key, revising ? { task: revising.id, request: taskId, from } : { task: taskId, from });
      await call<Task>(first && !revising ? `${key}/tasks` : '/audit-tasks', { method: 'POST', body: {
        request_id: taskId, customer_preference: audited, files: inputs,
        ...(predecessor ? { predecessor_id: predecessor } : {}),
        ...(revising ? { task_id: revising.id, expected_revision: revising.input_revision } : {}),
      } });
      if (!first && !revising) await call(`/integrations/meego/tasks/${taskId}/work-item`, { method: 'PUT', body: item });
      rememberStart(key, null);
      setReselectTask(null);
      await refresh();
    } catch (failure) {
      if (failure instanceof PpapError && failure.code === 'meego_task_exists') {
        rememberStart(key, null);
        setReselectTask(null);
        await refresh().catch(() => undefined);
      }
      setNotice(say(failure));
    } finally {
      preparing.current = false;
      setBusy('');
    }
  }

  async function writeBack() {
    if (!latest?.round_id || writing.current) return;
    writing.current = true;
    const round = latest.round_id;
    setBusy('写回中…');
    setNotice('');
    try {
      const reply = await call<{ round_id: string; state: string; field: string; reports?: { state: string; written: number; total: number }; node?: string }>(`/integrations/meego/rounds/${latest.round_id}/writeback`, { method: 'POST' });
      if (reply.round_id !== latest.round_id || !['written', 'already_written'].includes(reply.state)) {
        setNotice('尚未取得本轮写回回执，请先核对工作项。');
        return;
      }
      const comment = reply.state === 'already_written' ? `${latest.number} 的评论已存在，未重复发布` : `${latest.number} 的结论已写入工作项评论`;
      const field = { written: '，并更新了“PPAP 审核结论”字段', unchanged: '，“PPAP 审核结论”字段已是该结论', not_configured: '' }[reply.field] ?? '';
      const reports = reply.reports?.state === 'written' && reply.reports.written > 0 ? `，${reply.reports.written} 份审核报告已在“PPAP 审核报告”字段` : '';
      void window.JSSDK.toast.success(comment + field + reports + (reply.node === 'completed' ? '，流程节点已完成' : ''));
      // One notice at a time, the one the person can act on first.
      const notes: string[] = [];
      if (reply.field === 'not_configured') notes.push('这个空间还没有“PPAP 审核结论”字段，管理员添加后，结论会同时写入字段，可用于流转条件和视图筛选。');
      else if (reply.field === 'unknown') notes.push('结论字段写回结果尚未核实；请先读回工作项。');
      else if (reply.field === 'failed') notes.push('结论字段更新失败，请核对字段权限。');
      if (reply.reports?.state === 'not_configured') notes.push('这个空间还没有“PPAP 审核报告”附件字段，管理员添加后，逐文件审核报告会一并写回。');
      else if (reply.reports?.state === 'pending') notes.push('有审核报告还在生成，生成后再写回一次即可补上。');
      else if (reply.reports?.state === 'unknown') notes.push('报告附件写回结果尚未核实；请先读回工作项。');
      else if (reply.reports?.state === 'failed') notes.push('审核报告未能全部附上。');
      if (reply.node === 'review_objection') notes.push('复核人对这次“符合”的结论有异议，流程节点继续等待：重新审核整包，或人工放行。');
      else if (reply.node === 'not_passed') notes.push('结论不是“符合”，流程节点继续等待：整改后重新审核整包；确需例外时，可以人工放行。');
      else if (reply.node === 'unknown') notes.push('流程节点是否完成尚未核实，请读回节点状态。');
      else if (reply.node === 'failed') notes.push('流程节点没有自动完成。');
      else if (reply.node === 'not_configured') notes.push('流程里的 PPAP 节点尚未配置完成，请联系管理员。');
      if (notes.length) setNotice(comment + '。' + notes.join(''));
      await refresh();
    } catch (failure) {
      setNotice(say(failure));
    } finally {
      writing.current = false;
      setReadback(last => ({ round, attempt: (last?.attempt ?? 0) + 1 }));
      setBusy('');
    }
  }

  // The round's creator lets the flow pass although the round did not conform; the conclusion itself stays.
  async function release() {
    if (!latest?.round_id || !reason.trim()) return;
    setBusy('正在放行…');
    setNotice('');
    try {
      const reply = await call<{ node: string }>(`/integrations/meego/rounds/${latest.round_id}/release`, { method: 'POST', body: { reason: reason.trim() } });
      setReleasing(false);
      setReason('');
      if (reply.node === 'completed') void window.JSSDK.toast.success('已放行，流程已进入下一步');
      else setNotice('放行已记录，但流程节点没有自动完成，请稍后再试一次。');
      await refresh();
    } catch (failure) {
      setNotice(say(failure));
    } finally {
      setBusy('');
    }
  }

  async function download(row: TaskFile) {
    if (!latest?.round_id || latest.round_id !== row.audit?.round_id || !reportReady(row)) return;
    try {
      save(await bytes(reportPath(latest!, row)), row.audit!.report.artifact!.filename);
    } catch (failure) {
      setNotice(say(failure));
    }
  }

  async function regenerate(row: TaskFile) {
    if (!latest?.round_id || latest.round_id !== row.audit?.round_id || !row.audit.report.regenerate_allowed) return;
    const audit = row.audit!;
    setBusy('正在重新生成报告…');
    setNotice('');
    try {
      await call(`/audit-tasks/${latest!.id}/reports/${audit.report.report_id}/regenerations`, {
        method: 'POST',
        body: { request_id: newId(), reference: { task_id: latest!.id, round_id: audit.round_id, file_version_id: row.file.id, result_attempt: audit.result_attempt, report_id: audit.report.report_id } },
      });
      await refresh();
    } catch (failure) {
      setNotice(say(failure));
    } finally {
      setBusy('');
    }
  }

  async function copyList() {
    const text = rectification(view);
    try {
      await navigator.clipboard.writeText(text);
      void window.JSSDK.toast.success('整改清单已复制');
    } catch {
      // The host clipboard takes at most 1000 characters; a longer list is saved whole instead of cut short.
      if (text.length > 1000) {
        save(new Blob([text], { type: 'text/plain;charset=utf-8' }), '整改清单.txt');
        void window.JSSDK.toast.success('整改清单较长，已下载为文本文件');
        return;
      }
      const done = await window.JSSDK.clipboard.writeText(text).catch(() => false);
      void (done ? window.JSSDK.toast.success('整改清单已复制') : window.JSSDK.toast.error('没有复制成功，请稍后重试'));
    }
  }

  const ngCount = view.issues.filter(issue => issue.check.outcome === 'NG').length;
  const written = latest?.round_id ? (data.written === null ? null : data.written.includes(latest.round_id)) : null;
  // Writing back and releasing speak for the round on the work item: only its creator does either.
  const writable = !data.summary.active && mine && Boolean(latest?.round_id) && ['PASS', 'NG', 'UNKNOWN'].includes(total);
  const startLabel = revising ? '更新本轮送审资料' : !latest ? `准备审核 ${chosen.length} 份资料` : mine ? `重新审核整包（${chosen.length} 份）` : `由我重新审核整包（${chosen.length} 份）`;
  // Once the package has changed, the next step is a new round; until then it is sharing the conclusion.
  const startFirst = !latest || changed === true || !writable || written === true;
  const released = latest?.round_id ? data.releases[latest.round_id] : undefined;
  // Only the latest, unchanged, written-back round of a waiting node can be released.
  // A reviewer's objection keeps a conforming round from completing the node on its own; the conclusion stays as found.
  const objection = Boolean(latest?.objection);
  const releasable = !data.summary.active && nodeWaiting && mine && !released && changed === false && (total === 'NG' || total === 'UNKNOWN' || (total === 'PASS' && objection));
  // Written back and conforming, the node completes itself, unless a reviewer objects.
  const waitingText =
    total === 'PASS' && objection && changed === false
      ? '流程正在等待 PPAP 审核：复核人对这次“符合”的结论有异议，写回后流程仍会等待。重新审核整包，或由发起人人工放行。'
      : '流程正在等待 PPAP 审核：核对资料并确认后开始审核；结论为“符合”并写回后，流程自动进入下一步。';

  // One primary action, chosen by where the package stands; the rest wait in the menu.
  const canStart = panel === 'materials' && data.view === 'materials' && choosing && chosen.length > 0;
  // Unreadable comments are not proof of failure. Offer readback, not a second write.
  const canWrite = writable && written === false;
  const primary: 'start' | 'write' | null = canStart && startFirst ? 'start' : canWrite ? 'write' : canStart ? 'start' : null;
  const outside = data.aiNode?.status === 'completed' && Boolean(data.aiNode.outside);
  // Where the flow stands, said once: the first of these that applies.
  const flow: { tone: Tone; text: string; spin?: boolean; action?: { label: string; run: () => void } } | null =
    total === 'ERROR' && !data.summary.active
      ? { tone: 'warning', text: '上次审核出现技术错误，结果不完整，不能写回。请重新审核。' }
      : stalled
        ? { tone: 'info', text: '处理时间较长。', action: { label: '刷新', run: () => void refresh() } }
        : foreign && flight!.state === 'pending_confirm'
            ? { tone: 'info', text: `${flight!.creator.name || '同事'} 已准备一次审核，等待其确认。${latest?.round_id ? '你也可以由自己审核整包。' : ''}` }
          : outside
              ? { tone: 'warning', text: `${outsideText}审核结论保持为“${verdictLabel[total]}”。` }
              : nodeWaiting
                ? { tone: 'info', text: waitingText }
                : released
                  ? { tone: 'neutral', text: `${released.by || '有人'} 于 ${when(released.at)} 人工放行了这次审核${data.aiNode?.status === 'completed' ? '，流程已进入下一步' : ''}。理由：${released.reason}。审核结论保持为“${verdictLabel[total]}”。` }
                  : null;
  const confirmable = data.summary.active?.state === 'pending_confirm' && data.summary.active.creator.mine && data.summary.active.id !== reselectTask;
  const currentPanel = panel;
  const activeRound = data.summary.active?.state === 'reviewing' ? data.summary.active : null;
  const frozen = activeRound && flight?.id === activeRound.id && flight.round_id && flight.round_id === activeRound.round_id ? flight : null;
  const showLiveAttachments = !activeRound || liveAttachmentsFor === activeRound.id;
  const fileNeedle = fileQuery.trim().toLocaleLowerCase();
  const filteredDocs = docs.filter(doc => !fileNeedle || [doc.attachment.name, doc.type ?? '', data.fields[doc.attachment.field_key] ?? ''].some(value => value.toLocaleLowerCase().includes(fileNeedle)));
  const pageSize = 12;
  const fileFirst = Math.min(fileOffset, Math.max(0, Math.floor((filteredDocs.length - 1) / pageSize) * pageSize));
  const pageDocs = filteredDocs.slice(fileFirst, fileFirst + pageSize);
  const goToIssues = (row: TaskFile) => {
    if (!row.audit) return;
    setReviewFile({ round: row.audit.round_id, file: row.file.id });
    switchPanel('attention');
  };
  const switchFilePage = (delta: number) => setFileOffset(Math.max(0, fileFirst + delta * pageSize));
  const changedDraft = panel === 'confirm' && draftTarget && flight?.state === 'pending_confirm' && draftTarget !== flight.id;
  const requestedFrozenRound = panel === 'attention' && initial?.view === 'attention' && initial.taskId && initial.roundId &&
    (initial.taskId !== latest?.id || initial.roundId !== latest?.round_id) ? { id: initial.taskId, round_id: initial.roundId } : null;
  const docsSection = (
    <section className="section" aria-labelledby="ppap-docs">
      <div className="section-head">
        <h3 id="ppap-docs">当前附件<span className="count">{docs.length}</span></h3>
        <Text type="tertiary" size="small">在工作项附件字段添加或更换资料</Text>
      </div>
      {activeRound && <Text type="tertiary" size="small">此处显示工作项当前的附件，不是本轮冻结的送审范围。</Text>}
      {docs.length > 0 && <Input aria-label="搜索全部资料" placeholder="搜索文件名、类型或附件字段" showClear value={fileQuery} onChange={value => { setFileQuery(value); setFileOffset(0); }} />}
      {fileNeedle && !pageDocs.length ? <Text type="tertiary">没有符合筛选条件的资料。</Text> : <DocTable docs={pageDocs} fields={data.fields} typeNames={data.typeNames} flight={flight} revise={revise} selectable={choosing && !busy} busy={Boolean(busy)} picked={picked} onPick={keys => setPicked(previous => {
        const next = new Set(previous);
        pageDocs.forEach(doc => keys.has(doc.attachment.uid) ? next.add(doc.attachment.uid) : next.delete(doc.attachment.uid));
        return next;
      })} onIssues={goToIssues} onReport={row => { if (row.audit?.report.artifact) setReportId({ round: row.audit.round_id, file: row.file.id, artifact: row.audit.report.artifact.artifact_id }); }} onDownload={row => void download(row)} onRegenerate={row => void regenerate(row)} onRefresh={() => void refresh().catch(failure => setNotice(say(failure)))} />}
      <PageButtons offset={fileFirst} count={pageDocs.length} more={fileFirst + pageSize < filteredDocs.length} previous={() => switchFilePage(-1)} next={() => switchFilePage(1)}>资料分页</PageButtons>
      {customer && missing.length > 0 && (
        <div className="missing">
          <Text type="tertiary">{customerName(data.customers, customer)} 要求的资料中，还有 {missing.length} 类没有提交。</Text>
          <Button theme="borderless" size="small" onClick={() => setShowMissing(value => !value)}>{showMissing ? '收起' : `查看 ${missing.length} 类`}</Button>
          {showMissing && (
            <div className="missing-list">
              {unknownDocs > 0 && <Text type="tertiary" size="small">有 {unknownDocs} 份附件还没有识别类型，审核后这里会更新。</Text>}
              <Text>{missing.map(type => documentTypeName(data.typeNames, type)).join('、')}</Text>
            </div>
          )}
        </div>
      )}
    </section>
  );

  if (data.view !== panel) return <p role="status"><Spin size="small" /> 正在读取所选视图…</p>;
  if (requestedFrozenRound) return <div className="workspace">
    <p>正在查看指定轮次的冻结资料，不是本轮资料。</p>
    <FrozenReview key={requestedFrozenRound.round_id} item={item} target={requestedFrozenRound} reviewDrafts={reviewDrafts} initial={initial} onExpand={onExpand} />
  </div>;
  if (changedDraft) return <div role="status">本工作项的待确认任务已变，没有改为确认新的任务。 <Button onClick={() => switchPanel('materials')}>返回工作项资料</Button></div>;
  return (
    <div className="workspace">
      <header className="hero">
        <div className="hero-actions">
          {currentPanel === 'materials' && data.view === 'materials' && choosing && (!customer || !latest && allTemplates.size > 1) && (
            <Select
              size="default"
              aria-label="审核模板"
              prefix="审核模板"
              disabled={Boolean(busy)}
              value={shownTemplate ?? undefined}
              placeholder="请选择审核客户"
              optionList={[...allTemplates.keys()].sort((a, b) => templateName(a, data.customers).localeCompare(templateName(b, data.customers), 'zh-CN')).map(key => ({ value: key, label: templateName(key, data.customers) }))}
              onChange={value => {
                setChosenTemplate(String(value));
                rememberTemplate(item.project_key, String(value));
              }}
            />
          )}
          {releasable && <Button type="warning" disabled={Boolean(busy)} onClick={() => setReleasing(true)}>人工放行</Button>}
          {confirmable && currentPanel !== 'confirm' && <Button theme="solid" type="primary" disabled={Boolean(busy)} onClick={() => switchPanel('confirm')}>核对送审范围</Button>}
          {reselectTask && !revising && <div role="status">原待确认任务已变化，本次选择不能用到另一项审核。
            <Button theme="borderless" onClick={() => setReselectTask(null)}>返回当前资料</Button>
          </div>}
          {revising && <Button theme="borderless" disabled={Boolean(busy)} onClick={() => {
            setReselectTask(null);
            switchPanel('confirm');
          }}>返回核对</Button>}
          {primary === 'start' && <Button theme="solid" type="primary" loading={Boolean(busy)} onClick={() => void start()}>{startLabel}</Button>}
          {primary === 'write' && <Button theme="solid" type="primary" loading={Boolean(busy)} onClick={() => void writeBack()}>写回工作项</Button>}
          {(flight ?? latest) && <HostLink href={taskLink((flight ?? latest)!.id, { roundId: (flight ?? latest)?.round_id })}>在 PPAP 网页打开本次审核</HostLink>}
          <Dropdown
            trigger="click"
            clickToHide
            position="bottomRight"
            render={
              <Dropdown.Menu>
                {primary !== 'start' && canStart && <Dropdown.Item disabled={Boolean(busy)} onClick={() => void start()}>{startLabel}</Dropdown.Item>}
                {primary !== 'write' && canWrite && <Dropdown.Item disabled={Boolean(busy)} onClick={() => void writeBack()}>写回工作项</Dropdown.Item>}
                {/* Writing back again is safe: the comment is not repeated, and the conclusion field is brought up to date. */}
                {writable && written === true && <Dropdown.Item disabled={Boolean(busy)} onClick={() => void writeBack()}>重新写回</Dropdown.Item>}
                {ngCount > 0 && <Dropdown.Item onClick={() => void copyList()}>复制整改清单</Dropdown.Item>}
                <Dropdown.Item onClick={() => setGuide(true)}>使用说明</Dropdown.Item>
                <Dropdown.Divider />
                <Dropdown.Title>以 {user} 的 PPAP 身份使用</Dropdown.Title>
                <Dropdown.Item onClick={onDisconnect}>断开连接</Dropdown.Item>
              </Dropdown.Menu>
            }
          >
            <Button theme="borderless" type="tertiary" icon={<IconMore />} aria-label="更多操作" />
          </Dropdown>
        </div>
      </header>
      <Guide visible={guide} onClose={() => setGuide(false)} />
      {busy && <p className="flow tone-info" role="status"><Spin size="small" /><span>{busy}</span></p>}
      {notice && <Banner type="warning" fullMode={false} description={notice} onClose={() => setNotice('')} />}
      {flow && !busy && currentPanel !== 'history' && (
        <p className={`flow tone-${flow.tone}`} role="status">
          {flow.spin ? <Spin size="small" /> : <span className="dot" aria-hidden="true" />}
          <span>
            {flow.text}
            {flow.action && <Button theme="borderless" size="small" onClick={flow.action.run}>{flow.action.label}</Button>}
          </span>
        </p>
      )}
      <Modal
        title="人工放行"
        visible={releasing}
        okText="确认放行"
        okButtonProps={{ type: 'warning', disabled: !reason.trim() }}
        confirmLoading={Boolean(busy)}
        onOk={() => void release()}
        onCancel={() => setReleasing(false)}
      >
        <Space vertical align="start" spacing="tight" style={{ width: '100%' }}>
          <Text>{total === 'PASS' ? '复核人对这次“符合”的结论有异议。' : `这次审核的结论是“${verdictLabel[total]}”，放行后结论不会改为“符合”。`}放行后流程进入下一步，放行人和理由会写入工作项评论。</Text>
          <Text strong>放行理由</Text>
          <TextArea aria-label="放行理由" value={reason} maxLength={500} autosize={{ minRows: 2, maxRows: 6 }} onChange={setReason} placeholder="例如：客户已书面接受该偏差" />
        </Space>
      </Modal>
      {latest?.round_id && !initial?.clauseId && <WritebackReceipt key={latest.round_id} roundId={latest.round_id} readAfter={readback?.round === latest.round_id ? readback.attempt : 0} />}
      <nav className="workspace-views" aria-label="工作项审核视图">
        {([['attention','待处理'],['materials','资料'],['history','轮次']] as const).map(([id,label]) => <button type="button" key={id}
          aria-pressed={currentPanel === id} onClick={() => { setReviewFile(null); switchPanel(id); }}>{label}</button>)}
      </nav>
      {currentPanel === 'confirm' && !confirmable && <Text>当前任务没有可由你确认的送审范围。</Text>}
      {currentPanel === 'confirm' && flight && confirmable && <Confirm key={flight.id + ':' + flight.input_revision + ':' + flight.confirmation_basis_digest}
        task={flight} rules={data.rules} customers={data.customers} space={item.project_key} revise={revise} refresh={refresh}
        verifyMaterials={verifyMaterials} onReselect={() => {
          const prior = new Map(flight.files.map(row => [data.sources[row.file.id], row.selection]));
          setPicked(new Set(data.attachments.filter(file => {
            const selection = prior.get(file.uid);
            return selection === undefined || selection === 'selected';
          }).map(file => file.uid)));
          setReselectTask(flight.id);
          switchPanel('materials');
        }} />}

      {report && latest ? (
        <article className="report-view" aria-label="审核报告">
          <div className="report-head">
            <Button size="small" theme="borderless" onClick={() => setReportId(null)}>返回</Button>
            <Text strong ellipsis={{ showTooltip: true }}>{report.audit!.report.artifact!.filename}</Text>
            <Button size="small" icon={<IconDownload />} onClick={() => void download(report)}>下载</Button>
          </div>
          <PdfView key={report.file.id} name={report.audit!.report.artifact!.filename} load={() => bytes(reportPath(latest, report))} />
        </article>
      ) : currentPanel === 'attention' ? latest
        ? <ReviewPane key={latest.round_id!} task={latest} reviewDrafts={reviewDrafts} fileFilter={reviewFile?.round === latest.round_id ? reviewFile?.file : undefined} facts={data.facts} stale={changed === true} initial={initial} onExpand={onExpand} onChanged={refresh} />
        : <Text type="tertiary">还没有已完成的审核结果。</Text>
        : currentPanel === 'materials' ? <>
          {activeRound && <nav className="workspace-views" aria-label="资料和进度">
            <button type="button" aria-pressed={!showLiveAttachments} onClick={() => setLiveAttachmentsFor(undefined)}>本轮进度</button>
            <button type="button" aria-pressed={showLiveAttachments} onClick={() => setLiveAttachmentsFor(activeRound.id)}>当前附件</button>
          </nav>}
          {showLiveAttachments ? docsSection : frozen ? <RoundProgress key={frozen.round_id} task={frozen} />
            : <p role="status">暂未读到这次审核的冻结资料，不使用工作项附件代替。</p>}
        </> : currentPanel === 'history' ? <RoundHistory item={item} reviewDrafts={reviewDrafts} onExpand={onExpand} /> : null}
    </div>
  );
}

type Tone = 'pass' | 'ng' | 'warning' | 'info' | 'neutral';

// Progress is a projection of the accepted task, not a join against the mutable host attachment list.
function RoundProgress({ task }: { task: Task }) {
  const [offset, setOffset] = useState(0);
  const size = 12;
  const scope = task.confirmation_scope;
  const frozenIds = scope && new Set([...scope.target_file_version_ids, ...scope.reference_file_version_ids]);
  const rows = task.files.filter(row => frozenIds ? frozenIds.has(row.file.id) : row.selection === 'selected');
  const first = Math.min(offset, Math.max(0, Math.floor((rows.length - 1) / size) * size));
  const page = rows.slice(first, first + size);
  return <section className="section" aria-labelledby="frozen-progress">
    <div className="section-head"><h3 id="frozen-progress">本轮冻结资料</h3><Text type="tertiary" size="small">{task.number}</Text></div>
    {!rows.length ? <Text type="tertiary">暂未读到本轮冻结范围，不使用工作项当前附件代替。</Text>
      : frozenIds && rows.length < frozenIds.size && <Text type="tertiary">未读到本轮全部冻结资料，未使用当前附件补齐。</Text>}
    <ul className="review-rows">{page.map(row => {
      const name = row.file.original_filename;
      const audit = row.audit?.round_id === task.round_id && row.audit?.file_version_id === row.file.id ? row.audit : null;
      const conclusion = audit?.confirmed_conclusion ?? audit?.conclusion;
      return <li className="frozen-progress-row" key={row.file.id}>
        <Text strong>{name}</Text>
        {scope?.reference_file_version_ids.includes(row.file.id) || row.reference_only || row.match?.state === 'reference'
          ? <Text type="tertiary">比对资料，不单独审核</Text>
          : !audit ? <Text type="tertiary">暂未取得文件进度</Text>
            : <Space wrap>
              <Tag size="small" type="light" color={audit.execution === 'completed' && conclusion ? bucketColor(conclusion) : undefined}>
                {audit.execution === 'completed' && conclusion ? conclusionLabel[conclusion] : executionLabel[audit.execution]}
              </Tag>
              {audit.progress.total > 0 && <div className="progress">
                <Progress percent={Math.round(100 * audit.progress.completed / audit.progress.total)} aria-label={`${name} 的审核进度`} />
                <Text type="tertiary" size="small">{audit.progress.completed} / {audit.progress.total} 项</Text>
              </div>}
            </Space>}
      </li>;
    })}</ul>
    <PageButtons offset={first} count={page.length} more={first + size < rows.length}
      previous={() => setOffset(Math.max(0, first - size))} next={() => setOffset(first + size)}>冻结资料分页</PageButtons>
  </section>;
}

// The documents ---------------------------------------------------------

type DocTableProps = { docs: Doc[]; fields: Record<string, string>; typeNames: Record<string, string> | null; flight: Task | null; revise: Revise; selectable: boolean; busy: boolean; picked: Set<string>; onPick: (next: Set<string>) => void; onIssues: (row: TaskFile) => void; onReport: (row: TaskFile) => void; onDownload: (row: TaskFile) => void; onRegenerate: (row: TaskFile) => void; onRefresh: () => void };

function DocTable(props: DocTableProps) {
  const { docs, fields, typeNames, selectable, picked } = props;
  if (!docs.length)
    return (
      <Empty title="这个工作项还没有资料" description="在工作项的资料附件字段添加文件，回来后刷新。">
        <Space>
          <Button theme="borderless" onClick={props.onRefresh}>刷新</Button>
        </Space>
      </Empty>
    );
  const columns = [
    {
      title: '资料',
      dataIndex: 'name',
      render: (_: unknown, doc: Doc) => (
        <div className="doc-name">
          <Text ellipsis={{ showTooltip: true }}>{doc.attachment.name}</Text>
          <Text type="tertiary" size="small">{[doc.type && documentTypeName(typeNames, doc.type), fields[doc.attachment.field_key], doc.attachment.size].filter(Boolean).join(' · ')}</Text>
        </div>
      ),
    },
    { title: '审核结果', dataIndex: 'state', width: '42%', render: (_: unknown, doc: Doc) =>
        doc.state === 'confirm' && props.flight?.creator.mine ? <ConfirmRow task={props.flight} row={doc.row!} revise={props.revise} disabled={props.busy} /> : <DocStatus doc={doc} onIssues={props.onIssues} onReport={props.onReport} onDownload={props.onDownload} onRegenerate={props.onRegenerate} /> },
  ];
  return (
    <Table
      size="small"
      pagination={false}
      rowKey={(doc?: Doc) => doc!.attachment.uid}
      columns={columns}
      dataSource={docs}
      // Choosing the package is the only time a row is picked; otherwise there is nothing to tick.
      rowSelection={
        selectable
          ? {
              selectedRowKeys: docs.filter(doc => picked.has(doc.attachment.uid)).map(doc => doc.attachment.uid),
              getCheckboxProps: (doc: Doc) => ({ disabled: doc.state === 'unsupported' }),
              onChange: keys => props.onPick(new Set((keys || []).map(String))),
            }
          : undefined
      }
    />
  );
}

function DocStatus({ doc, onIssues, onReport, onDownload, onRegenerate }: { doc: Doc; onIssues: (row: TaskFile) => void; onReport: (row: TaskFile) => void; onDownload: (row: TaskFile) => void; onRegenerate: (row: TaskFile) => void }) {
  const row = doc.row;
  const audit = row?.audit;
  switch (doc.state) {
    case 'unsupported':
      return <Text type="tertiary">不是可审核的格式（Excel、Word、PDF）</Text>;
    case 'new':
      return <Text type="tertiary">未审核</Text>;
    case 'added':
      return <Tag color="orange" type="light">上次审核后新增，尚未审核</Tag>;
    case 'matching':
      return <Text type="tertiary"><Spin size="small" /> 正在识别类型和规则…</Text>;
    case 'confirm':
      return <Text type="tertiary">待发起人确认</Text>;
    case 'running':
      return <Text type="tertiary">见本轮进度</Text>;
    case 'failed':
      return <Tag color="orange" type="light">审核异常</Tag>;
    case 'reference':
    case 'no_rule':
    case 'unavailable':
    case 'unread':
    case 'removed':
      return <Unaudited state={doc.state} reason={row?.removal_reason} />;
    case 'done': {
      // 待审核 clauses are named once, beside the conclusion; 待处理 counts the rest that need a person.
      const waiting = pendingNote(audit!);
      const open = openCount(audit!);
      const conclusion = audit!.confirmed_conclusion ?? audit!.conclusion;
      return (
        <Space wrap>
          <Tag color={bucketColor(conclusion)} type="light">{conclusion ? conclusionLabel[conclusion] : noConclusionLabel}</Tag>
          {waiting && <Text>{waiting}</Text>}
          {open > 0 && <Button size="small" theme="borderless" onClick={() => onIssues(row!)}>{open} 项待处理</Button>}
          {reportReady(row!) && (
            <span className="row-actions">
              <Tooltip content="查看报告">
                <Button size="small" theme="borderless" type="tertiary" icon={<IconEyeOpened />} aria-label={`查看 ${doc.attachment.name} 的审核报告`} onClick={() => onReport(row!)} />
              </Tooltip>
              <Tooltip content="下载报告">
                <Button size="small" theme="borderless" type="tertiary" icon={<IconDownload />} aria-label={`下载 ${doc.attachment.name} 的审核报告`} onClick={() => onDownload(row!)} />
              </Tooltip>
            </span>
          )}
          {audit!.report.state === 'pending' || audit!.report.state === 'generating' ? <Text type="tertiary" size="small">报告生成中…</Text> : null}
          {audit!.report.state === 'failed' && (audit!.report.regenerate_allowed && audit!.report.report_id ? <Text link onClick={() => onRegenerate(row!)}>报告生成失败，重新生成</Text> : <Text type="tertiary" size="small">报告生成失败</Text>)}
        </Space>
      );
    }
  }
}

function Unaudited({ state, reason }: { state: string; reason?: string | null }) {
  if (state === 'removed') return <Text type="tertiary">{reason ? `不审核：${reason}` : '不审核'}</Text>;
  if (state === 'unavailable')
    return (
      <Space wrap>
        <Tag color="orange" type="light">暂不能审核</Tag>
        <Text type="tertiary" size="small">这类文件还没有可用的检查程序</Text>
      </Space>
    );
  return <Text type="tertiary">{state === 'reference' ? '作为参考资料，未单独审核' : state === 'unread' ? '识别失败，未审核' : '无适配规则，未审核'}</Text>;
}

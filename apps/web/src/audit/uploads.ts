import {useRef, useState} from 'react'
import type {components} from '../generated/openapi'
import {selectionIssue, suffixOf} from './upload-formats.ts'
import {localFileDigest} from '../api.ts'

type Receipt = components['schemas']['AuditUploadItem']
type FileVersion = components['schemas']['FileVersion']
export type UploadInput = {kind: 'local'; file: File | Pick<File, 'name' | 'size' | 'type'>; sha256?: string; destination?: {token: string; name: string}} | {kind: 'feishu'; file: components['schemas']['DriveFile']}
export type UploadAdapter = {upload: (input: UploadInput, requestId: string) => Promise<Receipt>; readUpload: (requestId: string, recover?: UploadInput) => Promise<Receipt>}
export type UploadRow = {id: string; input: UploadInput; receipt: Receipt; removed: boolean; busy: boolean; inputIssue?: string; failureStage?: components['schemas']['AuditPreparedUpload']['failure_stage']}
export const uploadName = (input: UploadInput) => input.file.name
export const canRetryUpload = (row: UploadRow) => !row.removed && !row.busy && (row.input.kind === 'feishu' || row.input.file instanceof File) && row.receipt.state === 'failed' && row.receipt.retry_allowed
export const canResumeUpload = (row: UploadRow) => !row.removed && !row.busy && (row.input.kind === 'feishu' || row.input.file instanceof File) && row.receipt.state === 'uploading' && row.receipt.resume_allowed === true

/** A file already in the task or the queue, known by its content. */
export type ContentOwner = {id?: string; sha256?: string | null; name: string}
/** A file not added because one with exactly the same content already is; the same content is audited once. */
export type SkippedUpload = {id: string; name: string; twin: string}

/** The name of another file with exactly this content, if any. Names and sizes do not decide it. */
export function contentTwin(sha256: string | null | undefined, owners: ContentOwner[], self?: string): string | undefined {
  return sha256 ? owners.find(owner => owner.sha256 === sha256 && (!self || owner.id !== self))?.name : undefined
}

export function originalUploadFile(original: Pick<File, 'name' | 'type'>, bytes: File): File {
  return new File([bytes], original.name, {type: original.type, lastModified: bytes.lastModified})
}

/** Receipts belong to a request and draft, never to a filename or whichever page is active. */
export function useUploads(adapter: UploadAdapter, onReady: (file: FileVersion, removed: boolean) => void, beforeWrite?: (rows: UploadRow[]) => Promise<void>, existing?: () => ContentOwner[], accept = '') {
  const current = useRef(new Map<string, UploadRow>())
  const epoch = useRef(0)
  const [rows, setRows] = useState<UploadRow[]>([])
  const [skipped, setSkipped] = useState<SkippedUpload[]>([])
  function save(row: UploadRow) {current.current.set(row.id, row); setRows([...current.current.values()])}
  function owners(except: string): ContentOwner[] {
    // A transfer whose result is unknown or failed is waiting to be recovered (for instance from the same file in Feishu);
    // the file that recovers it is not a second copy of it.
    const queued = [...current.current.values()].filter(row => row.id !== except && !row.removed && !['unknown', 'failed'].includes(row.receipt.state))
    return [...existing?.() ?? [], ...queued.map(row => ({id: row.receipt.file?.id, sha256: row.input.kind === 'local' ? row.input.sha256 : row.receipt.file?.sha256, name: uploadName(row.input)}))]
  }
  function skip(row: UploadRow, twin: string) {
    save({...row, removed: true, busy: false, failureStage: 'duplicate', receipt: {...row.receipt, reason: '重复内容，仅保留一份'}})
    setSkipped(list => [...list, {id: row.id, name: uploadName(row.input), twin}])
  }
  async function send(rows: UploadRow[]) {
    const started = epoch.current
    try {
      for (let index = 0; index < rows.length; index++) {
        const row = rows[index]
        if (row.input.kind !== 'local' || !(row.input.file instanceof File)) continue
        let sha256: string
        try {sha256 = await localFileDigest(row.input.file)}
        catch {
          if (started !== epoch.current) return
          const latest = current.current.get(row.id)
          if (latest) save({...latest, busy: false, failureStage: row.input.sha256 ? 'receipt' : 'selection', inputIssue: row.input.sha256 ? '本地原件暂不可读取，请重新选择当时的原件。' : undefined, receipt: {...latest.receipt,
            state: row.input.sha256 ? 'unknown' : 'failed', retry_allowed: false, resume_allowed: false,
            reason: row.input.sha256 ? '未能读取本地原件，本次未继续传输。请查看原请求，不要新建上传。' : '本地原件无法读取，未开始上传。请排除此文件后重新选择。',
          }})
          rows.splice(index--, 1); continue
        }
        if (started !== epoch.current) return
        const latest = current.current.get(row.id)
        // Checked before anything is sent: the same content is neither uploaded nor audited twice.
        const twin = row.input.sha256 ? undefined : contentTwin(sha256, owners(row.id))
        if (latest && twin) {skip({...latest, input: {...row.input, sha256}}, twin); rows.splice(index--, 1); continue}
        if (latest) {rows[index] = {...latest, input: {...row.input, sha256}}; save(rows[index])}
      }
      if (started !== epoch.current) return
      if (!rows.length) return
      await beforeWrite?.([...current.current.values()].filter(row => row.input.kind === 'feishu' || row.input.sha256 || row.failureStage === 'selection'))
      if (started !== epoch.current) return
      for (const row of rows) {
        const latest = current.current.get(row.id)
        if (!latest) continue
        if (!latest.removed) void execute(latest, false)
        else save({...latest, busy: false, receipt: {...latest.receipt, state: 'unknown', reason: '已在传输前排除，未启动新传输。'}})
      }
    } catch {
      if (started === epoch.current) for (const row of rows) {
        const latest = current.current.get(row.id)
        if (latest) save({...latest, busy: false, receipt: {...latest.receipt, state: 'unknown', retry_allowed: false, reason: '上传准备尚未确认保存，本批没有启动新传输。请先读取准备记录。'}})
      }
    }
  }
  async function execute(row: UploadRow, readOnly: boolean, recover = false) {
    const started = epoch.current
    try {
      const result = await (readOnly ? adapter.readUpload(row.receipt.request_id, recover && !row.removed ? row.input : undefined) : adapter.upload(row.input, row.receipt.request_id))
      if (started !== epoch.current) return
      const latest = current.current.get(row.id)
      if (!latest || latest.receipt.request_id !== row.receipt.request_id) return
      if (result.request_id !== row.receipt.request_id || result.state === 'ready' && !result.file?.id) throw new Error('upload_identity_mismatch')
      if (recover && !latest.removed && canResumeUpload({...latest, busy: false, receipt: result})) {
        await execute({...latest, receipt: result}, false)
        return
      }
      const receipt: Receipt = result.state === 'ready' && result.file?.byte_size === 0
        ? {...result, file: null, state: 'failed', reason: '收到 0 字节，请重新获取原件或排除。', retry_allowed: true}
        : {...result, retry_allowed: result.state === 'failed' && result.retry_allowed}
      // A Drive file's content is known once imported; a copy of a file already added stays out.
      const twin = !latest.removed && receipt.state === 'ready' && receipt.file ? contentTwin(receipt.file.sha256, owners(latest.id), receipt.file.id) : undefined
      if (twin) {skip({...latest, receipt}, twin); return}
      save({...latest, receipt, busy: false, failureStage: receipt.state === 'failed' ? 'transfer' : receipt.state === 'unknown' ? 'receipt' : undefined})
      if (!latest.removed && receipt.state === 'ready' && receipt.file) onReady(receipt.file, latest.removed)
    } catch {
      if (started !== epoch.current) return
      const latest = current.current.get(row.id)
      if (latest?.receipt.request_id === row.receipt.request_id) save({...latest, busy: false, failureStage: 'receipt', receipt: {...latest.receipt, state: 'unknown', retry_allowed: false, reason: '未取得明确传输结果，文件可能已接收。请先读取同一请求，不要重新上传。'}})
    }
  }
  function add(inputs: UploadInput[]) {
    const added: UploadRow[] = []
    for (const input of inputs) {
      const id = crypto.randomUUID()
      const same = input.kind === 'feishu' ? [...current.current.values()].find(row => !row.removed && row.input.kind === 'feishu' && row.input.file.token === input.file.token) : undefined
      if (same) {setSkipped(list => [...list, {id, name: uploadName(input), twin: uploadName(same.input)}]); continue}
      const row: UploadRow = {id, input, removed: false, busy: true, receipt: {request_id: crypto.randomUUID(), state: 'uploading', file: null, reason: null, retry_allowed: false}}
      const issue = selectionIssue(input, accept)
      if (issue) save({...row, busy: false, failureStage: 'selection', receipt: {...row.receipt, state: 'failed', reason: issue}})
      else {save(row); added.push(row)}
    }
    if (added.length) void send(added)
  }
  function retry(id: string) {
    const row = current.current.get(id)
    if (!row || !canRetryUpload(row)) return
    save({...row, removed: true})
    const next: UploadRow = {...row, failureStage: undefined, id: crypto.randomUUID(), busy: true, receipt: {...row.receipt, request_id: crypto.randomUUID(), file: null, state: 'uploading', reason: null, retry_allowed: false}}
    save(next); void send([next])
  }
  function read(id: string, recover = false) {
    const row = current.current.get(id)
    if (!row || row.busy || row.failureStage === 'selection' || row.failureStage === 'duplicate' || !['uploading', 'unknown'].includes(row.receipt.state)) return
    const next = {...row, busy: true}
    save(next); void execute(next, true, recover)
  }
  function resume(id: string) {
    const row = current.current.get(id)
    if (!row || !canResumeUpload(row)) return
    const next = {...row, busy: true, receipt: {...row.receipt, resume_allowed: false}}
    save(next); void send([next])
  }
  async function attach(id: string, file: File) {
    const row = current.current.get(id), started = epoch.current
    if (!row || row.input.kind !== 'local' || row.busy || row.removed) return
    const suffix = suffixOf(row.input.file.name)
    if (!suffix || suffixOf(file.name) !== suffix || !accept.split(',').includes(suffix)) {save({...row, inputIssue: '格式不符。请重新选择与原件同格式的文件，未启动传输。'}); return}
    if (!row.input.sha256 || file.size !== row.input.file.size) {save({...row, inputIssue: '所选文件与当时原件内容不同，未替换或上传。请重新选择原件。'}); return}
    const checking = {...row, busy: true, inputIssue: undefined}
    save(checking)
    try {
      const digest = await localFileDigest(file)
      if (started !== epoch.current || current.current.get(id) !== checking) return
      if (digest !== row.input.sha256) {save({...row, inputIssue: '所选文件与当时原件内容不同，未替换或上传。请重新选择原件。'}); return}
      save({...row, input: {...row.input, file: originalUploadFile(row.input.file, file)}, inputIssue: undefined})
    } catch {
      if (started === epoch.current && current.current.get(id) === checking) save({...row, inputIssue: '原件暂不可读取，请重新选择。'})
    } finally {
      const latest = current.current.get(id)
      if (started === epoch.current && latest?.removed && latest.busy && latest.input === checking.input) save({...latest, busy: false})
    }
  }
  function remove(id: string) {const row = current.current.get(id); if (row) save({...row, removed: true})}
  function dismiss(id: string) {setSkipped(list => list.filter(row => row.id !== id))}
  function reset() {epoch.current += 1; current.current.clear(); setRows([]); setSkipped([])}
  function snapshot() {return [...current.current.values()].map(row => row.busy ? {...row, busy: false, receipt: {...row.receipt, state: 'unknown' as const, retry_allowed: false, reason: '页面切换时尚未取得结果，请查看原传输请求。'}} : row)}
  function restore(saved: UploadRow[]) {reset(); for (const row of saved) current.current.set(row.id, row); setRows([...current.current.values()])}
  return {rows, skipped, add, retry, read, resume, attach, remove, dismiss, reset, snapshot, restore}
}

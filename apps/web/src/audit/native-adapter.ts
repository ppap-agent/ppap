import {apiUrl, readLocalUpload, request, uploadLocalVersion, withResponseTrace, type FeishuFileImportRequest} from '../api.ts'
import {nativeTaskEvents} from './task-events.ts'
import type {components, operations} from '../generated/openapi.ts'
import type {PrecheckRead, PrecheckTarget} from './precheck'
import type {AuditIntakeAdapter, AuditTask, AuditTaskFile} from './intake.tsx'
import type {AuditReviewAdapter} from './review-editor'
import type {AuditDisplayAdapter} from './display-info-editor'
import type {AuditReportAdapter, AuditReportReference} from './report-contract'
import {isPackageReference} from './result-projection.ts'
import type {AuditSupportAdapter} from './support'
import type {UploadAdapter} from './uploads'
import type {AuditArchiveAdapter} from './archive-contract'
import type {AuditUsageAdapter} from './usage-contract'
import type {AuditSharingAdapter} from './sharing-contract'
import {currentRules, ruleTemplateKey} from './rule-templates.ts'
import {photoScope} from './customer-register.ts'

export const nativeSharingAdapter: AuditSharingAdapter = {
  listTargets: (query, kind, pageToken) => readWithDeadline(signal => request(`/audit-share-targets?${new URLSearchParams({query, kind, ...(pageToken ? {page_token: pageToken} : {})})}`, 'GET', undefined, signal), '读取组织目录超时，请重新读取目标。'),
  async send(input) {
    try {return await request('/audit-report-shares', 'POST', input)}
    catch (failure) {
      const error = failure as {status?: number; code?: string}
      if (![400, 401, 403, 409, 422].includes(error.status || 0) || error.code === 'share_request_pending') throw failure
      const reason = error.code === 'share_file_too_large' ? '文件超过飞书消息的 30 MB 上限，请选择链接方式。' : error.code === 'share_target_unverified' ? '接收对象的组织或可用状态尚未核实，请重新选择。' : '分享未被接收，请核对登录、报告及接收范围。'
      return {request: input, receipt: {request_id: input.request_id, state: 'rejected', reason}, deliveries: input.targets.map(target => ({target: {...target, display_name: target.id, organization_id: input.organization_id, eligibility: 'unknown', reason}, attempt_id: input.request_id, state: 'failed', reason, retry_allowed: false}))}
    }
  },
  read: input => request(`/audit-report-shares/${encodeURIComponent(input.request_id)}?${new URLSearchParams({attempts: JSON.stringify(input.attempts)})}`),
  retryFailed: (requestId, target, attemptId) => request(`/audit-report-shares/${encodeURIComponent(requestId)}/retries`, 'POST', {target, attempt_id: attemptId}),
}

export function sharedReportAdapter(requestId: string): AuditReportAdapter {
  return {readPdf: (reference, artifact) => readFrozenBlob(`/audit-report-shares/${encodeURIComponent(requestId)}/pdf?${new URLSearchParams({report_id: reference.report_id, artifact_id: artifact.artifact_id})}`, artifact, '报告')}
}

export function readSharedArchive(requestId: string, artifact: components['schemas']['AuditReportArtifact']) {
  if (artifact.content_type !== 'application/zip') return Promise.reject(new Error('ZIP 产物不匹配。'))
  return readFrozenBlob(`/audit-report-shares/${encodeURIComponent(requestId)}/zip?${new URLSearchParams({artifact_id: artifact.artifact_id})}`, artifact, '报告 ZIP')
}

export const nativeUsageAdapter: AuditUsageAdapter = {
  readUsage: query => request(`/audit-usage?${new URLSearchParams(Object.entries(query).map(([key, value]) => [key, String(value)]))}`),
  async exportUsage(query) {
    const response = await fetch(`${apiUrl}/audit-usage/export?${new URLSearchParams({range: query.range, search: query.search, settlement: query.settlement})}`, {method: 'GET', credentials: 'include'})
    if (!response.ok) {
      if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('ppap-session-expired'))
      throw withResponseTrace(Object.assign(new Error('用量明细导出失败，请重试。'), {status: response.status}), response)
    }
    return response.blob()
  },
}

async function readWithDeadline<T>(read: (signal: AbortSignal) => Promise<T>, message: string): Promise<T> {
  const controller = new AbortController()
  const timeout = Object.assign(new Error(message), {name: 'TimeoutError'})
  let timer: ReturnType<typeof setTimeout> | undefined
  const expired = new Promise<never>((_resolve, reject) => {timer = setTimeout(() => {controller.abort(); reject(timeout)}, 45_000)})
  try {
    return await Promise.race([read(controller.signal), expired])
  } catch (error) {
    if (controller.signal.aborted) throw timeout
    throw error
  } finally {
    clearTimeout(timer)
  }
}

const readArchive = <T>(path: string) => readWithDeadline(signal => request<T>(path, 'GET', undefined, signal), '读取审核文件超时，请重新读取。')

export const nativeArchiveAdapter: AuditArchiveAdapter = {
  listDocuments(query) {
    const params = new URLSearchParams()
    for (const [key, value] of Object.entries(query)) if (value !== null) params.set(key, String(value))
    return readArchive(`/audit-archive?${params}`)
  },
  listHistory: documentId => readArchive(`/audit-archive/${encodeURIComponent(documentId)}/history`),
  readHistory(documentId, reference) {
    const params = new URLSearchParams()
    for (const [key, value] of Object.entries(reference)) if (value !== null) params.set(key, String(value))
    return readArchive(`/audit-archive/${encodeURIComponent(documentId)}/history/result?${params}`)
  },
}

const nativeUploads: UploadAdapter = {
  async upload(input, requestId) {
    if (input.kind === 'local') {
      if (!(input.file instanceof File)) throw new Error('请重新选择当时的原件，再查看原请求。')
      const receipt = await uploadLocalVersion(input.file, requestId, undefined, input.destination?.token)
      if (!input.destination || receipt.state !== 'uploading' || receipt.file?.status !== 'ready' || !receipt.resume_allowed) return receipt
      try {return await request(`/file-uploads/${encodeURIComponent(requestId)}/feishu`, 'POST', undefined, AbortSignal.timeout(300000))}
      catch {
        try {return await readLocalUpload(requestId)}
        catch {return {...receipt, state: 'unknown', resume_allowed: false, reason: '未确认飞书上传结果，请查看原请求，不要重新上传。'}}
      }
    }
    try {
      await request<components['schemas']['FileVersion'], FeishuFileImportRequest>('/integrations/feishu/files/import', 'POST', {request_id: requestId, file_token: input.file.token, doc_type: input.file.type}, AbortSignal.timeout(300000))
    } catch (failure) {
      const error = failure as {status?: number; code?: string; message?: string}
      if (error.code === 'empty_response') return readLocalUpload(requestId)
      if ([400, 401, 403, 404, 409, 413, 415, 422].includes(error.status || 0)) return {request_id: requestId, state: 'failed', file: null, reason: error.code === 'feishu_user_token_missing' ? '需要重新登录并授权飞书文件访问，也可以使用本地上传。' : error.message || '飞书文件未接收，请核对原文件。', retry_allowed: false}
    }
    try {return await readLocalUpload(requestId)}
    catch {return {request_id: requestId, state: 'unknown', file: null, reason: '未读到飞书导入结果，请查看原请求，不要再次添加文件。', retry_allowed: false}}
  },
  async readUpload(requestId, recover) {
    const receipt = await readLocalUpload(requestId)
    if (recover?.kind !== 'local' || !recover.sha256 || !receipt.file || !receipt.resume_allowed || receipt.state !== 'uploading') return receipt
    const version = receipt.file
    if (version.byte_size !== recover.file.size || version.sha256 && version.sha256 !== recover.sha256) throw new Error('upload_identity_mismatch')
    // The original PUT may have committed the bytes before the process stopped.
    if (version.status === 'staging') {
      try {
        await request(`/files/${encodeURIComponent(version.file_id)}/versions/${encodeURIComponent(requestId)}/finalize`, 'POST', {sha256: recover.sha256}, AbortSignal.timeout(60000))
      } catch (error) {
        if ((error as {code?: string}).code === 'missing_object') return receipt
        return readLocalUpload(requestId)
      }
    }
    const next = version.status === 'staging' ? await readLocalUpload(requestId) : receipt
    if (!recover.destination || !next.resume_allowed || next.state !== 'uploading' || next.file?.status !== 'ready' || next.file.sha256 !== recover.sha256) return next
    try {return await request<components['schemas']['AuditUploadItem']>(`/file-uploads/${encodeURIComponent(requestId)}/feishu`, 'POST', undefined, AbortSignal.timeout(300000))}
    catch {return readLocalUpload(requestId)}
  },
}

async function readFrozenBlob(path: string, expected: Pick<components['schemas']['FileVersion'], 'byte_size' | 'content_type'> & Partial<Pick<components['schemas']['FileVersion'], 'sha256'>>, label = '报告') {
  return readWithDeadline(async signal => {
    const response = await fetch(`${apiUrl}${path}`, {method: 'GET', credentials: 'include', signal})
    if (!response.ok) {
      if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('ppap-session-expired'))
      throw withResponseTrace(new Error(`${label}暂时无法读取，请核对飞书访问权限。`), response)
    }
    const blob = await response.blob()
    const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer())), byte => byte.toString(16).padStart(2, '0')).join('')
    if (blob.size !== expected.byte_size || blob.type !== expected.content_type || response.headers.get('X-Content-SHA256') !== digest || expected.sha256 !== undefined && expected.sha256 !== digest) throw new Error(`${label}内容与所选版本不同，请重新读取。`)
    return blob
  }, `读取${label}超时，请重新读取。`)
}

const nativeCustomerDefaultAdapter = {
  read: () => request<components['schemas']['AuditCustomerDefault']>('/audit-customers/default'),
  save: (customer: NonNullable<components['schemas']['AuditCustomerDefault']['customer_preference']>, revision: number) => request<components['schemas']['AuditCustomerDefault']>('/audit-customers/default', 'PUT', {customer_preference: customer, expected_revision: revision, confirmed: true}),
}

export const readAuditCustomers = () => request<components['schemas']['AuditCustomerCatalog']>('/audit-customers')

export const nativeSupportAdapter: AuditSupportAdapter = {
  read: () => request('/support'),
  async readQr(configVersion) {
    const response = await fetch(`${apiUrl}/support/qr?${new URLSearchParams({config_version: configVersion})}`, {method: 'GET', credentials: 'include'})
    if (!response.ok) {
      if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('ppap-session-expired'))
      throw withResponseTrace(new Error('服务二维码暂时无法读取，请重新读取服务信息。'), response)
    }
    return response.blob()
  },
}

type ValidationJob = components['schemas']['FileValidationJob']
const usageRefusals: Record<string, string> = {
  usage_quota_unavailable: '暂时无法确认飞书开关和额度，本次操作未被接收。请恢复授权后重试。',
  usage_ai_disabled: '飞书AI包开关已关闭，请联系管理员在飞书管理后台启用或联系我们获取免费额度',
  usage_balance_empty: '当前没有可用额度，本次操作未被接收。请联系管理员充值或联系我们获取免费额度。',
}
/** A file's report is read by its file version; the package report by its scope, never a file version. */
const reportScope = (reference: AuditReportReference): Record<string, string> => isPackageReference(reference) ? {scope: 'package'} : {file_version_id: reference.file_version_id}
export const nativeReportAdapter: AuditReportAdapter = {
  requestPackageReport: (taskId, input) => request(`/audit-tasks/${encodeURIComponent(taskId)}/package-report`, 'POST', input),
  async regenerate(reference, requestId) {
    const path = `/audit-tasks/${encodeURIComponent(reference.task_id)}/reports/${encodeURIComponent(reference.report_id)}/regenerations`
    try {return await request(path, 'POST', {request_id: requestId, reference})}
    catch (failure) {
      const error = failure as {status?: number; code?: string}
      if (error.status !== 409 || !['report_recovery_unavailable', 'audit_report_charging_unavailable', ...Object.keys(usageRefusals)].includes(error.code || '')) throw failure
      const reason = usageRefusals[error.code || ''] || (error.code === 'audit_report_charging_unavailable' ? '当前环境尚未开放报告恢复计费，本次未重新生成。' : '这份报告当前不能重新生成，请读取最新状态。')
      return {reference, receipt: {request_id: requestId, state: 'rejected', reason}, report: null}
    }
  },
  async readRegeneration(reference, requestId) {
    const path = `/audit-tasks/${encodeURIComponent(reference.task_id)}/reports/${encodeURIComponent(reference.report_id)}/regenerations/${encodeURIComponent(requestId)}`
    const params = new URLSearchParams({round_id: reference.round_id, ...reportScope(reference), result_attempt: String(reference.result_attempt)})
    const update = await request<components['schemas']['AuditReportUpdate'] | null>(`${path}?${params}`)
    return update ?? {reference, receipt: {request_id: requestId, state: 'pending', reason: '尚未读到原报告恢复请求，请继续读取，不重复生成。'}, report: null}
  },
  async createPackage(reports, requestId) {
    try {return await request('/audit-report-packages', 'POST', {request_id: requestId, reports})}
    catch (failure) {
      const error = failure as {status?: number; code?: string}
      const reasons: Record<string, string> = {report_package_too_large: '所选报告总量过大，请减少本次打包的报告数量。', invalid_report_package: '本次未被接收，请重新核对所选报告。', report_not_ready: '所选报告尚未全部就绪，请刷新报告状态后再打包。'}
      const reason = reasons[error.code || '']
      if (![400, 409].includes(error.status || 0) || !reason) throw failure
      return {package_id: null, reports, receipt: {request_id: requestId, state: 'rejected', reason}, state: 'failed', artifact: null, reason, retry_allowed: false}
    }
  },
  async retryPackage(job, requestId) {
    const rejected = (reason: string) => ({...job, receipt: {request_id: requestId, state: 'rejected' as const, reason}, retry_allowed: false, reason})
    if (!job.package_id || !Number.isSafeInteger(job.attempt) || job.attempt! < 1) return rejected('请先读取失败 ZIP 的当前状态，再重试打包。')
    try {return await request(`/audit-report-packages/${encodeURIComponent(job.receipt.request_id)}/retries`, 'POST', {request_id: requestId, package_id: job.package_id, expected_attempt: job.attempt})}
    catch (failure) {
      const error = failure as {status?: number; code?: string}
      if (error.status !== 409 || !['report_package_recovery_unavailable', 'audit_report_charging_unavailable', ...Object.keys(usageRefusals)].includes(error.code || '')) throw failure
      return rejected(usageRefusals[error.code || ''] || (error.code === 'audit_report_charging_unavailable' ? '当前环境尚未开放 ZIP 恢复计费，本次未重新打包。' : 'ZIP 已有更新，本次未重新打包，请读取最新状态。'))
    }
  },
  async readPackage(requestId) {
    const packageJob = await request<components['schemas']['AuditReportPackage'] | null>(`/audit-report-packages/${encodeURIComponent(requestId)}`)
    if (!packageJob) throw new Error('尚未读到原打包请求，请继续核对。')
    return packageJob
  },
  async readPackageFile(job) {
    if (!job.package_id || !job.artifact) throw new Error('ZIP 尚未就绪。')
    const params = new URLSearchParams({package_id: job.package_id, artifact_id: job.artifact.artifact_id})
    return readWithDeadline(async signal => {
      const response = await fetch(`${apiUrl}/audit-report-packages/${encodeURIComponent(job.receipt.request_id)}/zip?${params}`, {method: 'GET', credentials: 'include', signal})
      if (!response.ok) {
        if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('ppap-session-expired'))
        throw withResponseTrace(new Error('ZIP 暂时无法读取。'), response)
      }
      return response.blob()
    }, '读取 ZIP 超时，请重新下载。')
  },
  async readPdf(reference, artifact) {
    const params = new URLSearchParams({round_id: reference.round_id, ...reportScope(reference), result_attempt: String(reference.result_attempt), artifact_id: artifact.artifact_id})
    return readWithDeadline(async signal => {
      const response = await fetch(`${apiUrl}/audit-tasks/${encodeURIComponent(reference.task_id)}/reports/${encodeURIComponent(reference.report_id)}/pdf?${params}`, {method: 'GET', credentials: 'include', signal})
      if (!response.ok) {
        if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('ppap-session-expired'))
        throw withResponseTrace(new Error('审核报告暂时无法读取。'), response)
      }
      return response.blob()
    }, '读取审核报告超时，请重新读取。')
  },
}
export const nativeReviewAdapter: AuditReviewAdapter = {
  read: id => request(`/rounds/${encodeURIComponent(id)}`),
  save: (id, payload) => request(`/rounds/${encodeURIComponent(id)}/reviews`, 'PUT', payload),
}
/** Every version of one item's human review, newest first (#358). */
export const readReviewHistory = (roundId: string, itemKey: string) =>
  request<components['schemas']['ReviewHistory']>(`/rounds/${encodeURIComponent(roundId)}/reviews/history?${new URLSearchParams({item_key: itemKey})}`).then(body => body.versions)
export const nativeDisplayAdapter: AuditDisplayAdapter = {
  save: command => request(`/audit-tasks/${encodeURIComponent(command.reference.task_id)}/display-info`, 'POST', command),
  async read(command) {
    const receipt = await request<components['schemas']['AuditFileDisplayReceipt'] | null>(`/audit-tasks/${encodeURIComponent(command.reference.task_id)}/display-info/${encodeURIComponent(command.request_id)}`)
    return receipt ?? {request: command, state: 'unknown', info: null, reason: '尚未读到原保存请求的结果，请继续核对。'}
  },
}
const encoded = encodeURIComponent
const taskPath = (id: string) => `/audit-tasks/${encoded(id)}`
function precheckPath(task: PrecheckTarget, {retryAttempt, jobId, report}: PrecheckRead & {report?: boolean}) {
  const query = new URLSearchParams()
  if (task.input_revision != null) query.set('input_revision', String(task.input_revision))
  if (task.confirmation_basis_digest) query.set('confirmation_basis_digest', task.confirmation_basis_digest)
  const path = taskPath(task.id) + '/precheck'
  if (retryAttempt != null) {
    query.set('attempt', String(retryAttempt))
    return `${path}/retry?${query}`
  }
  query.set('progress', 'true')
  if (jobId) query.set('job_id', jobId)
  return `${path}${report ? '/report' : ''}?${query}`
}
const removals = (task: AuditTask) => task.files.filter(row => row.selection === 'removed').map(row => ({file_version_id: row.file.id, removal_reason: row.removal_reason || ''}))
const confirmationRefusals: Record<string, string> = {
  audit_input_count_exceeded: '送审件和比对件的总数超过单轮上限，审核没有开始。请核对送审范围。',
  duplicate_target_name: '同一零件有多份同名文件，审核没有开始。请只保留一份有效文件，移除其余同名文件后重新确认。',
  ...usageRefusals,
  audit_task_charging_unavailable: '当前环境尚未开放本次审核计费，审核没有开始。',
  meego_submit_in_work_item: '这次审核来自飞书项目工作项，审核没有开始。请在工作项里点「提交预审」。',
  task_confirmation_changed: '审核依据已变化，审核没有开始。请刷新审核依据，核对后重新确认。',
  suite_artifact_missing: '所选检查程序缺失，审核没有开始。请先恢复该版本的程序文件，再核对审核依据。',
  task_revision_conflict: '任务文件已在其他页面更新。本次确认未被接收，请核对当前任务。',
  task_not_ready: '文件识别尚未完成。本次确认未被接收，请读取当前任务。',
  repository_checker_not_installed: '本次发布的检查程序尚未就绪，审核没有开始。请联系管理员。',
  rule_candidate_expired: '匹配的规则已有新版本，审核没有开始。请返回上一步重新识别，再核对规则。',
  task_input_locked: '当前任务不能接受本次确认，请核对当前任务。',
  invalid_task_confirmation: '本次确认信息无效，审核没有开始。请核对当前任务。',
  target_required: '没有可进入审核的文件，本次确认未被接收。',
  customer_scope_conflict: '本次文件属于不同客户，审核没有开始。请按客户分开任务后再确认。',
  customer_required: '还没有选定审核客户，审核没有开始。请返回上传页选择审核客户并重新识别。',
}

/** This adapter owns transport only. Task, rules and execution remain server facts. */
/** The file name a Content-Disposition header gives (RFC 5987 ``filename*`` first); empty when none. */
export function dispositionName(response: Response): string {
  const header = response.headers.get('Content-Disposition') || ''
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header)
  if (encoded) {
    try {return decodeURIComponent(encoded[1].trim())} catch {return ''}
  }
  return /filename="([^"]+)"/i.exec(header)?.[1] ?? ''
}

export function createNativeAuditAdapter(options: {customers: {value: string; label: string}[]; personalDriveUpload?: boolean}): AuditIntakeAdapter {
  const validations = new Map<string, string>()
  type Scope = components['schemas']['FileValidationScope']
  const sameScope = (left?: Scope | null, right?: Scope | null) => (!left && !right) || Boolean(left && right && left.customer_preference === right.customer_preference && left.preset_key === right.preset_key)
  const validationKey = (version: string, scope?: Scope | null) => `${version}:${scope ? `${photoScope.customer_preference}:${photoScope.preset_key}` : 'ordinary'}`
  function validation(job: ValidationJob, file: AuditTaskFile, requestId?: string, scope?: Scope | null, restore = false) {
    if (requestId && job.id !== requestId || !job.id || job.source_file_id !== file.file.file_id || job.source_file_version_id !== file.file.id || !restore && !sameScope(job.scope, scope)) throw new Error('文件检查结果不属于这份文件版本、用途或原请求。')
    if (job.scope && (job.scope.customer_preference !== photoScope.customer_preference || job.scope.preset_key !== photoScope.preset_key)) throw new Error('文件检查结果的用途无法核实。')
    validations.set(validationKey(file.file.id, job.scope), job.id)
    const result = job.result
    const purpose = job.scope ? {validation_scope: job.scope} : {}
    if (result && 'state' in result) return {validation_id: job.id, validation: result, ...purpose}
    if (job.status === 'unknown') {
      const message = job.resume_attempt
        ? '文件检查中断，结果尚未确认。恢复时会先核对原请求，无需重新上传。'
        : '文件检查结果尚未确认，请稍后重新读取或联系发起人。'
      return {validation_id: job.id, validation: {state: 'error' as const, reasons: [message], resume_attempt: job.resume_attempt}, ...purpose}
    }
    return {validation_id: job.id, validation: {state: job.status === 'failed' ? 'error' as const : 'checking' as const, reasons: [job.status === 'failed' ? '文件检查失败，请核对原文件。' : '正在检查文件内容…']}, ...purpose}
  }
  return {
    events: nativeTaskEvents,
    precheck: {
      // Only the individual HTTP exchange has a deadline. The job outlives this page.
      read: (task, signal, options) => request(precheckPath(task, options), options.retryAttempt == null ? 'GET' : 'POST', undefined, AbortSignal.any([signal, AbortSignal.timeout(30_000)])),
      async report(task, signal) {
        const response = await fetch(apiUrl + precheckPath(task, {report: true}), {credentials: 'include', signal: AbortSignal.any([signal, AbortSignal.timeout(60_000)])})
        if (response.status === 202) return response.json()
        if (!response.ok || !response.headers.get('Content-Type')?.startsWith('application/pdf')) {
          if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('ppap-session-expired'))
          throw withResponseTrace(Object.assign(new Error('预检报告暂时无法生成。'), {status: response.status}), response)
        }
        const blob = await response.blob()
        if (!blob.size) throw new Error('预检报告为空。')
        return new File([blob], dispositionName(response) || '预检报告.pdf', {type: 'application/pdf'})
      },
    },
    notifications: {
      read: id => request(`${taskPath(id)}/notification`),
      save: (id, enabled, revision) => request(`${taskPath(id)}/notification`, 'PUT', {enabled, expected_revision: revision}),
    },
    customerDefaults: nativeCustomerDefaultAdapter,
    customers: options.customers,
    // The customer register with each customer's type set M and both coverage numerators, computed by the backend.
    coverage: signal => request<components['schemas']['AuditCustomerCatalog']>('/audit-customers', 'GET', undefined, signal),
    drive: {...options.personalDriveUpload ? {rootFolder: () => request<components['schemas']['DriveFile']>('/integrations/feishu/root-folder')} : {}, async list({folderToken, pageToken} = {}) {
      try {return await request(`/integrations/feishu/files?${new URLSearchParams({...folderToken ? {folder_token: folderToken} : {}, ...pageToken ? {page_token: pageToken} : {}})}`)}
      catch (failure) {
        if (failure instanceof Error && 'code' in failure && failure.code === 'feishu_user_token_missing') failure.message = 'authorization_required'
        throw failure
      }
    }},
    autoValidate: true,
    preparation: {
      recognize: (id, revision) => request(`/drafts/${encoded(id)}/recognition?revision=${revision}`, 'POST', {}, AbortSignal.timeout(30000)),
      read: id => request(`/drafts/${encoded(id)}`, 'GET', undefined, AbortSignal.timeout(30000)),
      save: (id, revision, value, taskRevision) => revision === null
        ? request('/drafts', 'POST', {request_id: id, upload_preparation: value}, AbortSignal.timeout(30000))
        : request(`/drafts/${encoded(id)}`, 'PUT', {expected_revision: revision, task_revision: taskRevision, upload_preparation: value}, AbortSignal.timeout(30000)),
      readFile: (fileId, versionId) => request(`/files/${encoded(fileId)}/versions/${encoded(versionId)}`, 'GET', undefined, AbortSignal.timeout(30000)),
    },
    ...nativeUploads,
    async readValidation(file, requestedScope) {
      const scope = requestedScope === undefined ? file.validation_scope : requestedScope
      const key = validationKey(file.file.id, scope)
      const restore = requestedScope === undefined && Boolean(file.validation_id) && !file.validation_scope
      const known = (!file.validation_scope || sameScope(file.validation_scope, scope) ? file.validation_id : undefined) || validations.get(key)
      // Only bound the receipt read. The check continues under its original request.
      const readReceipt = <T>(read: (signal: AbortSignal) => Promise<T>) => readWithDeadline(read, '读取文件检查结果超时，请重新读取。')
      const submit = (id: string, attempt?: number) => readReceipt(signal => request<ValidationJob>('/file-validations', 'POST', {
        request_id: id, source_file_id: file.file.file_id, source_file_version_id: file.file.id, ...(scope ? {scope} : {}), ...(attempt ? {resume_attempt: attempt} : {}),
      }, signal))
      if (known) {
        const resume = file.validation.state === 'error' && file.validation_id === known && sameScope(file.validation_scope, scope) && file.validation.resume_attempt
        const job = await (resume ? submit(known, resume) : readReceipt(signal => request<ValidationJob>(`/file-validations/${encoded(known)}`, 'GET', undefined, signal)))
        return validation(job, file, known, scope, restore && !resume)
      }
      const latest = await readReceipt(signal => request<components['schemas']['LatestFileValidation']>(`/files/${encoded(file.file.file_id)}/versions/${encoded(file.file.id)}/validation`, 'GET', undefined, signal))
      if (latest.validation && sameScope(latest.validation.scope, scope)) return validation(latest.validation, file, undefined, scope)
      const id = crypto.randomUUID()
      // Keep identity before submission, separately for each original and purpose.
      // A missing reply grants readback of that request, never a replacement POST.
      validations.set(key, id)
      try {return validation(await submit(id), file, id, scope)}
      catch (failure) {
        // Preserve readback identity in the prepared file even if this adapter
        // is replaced after a customer-directory refresh or a page reload.
        throw Object.assign(failure instanceof Error ? failure : new Error('文件检查结果尚未核对。'), {validationRequestId: id})
      }
    },
    async ruleChoices(signal) {
      const {rules} = await request<components['schemas']['RulesList']>('/rules?for_audit=true', 'GET', undefined, signal)
      // Recognition accepts only the newest version of a rule; the same template keys the rules page shows,
      // so a person picks a template by the name they already know.
      return currentRules(rules).map(rule => ({id: rule.id, title: rule.title, type: rule.type ?? undefined, template: ruleTemplateKey(rule), customers: rule.customers ?? [], customer_scope: rule.customer_scope}))
    },
    prepareReaudit: roundId => request(`/rounds/${encoded(roundId)}/reaudit-inputs`),
    match: (files, customer, previous, requestId, predecessorId, preparation, addedUploads) => request<AuditTask>('/audit-tasks', 'POST', {
      request_id: requestId,
      customer_preference: customer,
      ...(previous && preparation ? {expected_upload_revision: preparation.revision} : addedUploads?.length ? {added_uploads: addedUploads} : {}),
      ...(previous ? {task_id: previous.id, expected_revision: previous.input_revision ?? 0} : {}),
      ...(!previous && preparation ? {source_draft_id: preparation.id, expected_draft_revision: preparation.revision} : {}),
      ...((previous?.predecessor_id || predecessorId) ? {predecessor_id: previous?.predecessor_id || predecessorId} : {}),
      files: files.map(row => ({file_version_id: row.file.id, validation_id: row.validation_id ?? null, selection: row.selection, removal_reason: row.removal_reason, preferred_rule_version_id: row.preferred_rule_version_id, reference_only: row.reference_only, replacement_of_file_version_id: row.replacement_of_file_version_id})),
    }, AbortSignal.timeout(60000)),
    readRecognition: (id, requestId) => request(`${taskPath(id)}/recognitions/${encoded(requestId)}`),
    readTask: (id, requestId) => readWithDeadline(signal => request<AuditTask>(`${taskPath(id)}${requestId ? `?request_id=${encoded(requestId)}` : ''}`, 'GET', undefined, signal), '读取任务状态超时。'),
    async confirm(task, requestId) {
      if (!task.confirmation_basis_digest) throw new Error('请先读取当前审核依据，再确认审核。')
      try {return await request<AuditTask, operations['audit_tasks_confirm_audit_tasks__task_id__confirm_post']['requestBody']['content']['application/json']>(`${taskPath(task.id)}/confirm`, 'POST', {request_id: requestId, expected_revision: task.input_revision ?? 0, expected_confirmation_basis_digest: task.confirmation_basis_digest})}
      catch (failure) {
        const error = failure as {status?: number; code?: string}
        const reason = error.code && confirmationRefusals[error.code]
        if (!reason || ![400, 409].includes(error.status || 0)) throw failure
        const current = await request<AuditTask>(`${taskPath(task.id)}?request_id=${encoded(requestId)}`)
        if (current.id !== task.id) throw new Error('任务结果不属于原确认请求。')
        if (current.acceptance?.request_id === requestId && current.acceptance.state === 'rejected') return current
        // A transport observation of an explicit refusal, not a persisted server receipt.
        return current.state === 'pending_confirm' && !current.round_id ? {...current, acceptance: {request_id: requestId, state: 'rejected', reason}} : current
      }
    },
    deepMode: (task, deepMode) => request<AuditTask>(`${taskPath(task.id)}/deep-mode`, 'PUT', {deep_mode: deepMode, expected_revision: task.input_revision ?? 0}),
    endTask: task => request<AuditTask>(`${taskPath(task.id)}/end`, 'POST', {expected_revision: task.input_revision ?? 0, expected_upload_revision: task.pending_upload_revision, removals: removals(task), unselected_file_version_ids: task.files.filter(row => row.selection === 'unselected').map(row => row.file.id)}),
    listTasks: ({q, state, offset, signal}) => request(`/audit-tasks?${new URLSearchParams({q, state: state || '', offset: String(offset)})}`, 'GET', undefined, signal),
    authenticate: async () => {await request('/me')},
  }
}

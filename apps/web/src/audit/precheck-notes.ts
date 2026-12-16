import type {components} from '../generated/openapi'
import {sourceMismatches} from './upload-board.ts'

type Precheck = components['schemas']['AuditTaskPrecheck']

/** Admission and the formal conclusions the quick checks leave open are different decisions. */
export function precheckRating(result: Pick<Precheck, 'conclusion' | 'warnings' | 'files' | 'no_target_reason' | 'statuses' | 'unreviewed'>): string {
  if (result.no_target_reason) return `本批无送审文件 · ${result.no_target_reason}${result.conclusion === 'fail' ? ' · 存在阻断项' : ''}`
  if (result.conclusion === 'fail') return '不通过：存在阻断项'
  if (result.conclusion === 'not_run') {
    const failure = result.statuses.find(item => item.scope === 'recognition' && item.code === '未执行')
    if (failure) return `未执行：${failure.note}`
    return result.files.length ? '未执行：识别尚未完成' : '未执行：没有送审文件'
  }
  if (!result.warnings.length) return result.unreviewed ? '可以进入正式审核' : '通过：可以进入正式审核'
  const problems = result.warnings.filter(item => item.scope === 'content').length
  const detail = problems ? `发现预审问题 ${problems} 项` : `含文件提示 ${result.warnings.length} 项`
  return result.unreviewed ? `${detail}，可以进入正式审核` : `有条件通过 · ${detail}：可以进入正式审核`
}

/** A finding about the wrong part already shown by the file's source-mismatch notice is dropped; the typed peer id decides, never the wording. */
export function visiblePrecheckNotes(result: Pick<Precheck, 'blocks' | 'warnings' | 'statuses'>, fileVersionId: string): Precheck['blocks'] {
  const mismatchedPeers = new Set(sourceMismatches(result.statuses, fileVersionId).map(fact => fact.found_file_version_id))
  return [...result.blocks, ...result.warnings].filter(item => item.file_version_id === fileVersionId && !(item.mismatch_file_version_id && mismatchedPeers.has(item.mismatch_file_version_id)))
}

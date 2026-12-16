import assert from 'node:assert/strict'
import test from 'node:test'
import type {components} from '../generated/openapi'
import {precheckRating, visiblePrecheckNotes} from './precheck-notes.ts'

type Precheck = components['schemas']['AuditTaskPrecheck']
type Finding = Precheck['warnings'][number]
type Status = Precheck['statuses'][number]

const finding = (number: string, extra: Partial<Finding> = {}): Finding => ({number, code: 'CP:1', title: '提示', level: 'warn', file_version_id: 'target', filename: 'PFMEA.xlsx', location: '', evidence: '', problem: '问题', action: '整改', responsibility: '供应商', scope: 'content', ...extra}) as Finding
const rating = (extra: Partial<Parameters<typeof precheckRating>[0]> = {}) => precheckRating({conclusion: 'pass', unreviewed: 0, warnings: [], files: [], statuses: [], ...extra})
const mismatch = (peer: string): Status => ({code: 'S07', file_version_id: 'target', filename: 'PFMEA.xlsx', note: '', source_mismatch: {document: 'CP', document_type: 'CP', identity: '零件号', value: 'A', found_value: 'B', found_file_version_id: peer, found_filename: 'CP.xlsx'}}) as Status

test('the rating names the pass, its warnings, the failure and the unrun precheck', () => {
  assert.equal(rating(), '通过：可以进入正式审核')
  assert.equal(rating({warnings: [finding('1'), finding('2', {scope: 'file'})]}), '有条件通过 · 发现预审问题 1 项：可以进入正式审核')
  assert.equal(rating({warnings: [finding('1', {scope: 'file'})]}), '有条件通过 · 含文件提示 1 项：可以进入正式审核')
  assert.equal(rating({conclusion: 'fail'}), '不通过：存在阻断项')
  assert.equal(rating({conclusion: 'not_run'}), '未执行：没有送审文件')
  assert.equal(rating({conclusion: 'not_run', files: [{file_version_id: 'a'} as Precheck['files'][number]]}), '未执行：识别尚未完成')
  assert.equal(rating({conclusion: 'not_run', statuses: [{code: '未执行', scope: 'recognition', note: '识别失败'} as Status]}), '未执行：识别失败')
  assert.equal(rating({no_target_reason: '全部为比对资料'}), '本批无送审文件 · 全部为比对资料')
  assert.equal(rating({conclusion: 'fail', no_target_reason: '全部为比对资料'}), '本批无送审文件 · 全部为比对资料 · 存在阻断项')
})

test('admission never claims unchecked clauses passed', () => {
  for (const warnings of [[], [finding('1')]]) {
    const result = rating({unreviewed: 5, warnings})
    assert.match(result, /可以进入正式审核/)
    assert.doesNotMatch(result, /通过/)
  }
})

test('a wrong-part warning is dropped only when the typed peer id matches the file\'s source mismatch', () => {
  const wrong = finding('1', {mismatch_file_version_id: 'peer', action_kind: 'verify'})
  const base = {blocks: [], statuses: [mismatch('peer')]}
  assert.deepEqual(visiblePrecheckNotes({...base, warnings: [wrong]}, 'target'), [])
  // The same wording with another peer, or no peer id at all, stays visible.
  const other = finding('2', {mismatch_file_version_id: 'elsewhere'}), prose = finding('3', {problem: '关联文件零件号不一致'})
  assert.deepEqual(visiblePrecheckNotes({...base, warnings: [wrong, other, prose]}, 'target').map(item => item.number), ['2', '3'])
})

test('missing-peer, field and scan warnings stay visible beside a source mismatch', () => {
  const warnings = [finding('1', {action_kind: 'supply'}), finding('2', {action_kind: 'complete_field'}), finding('3', {action_kind: 'verify'}), finding('4', {code: 'SCAN', scope: 'file'})]
  assert.deepEqual(visiblePrecheckNotes({blocks: [], warnings, statuses: [mismatch('peer')]}, 'target').map(item => item.number), ['1', '2', '3', '4'])
  assert.deepEqual(visiblePrecheckNotes({blocks: [], warnings, statuses: []}, 'other-file'), [])
})

test('a mismatch of another file does not hide this file\'s warning', () => {
  const warning = finding('1', {mismatch_file_version_id: 'peer'})
  const status = {...mismatch('peer'), file_version_id: 'other-file'}
  assert.deepEqual(visiblePrecheckNotes({blocks: [], warnings: [warning], statuses: [status]}, 'target'), [warning])
})

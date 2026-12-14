import assert from 'node:assert/strict'
import test from 'node:test'
import {acceptedUploads, selectionIssue} from './upload-formats.ts'
import {canResumeUpload, canRetryUpload, originalUploadFile, type UploadRow} from './uploads.ts'

test('reattached bytes keep the original upload name and content type', async () => {
  const original = {name: '原控制计划.xlsx', type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
  const selected = new File(['original bytes'], '改名.bin', {type: 'application/octet-stream'})
  const attached = originalUploadFile(original, selected)
  assert.equal(attached.name, original.name)
  assert.equal(attached.type, original.type)
  assert.equal(attached.size, selected.size)
  assert.deepEqual(await attached.arrayBuffer(), await selected.arrayBuffer())
})

test('only an explicit terminal failure with retry authority permits another upload', () => {
  const row: UploadRow = {id: 'row', input: {kind: 'local', file: new File(['x'], 'a.pdf')}, removed: false, busy: false, receipt: {request_id: 'request', state: 'failed', file: null, reason: 'terminal; no write in flight', retry_allowed: true}}
  assert.equal(canRetryUpload(row), true)
  assert.equal(canRetryUpload({...row, receipt: {...row.receipt, state: 'unknown'}}), false)
  assert.equal(canRetryUpload({...row, receipt: {...row.receipt, state: 'uploading'}}), false)
  assert.equal(canRetryUpload({...row, receipt: {...row.receipt, retry_allowed: false}}), false)
  assert.equal(canRetryUpload({...row, busy: true}), false)
  assert.equal(canRetryUpload({...row, removed: true}), false)
})

test('only a server-authorized local or Drive transfer can continue the same request', () => {
  const row: UploadRow = {id: 'row', input: {kind: 'local', file: new File(['x'], 'a.pdf')}, removed: false, busy: false, receipt: {request_id: 'request', state: 'uploading', file: null, reason: '原件尚未接收', retry_allowed: false, resume_allowed: true}}
  assert.equal(canResumeUpload(row), true)
  assert.equal(canResumeUpload({...row, receipt: {...row.receipt, state: 'unknown'}}), false)
  assert.equal(canResumeUpload({...row, receipt: {...row.receipt, state: 'failed'}}), false)
  assert.equal(canResumeUpload({...row, receipt: {...row.receipt, state: 'ready'}}), false)
  assert.equal(canResumeUpload({...row, receipt: {...row.receipt, resume_allowed: false}}), false)
  assert.equal(canResumeUpload({...row, receipt: {...row.receipt, resume_allowed: undefined}}), false)
  assert.equal(canResumeUpload({...row, busy: true}), false)
  assert.equal(canResumeUpload({...row, removed: true}), false)
  assert.equal(canResumeUpload({...row, input: {kind: 'local', file: undefined!}}), false)
  const drive: UploadRow = {...row, input: {kind: 'feishu', file: {token: 'token', name: 'a.xlsx', type: 'file', size: 1}}}
  assert.equal(canResumeUpload(drive), true)
  assert.equal(canResumeUpload({...drive, receipt: {...drive.receipt, resume_allowed: undefined}}), false)
  assert.equal(canResumeUpload({...drive, receipt: {...drive.receipt, state: 'unknown'}}), false)
  assert.equal(canResumeUpload({...drive, busy: true}), false)
  assert.equal(canResumeUpload({...drive, removed: true}), false)
})

test('a file is a duplicate only when its content matches another file, whatever its name', async () => {
  const {contentTwin} = await import('./uploads.ts')
  const owners = [{id: 'v1', sha256: 'a'.repeat(64), name: '控制计划.xlsx'}, {id: 'v2', sha256: null, name: '传输中.xlsx'}]
  assert.equal(contentTwin('a'.repeat(64), owners), '控制计划.xlsx')
  assert.equal(contentTwin('b'.repeat(64), owners), undefined)
  assert.equal(contentTwin(undefined, owners), undefined)
  assert.equal(contentTwin(null, owners), undefined)
  // A file is never a duplicate of itself.
  assert.equal(contentTwin('a'.repeat(64), owners, 'v1'), undefined)
})

test('local and Drive selection respect the customer formats and native documents', () => {
  const ordinary = acceptedUploads('NIO').accept
  const sample = acceptedUploads('UAES').accept
  const drive = (name: string, type = 'file') => ({kind: 'feishu' as const, file: {name, token: 'id', type, size: 1}})
  assert.equal(selectionIssue(drive('报告', 'docx'), ordinary), '')
  assert.equal(selectionIssue(drive('报告.PDF'), ordinary), '')
  assert.ok(selectionIssue(drive('目录', 'folder'), ordinary))
  for (const name of ['资料.RAR', '资料.zip']) assert.match(selectionIssue(drive(name), ordinary), /解压/)
  const photo = {kind: 'local' as const, file: new File(['image'], '样品.JpG')}
  assert.ok(selectionIssue(photo, ordinary))
  assert.equal(selectionIssue(photo, sample), '')
})

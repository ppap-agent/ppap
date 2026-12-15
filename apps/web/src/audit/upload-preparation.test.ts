import assert from 'node:assert/strict'
import test from 'node:test'
import type {components} from '../generated/openapi.ts'
import {createUploadPreparation, describeUploads, restoreUploads, type UploadPreparation, type PreparationAdapter} from './upload-preparation.ts'
import {canResumeUpload, canRetryUpload, type UploadRow} from './uploads.ts'

const value: UploadPreparation = {version: 1, customer_preference: null, predecessor_id: null, uploads: [], files: []}
const draft = (revision: number | null, input = value, taskId: string | null = null) => ({id: 'original-draft', task_id: taskId, status: 'open', items: [], upload_preparation: input, preparation_revision: revision, predecessor_id: null, case_context: {}, writeback: {available: false}, updated_at: '2026-10-22'} as components['schemas']['Draft'])
const noFile = async () => {throw new Error('unexpected_file_read')}

test('preparation saves are ordered by acknowledged server revision', async () => {
  const calls: (number | null)[] = [], saved = [draft(0), draft(1, {...value, customer_preference: '客户'})]
  const controller = createUploadPreparation({readFile: noFile, read: async () => {throw new Error('unexpected_read')}, save: async (_id, revision) => {calls.push(revision); return saved.shift()!}})
  await Promise.all([controller.save('original-draft', value), controller.save('original-draft', {...value, customer_preference: '客户'})])
  assert.deepEqual(calls, [null, 0])
  assert.equal(controller.peek('original-draft')?.preparation_revision, 1)
})

test('a pending preparation does not block or release another draft', async () => {
  let started!: () => void, finish!: (value: ReturnType<typeof draft>) => void
  const firstStarted = new Promise<void>(resolve => {started = resolve})
  const firstReply = new Promise<ReturnType<typeof draft>>(resolve => {finish = resolve})
  const calls: string[] = []
  const controller = createUploadPreparation({readFile: noFile, read: async () => {throw new Error('unexpected_read')}, save: async (id, _revision, input) => {
    calls.push(id)
    if (id === 'draft-a') {started(); return firstReply}
    return {...draft(0, input), id}
  }})
  const first = controller.save('draft-a', value)
  await firstStarted
  const second = await controller.save('draft-b', {...value, customer_preference: '客户 B'})
  assert.equal(second.id, 'draft-b')
  assert.equal(controller.peek('draft-a'), undefined)
  finish({...draft(0), id: 'draft-a'})
  await first
  assert.deepEqual(calls, ['draft-a', 'draft-b'])
  assert.equal(controller.peek('draft-b')?.upload_preparation?.customer_preference, '客户 B')
})

test('a lost preparation write reply reads the same draft without repeating the write', async () => {
  const calls: string[] = []
  const controller = createUploadPreparation({readFile: noFile, save: async id => {calls.push(`write:${id}`); throw new Error('reply_lost')}, read: async id => {calls.push(`read:${id}`); return draft(0)}})
  assert.equal((await controller.save('original-draft', value)).preparation_revision, 0)
  assert.deepEqual(calls, ['write:original-draft', 'read:original-draft'])
})

test('an ambiguous or conflicting write blocks later writes until explicit readback', async () => {
  const calls: string[] = []
  const other = {...value, customer_preference: '其他页面'}
  const controller = createUploadPreparation({readFile: noFile, save: async () => {calls.push('write'); throw new Error('reply_lost')}, read: async () => {calls.push('read'); return draft(1, other)}})
  await assert.rejects(controller.save('original-draft', value))
  await assert.rejects(controller.save('original-draft', value))
  assert.deepEqual(calls, ['write', 'read'])
  assert.equal((await controller.read('original-draft')).upload_preparation?.customer_preference, '其他页面')
})

test('a lost edit receipt is recovered once and a later inspection cannot grant a conflicting edit', async () => {
  const id = 'original-draft'
  const calls: unknown[] = []
  let remote = {...draft(1, value, id), task_revision: 0}
  const controller = createUploadPreparation({readFile: noFile, read: async () => remote,
    save: async (_id, revision, _input, taskRevision) => {calls.push([revision, taskRevision]); throw new Error('lost_reply')}})
  assert.equal((await controller.save(id, value, 0)).preparation_revision, 1)
  remote = {...draft(2, {...value, customer_preference: '另一页'}, id), task_revision: 0}
  await assert.rejects(controller.save(id, {...value, customer_preference: '本页'}, 0))
  const inspected = await controller.read(id, true)
  assert.equal(inspected.preparation_revision, 2)
  await assert.rejects(controller.save(id, value, 0))
  assert.deepEqual(calls, [[0, 0], [1, 0]])
  controller.accept(id, inspected)
  remote = {...draft(3, value, id), task_revision: 0}
  assert.equal((await controller.save(id, value, 0)).preparation_revision, 3)
  assert.deepEqual(calls.at(-1), [2, 0])
})

test('a promoted draft is read as its existing task and cannot be saved again', async () => {
  const controller = createUploadPreparation({readFile: noFile, read: async () => draft(null, value, 'original-draft'), save: async () => {throw new Error('unexpected_write')}})
  assert.equal((await controller.read('original-draft')).task_id, 'original-draft')
  await assert.rejects(controller.save('original-draft', value), /已开始识别/)
})

test('restored upload intent never pretends to retain local bytes or a successful receipt', () => {
  const row: UploadRow = {id: 'row', input: {kind: 'local', file: new File(['abc'], '同名.xlsx'), sha256: 'a'.repeat(64), destination: {token: 'folder', name: '选定目录'}}, receipt: {request_id: 'original-request', state: 'ready', file: null, retry_allowed: false, reason: null}, busy: false, removed: true}
  const described = describeUploads([row])
  assert.equal(JSON.stringify(described).includes('abc'), false)
  const restored = restoreUploads(described)[0]
  assert.equal(restored.receipt.request_id, 'original-request')
  assert.equal(restored.receipt.state, 'unknown')
  assert.equal(restored.removed, true)
  assert.equal(restored.input.file instanceof File, false)
  assert.equal(canRetryUpload({...restored, removed: false, receipt: {...restored.receipt, state: 'failed', retry_allowed: true}}), false)
  assert.equal(canResumeUpload({...restored, removed: false, receipt: {...restored.receipt, state: 'uploading', resume_allowed: true}}), false)
})

test('foreign draft receipts cannot replace the requested preparation', async () => {
  const adapter: PreparationAdapter = {readFile: noFile, read: async () => ({...draft(0), id: 'other-draft'}), save: async () => {throw new Error('unexpected_write')}}
  await assert.rejects(createUploadPreparation(adapter).read('original-draft'), /上传准备结果不匹配/)
})

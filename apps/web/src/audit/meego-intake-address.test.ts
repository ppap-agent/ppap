import assert from 'node:assert/strict'
import {test} from 'node:test'
import {meegoWebIntakeLink, meegoWebIntakePath, readMeegoIntakeAddress} from '../../../meego-plugin/src/shared/meego-intake-address.ts'

test('the first audit link preserves the exact work item through login without tokens', () => {
  const item = {project_key: 'supplier_space', work_item_type_key: 'SOP', work_item_id: '73'}
  const start = new URL(meegoWebIntakeLink('https://ppap.example', item))
  assert.equal(start.pathname, '/enter-current')
  assert.deepEqual([...start.searchParams.keys()], ['return_to'])
  const destination = new URL(start.searchParams.get('return_to')!)
  assert.deepEqual([...destination.searchParams.keys()], ['meegoWorkItem'])
  assert.deepEqual(readMeegoIntakeAddress(destination), item)
  assert.equal(meegoWebIntakePath(item), '/integrations/meego/work-items/supplier_space/SOP/73/web-intake')
})

test('invalid work-item locators and existing tasks cannot be used for first intake', () => {
  for (const url of ['/tasks/new?meegoWorkItem=x/y/z', '/tasks/new?meegoWorkItem=x/y/0', '/tasks/new?meegoWorkItem=x/%2F/4', '/tasks/existing?meegoWorkItem=x/y/4']) {
    assert.equal(readMeegoIntakeAddress(new URL(url, 'https://ppap.example')), null)
  }
})

import assert from 'node:assert/strict'
import test from 'node:test'
import {analysisNotice} from './helpers.ts'

test('scan notices identify unread fields without claiming the original lacks them', () => {
  assert.match(analysisNotice('scanned_document', {})!, /未识别出零件号、零件名称/)
  assert.match(analysisNotice('scanned_document', {part_number: 'P-1'})!, /未识别出零件名称/)
  assert.match(analysisNotice('scanned_document', {part_number: 'P-1', part: '外壳'})!, /可能不全/)
})

test('recognition notices hide internal excerpt details without hiding actionable failures', () => {
  assert.equal(analysisNotice('metadata_uses_excerpt'), null)
  const fallback = analysisNotice('future_notice_code')
  assert.ok(fallback)
  for (const code of ['ambiguous_available_rules', 'matching_result_unknown', 'matching_document_type_rules_missing', 'matching_customer_rules_missing', 'matching_rules_customer_unassigned', 'matching_document_type_required']) {
    const notice = analysisNotice(code)
    assert.ok(notice && notice !== fallback && !notice.includes(code))
  }
  for (const code of ['MATCH_TIMEOUT', 'matching-timeout', 'matching.timeout']) assert.equal(analysisNotice(code), fallback)
  // A server notice already written for people is shown as written.
  assert.equal(analysisNotice('未选择控制计划，频次一致性缺少跨文件比对资料。'), '未选择控制计划，频次一致性缺少跨文件比对资料。')
})

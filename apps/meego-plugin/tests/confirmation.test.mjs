import assert from 'node:assert/strict';
import test from 'node:test';
import { confirmScope, readAcceptance } from '../src/features/ppap_tab/confirmation-intent.ts';

const draft = { id: 'task-a', creator: { mine: true }, state: 'pending_confirm', round_id: null, completion_reason: null, input_revision: 2, confirmation_basis_digest: '1'.repeat(64), confirmation_scope: { target_file_version_ids: ['v1'], reference_file_version_ids: ['ref'], excluded_files: [{file_version_id:'out', reason:'另行送审'}] } };
const accepted = request => ({ ...draft, state: 'reviewing', round_id: 'round-1', acceptance: { request_id: request, state: 'accepted' } });
const ready = async () => true;
const noWrite = () => assert.fail('must not submit');

test('lost response reconciles the original receipt, never submits a second time', async () => {
  const writes = [], reads = [];
  const api = {
    read: async (id, request) => { reads.push([id, request]); return request ? accepted(request) : draft; },
    send: async (...args) => { writes.push(args); throw Error('offline after commit'); },
  };
  assert.equal((await confirmScope(draft, api, ready)).state, 'accepted');
  const [[id, request, revision, basis]] = writes;
  assert.equal(writes.length, 1);
  assert.deepEqual([id, revision, basis], [draft.id, draft.input_revision, draft.confirmation_basis_digest]);
  assert.deepEqual(reads, [[id, undefined], [id, request]]);
});
test('remount uses the same request for the same basis; changed scope has a different identity', async () => {
  const ids = [];
  for (const d of [draft, { ...draft }, { ...draft, confirmation_basis_digest: '2'.repeat(64) }]) {
    const result = await confirmScope(d, { read: async () => d, send: async (_, id) => { ids.push(id); return accepted(id); } }, ready);
    assert.equal(result.state, 'accepted');
  }
  assert.equal(ids[0], ids[1]); assert.notEqual(ids[0], ids[2]);
});
test('new attachment, changed basis, read-only user and an accepted task never send', async () => {
  const api = { read: async () => draft, send: noWrite };
  assert.equal((await confirmScope(draft, api, async () => false)).state, 'changed');
  for (const next of [{...draft, confirmation_basis_digest: '2'.repeat(64)}, {...draft, input_revision: 3}, {...draft, creator:{mine:false}}, accepted('other')]) {
    assert.equal((await confirmScope(draft, {...api, read: async () => next}, ready)).state, 'changed');
  }
  assert.equal((await confirmScope({...draft, creator:{mine:false}}, api, ready)).state, 'changed');
});
test('pending on another surface reads that request; mismatched receipt never claims success', async () => {
  const request = 'external';
  const pending = { ...draft, acceptance: { request_id: request, state: 'pending' } };
  const reads = [];
  const result = await confirmScope(draft, { read: async (_, id) => { reads.push(id); return id ? accepted('another') : pending; }, send:noWrite }, ready);
  assert.deepEqual(reads, [undefined, request]);
  assert.equal(result.state, 'unknown'); assert.equal(result.request, request);
  const rejected = await readAcceptance({ read: async () => ({ ...pending, acceptance: { request_id: request, state: 'rejected', reason:'依据变更' } }), send:noWrite }, draft, request);
  assert.deepEqual(rejected, {state:'rejected', request, message:'依据变更'});
});

test('two independent host entries race one idempotent operation, not two rounds', async () => {
  const roundByRequest = new Map();
  const api = {
    read: async () => draft,
    send: async (_, request) => {
      if (!roundByRequest.has(request)) roundByRequest.set(request, accepted(request));
      return roundByRequest.get(request);
    },
  };
  const both = await Promise.all([confirmScope(draft, api, ready), confirmScope(draft, api, ready)]);
  assert.deepEqual(both.map(result => result.state), ['accepted', 'accepted']);
  assert.equal(roundByRequest.size, 1);
});
test('unreachable or unrelated receipt is not proof of a pending operation eligible for retry', async () => {
  for (const read of [async () => { throw new Error('offline'); }, async () => accepted('wrong-request')]) {
    assert.equal((await readAcceptance({read, send:noWrite}, draft, 'request')).pending, false);
  }
  const read = async () => ({...draft, acceptance: {request_id:'request', state:'pending'}});
  assert.equal((await readAcceptance({read, send:noWrite}, draft, 'request')).pending, true);
});

test('only a deliberate confirmation after a verified refusal starts a new idempotent attempt on the same basis', async () => {
  let latest = draft;
  const ids = [];
  const api = {
    read: async () => latest,
    send: async (_, request) => {
      ids.push(request);
      return {...draft, acceptance:{request_id:request, state:'rejected', reason:'本次未受理'}};
    },
  };
  const first = await confirmScope(draft, api, ready);
  assert.equal(first.state, 'rejected');
  latest = {...draft, acceptance:{request_id:first.request, state:'rejected'}};
  const unaware = await confirmScope(draft, api, ready); // A second window has not seen this refusal.
  assert.equal(unaware.state, 'rejected'); assert.equal(ids.length, 1);
  await Promise.all([
    confirmScope(draft, api, ready, {seenRejection:first.request}),
    confirmScope(latest, api, ready),
  ]);
  assert.notEqual(ids[0], ids[1]); assert.equal(ids[1], ids[2]);
  latest = {...draft, acceptance:{request_id:ids[2], state:'rejected'}};
  assert.equal((await confirmScope(draft, api, ready, {seenRejection:first.request, retryRequest:ids[2]})).state, 'rejected');
  assert.equal(ids.length, 3); // Receipt recheck is not permission to retry a fresh refusal.
  await confirmScope(latest, api, ready);
  assert.notEqual(ids[3], ids[2]);
});

test('an accepted receipt carrying a different frozen scope, exclusion reason or mode is not confirmation', async () => {
  const scope = draft.confirmation_scope;
  for (const changed of [
    {confirmation_scope:{...scope, target_file_version_ids:['v2']}},
    {confirmation_scope:{...scope, reference_file_version_ids:[]}},
    {confirmation_scope:{...scope, excluded_files:[{file_version_id:'out',reason:'其他原因'}]}},
    {deep_mode:true},
  ]) {
    const read = async (_, request) => ({...accepted(request), ...changed});
    assert.equal((await readAcceptance({read, send:noWrite}, draft, 'request')).state, 'unknown');
  }
});
test('a submission waiting for approval is neither an acceptance nor an unknown receipt, and is sent once per basis', async () => {
  const sent = [];
  const waiting = id => ({ ...draft, submission: { id, state: 'waiting', input_revision: draft.input_revision, target_count: 1, points: 500 } });
  const api = { read: async () => draft, send: async (_, id) => { sent.push(id); return waiting(id); } };
  const first = await confirmScope(draft, api, ready);
  assert.equal(first.state, 'submitted');
  assert.equal((await confirmScope(waiting(sent[0]), { ...api, read: async () => waiting(sent[0]) }, ready)).state, 'submitted');
  assert.equal(sent[0], sent[1]);
  // The lost reply of a submission is read back like any other receipt.
  assert.equal((await readAcceptance({ read: async () => waiting(sent[0]), send: noWrite }, draft, sent[0])).state, 'submitted');
  // Covered by an approval but no longer acceptable as submitted: the person is told why, not that it is still waiting.
  const refused = { ...draft, submission: { ...waiting(sent[0]).submission, state: 'rejected', reason: 'meego_material_changed' } };
  const result = await readAcceptance({ read: async () => refused, send: noWrite }, draft, sent[0]);
  assert.equal(result.state, 'changed');
  assert.match(result.message, /附件有变化/);
});

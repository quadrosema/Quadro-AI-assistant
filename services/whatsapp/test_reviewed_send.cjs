'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {EventEmitter} = require('node:events');
const {Connection, createServer} = require('./connection.cjs');
const {SendJournal, validSend} = require('./reviewed_send.cjs');
const {patchedUtils} = require('./send_compat.cjs');
const vm = require('node:vm');

test('pinned SDK compatibility fixes the exact outgoing return and serialized ID regressions', async () => {
  const {LoadUtils} = require('whatsapp-web.js/src/util/Injected/Utils');
  const fixed = patchedUtils(LoadUtils);
  assert.throws(() => patchedUtils(() => {}), /unsupported_send_receipt_source/);
  const source = fixed.toString();
  assert.ok(source.includes('.Msg.get(newMsgKey._serialized || newMsgKey.$1)'));
  // Execute the real pinned SDK message object with an internal media ID that
  // would otherwise shadow the required outgoing ID getter.
  const start = source.indexOf('        const message = {');
  const end = source.indexOf('        // Bot\'s won\'t reply', start);
  const construct = vm.runInNewContext('(options, newMsgKey, mediaOptions) => { const from="self", chat={id:"target"};'
    + 'const ephemeralFields={},quotedMsgOptions={},locationOptions={},pollOptions={},eventOptions={},vcardOptions={},buttonOptions={},listOptions={},botOptions={},extraOptions={};'
    + 'const content="caption";' + source.slice(start, end) + 'return message;}');
  const outgoing = construct({}, {id: 'outgoing'}, {__x_id: 'wrong-media-id', type: 'document'});
  assert.equal(Object.hasOwn(outgoing, '__x_id'), false);
  assert.equal(outgoing.id.id, 'outgoing');
  const window = {require: name => {
    assert.equal(name, 'WALinkify');
    return {findLinks: () => []};
  }};
  const context = vm.createContext({window});
  vm.runInContext('(' + source + ')()', context);
  for (const id of [{fromMe: true, _serialized: 'legacy'}, {fromMe: true, $1: 'renamed'}]) {
    const message = {id, body: 'Exact', serialize() { return {id: {...this.id}, body: this.body}; }};
    const result = window.WWebJS.getMessageModel(message);
    assert.equal(result.id._serialized, id._serialized || id.$1);
    assert.equal(result.body, 'Exact');
  }
  // Execute the actual outgoing return path from the pinned SDK with only the
  // two sends/promises and collection stubbed. Old code sends then returns no
  // model; the corrected code sends once and returns that same new model.
  const original = LoadUtils.toString();
  const returnPath = code => code.slice(code.indexOf('const [msgPromise, sendMsgResultPromise]'),
    code.indexOf('\n    };', code.indexOf('const [msgPromise, sendMsgResultPromise]')));
  for (const [code, expected] of [[original, false], [source, true]]) {
    let calls = 0;
    const model = {id: {fromMe: true, $1: 'true_123@lid_ABCD_out'}, body: 'Exact'};
    const pageWindow = {require: name => name === 'WAWebSendMsgChatAction' ? {
      addAndSendMsgToChat() { calls++; return [Promise.resolve(model), Promise.resolve()]; },
    } : {Msg: {get: key => key === model.id.$1 ? model : undefined}}};
    const fn = vm.runInNewContext('(async (window, chat, message, options, newMsgKey) => {' + returnPath(code) + '})');
    const result = await fn(pageWindow, {}, model, {}, model.id);
    assert.equal(Boolean(result), expected); assert.equal(calls, 1);
  }
});

async function fixture(t, behavior) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'jarvis-send-test-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  const client = new EventEmitter(), calls = [];
  client.initialize = async () => {};
  client.getState = async () => 'CONNECTED';
  client.sendMessage = async (id, text, options) => {
    calls.push({id, text, options});
    if (behavior) return behavior(id, text);
    return {id: {fromMe: true, _serialized: 'synthetic-only'}, body: text};
  };
  const journal = new SendJournal(root);
  const connection = new Connection({makeClient: () => client, encodeQR: async () => '', journal,
    lookupChats: async () => ({matches: [{id: '123@c.us', name: 'Test', kind: 'individual'}], has_more: false})});
  await connection.connect(); client.emit('ready');
  const lookup = await connection.findChats('Test');
  const body = {ref: lookup.matches[0].ref, text: 'Test only\nمرحبا', operation_id: 'a'.repeat(32)};
  return {connection, client, calls, body, root, journal};
}

test('one exact submission, no read receipts, durable replay and binding conflict', async t => {
  const f = await fixture(t);
  const sent = await f.connection.sendReviewed(f.body);
  assert.equal(sent.code, 'accepted'); assert.equal(sent.delivery_verified, false);
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'accepted');
  assert.equal((await f.connection.sendReviewed({...f.body, text: 'changed'})).code, 'conflict');
  assert.equal(f.calls.length, 1); assert.equal(f.calls[0].text, f.body.text);
  assert.deepEqual(f.calls[0].options, {sendSeen: false, linkPreview: false, parseVCards: false, waitUntilMsgSent: false});
  const disk = fs.readFileSync(path.join(f.root, f.body.operation_id + '.json'), 'utf8');
  assert.ok(!disk.includes(f.body.text) && !disk.includes('123@c.us') && !disk.includes('Test'));
  f.connection.journal = new SendJournal(f.root);
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'accepted');
  assert.equal(f.calls.length, 1);
});

test('exception or invalid outbound evidence remains unknown and cannot be retried', async t => {
  for (const behavior of [async () => { throw new Error('private provider details'); }, async () => undefined,
      async () => ({id: {fromMe: true, _serialized: 'id'}, body: 'different'})]) {
    const f = await fixture(t, behavior);
    assert.equal((await f.connection.sendReviewed(f.body)).code, 'outcome_unknown');
    assert.equal((await f.connection.sendReviewed(f.body)).code, 'outcome_unknown');
    assert.equal(f.calls.length, 1);
  }
});

test('write-ahead claim survives a simulated crash before receipt; journal failure blocks provider', async t => {
  const f = await fixture(t);
  const {digestFor} = require('./reviewed_send.cjs');
  f.journal.claim(f.body.operation_id, digestFor(f.body));
  f.connection.journal = new SendJournal(f.root);
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'outcome_unknown');
  assert.equal(f.calls.length, 0);
  f.connection.journal = {claim() { throw new Error('disk failure'); }};
  assert.equal((await f.connection.sendReviewed({...f.body, operation_id: 'b'.repeat(32)})).code, 'journal_or_connection_failed');
  assert.equal(f.calls.length, 0);
});

test('missing/expired references and disconnected states cannot reach provider', async t => {
  const f = await fixture(t);
  assert.equal((await f.connection.sendReviewed({...f.body, ref: 'f'.repeat(24)})).code, 'stale_recipient');
  f.connection.references.get(f.body.ref).expires = 0;
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'stale_recipient');
  f.connection.references.get(f.body.ref).expires = Date.now() + 10000;
  f.connection.phase = 'disconnected';
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'not_connected');
  assert.equal(f.calls.length, 0);
});

test('in-flight overlap blocked, including stop; one call even with duplicate concurrent requests', async t => {
  let resolve;
  const pending = new Promise(r => { resolve = r; });
  const f = await fixture(t, () => pending);
  const first = f.connection.sendReviewed(f.body);
  await new Promise(r => setImmediate(r));
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'busy');
  assert.equal(await f.connection.stop(), false);
  resolve({id: {fromMe: true, _serialized: 'id'}, body: f.body.text});
  assert.equal((await first).code, 'accepted'); assert.equal(f.calls.length, 1);
});

test('a real deadline does not cancel a send or permit another attempt', async t => {
  let resolve;
  const pending = new Promise(r => { resolve = r; });
  const f = await fixture(t, () => pending);
  const result = await f.connection.sendReviewed(f.body);
  assert.equal(result.code, 'outcome_unknown');
  assert.equal(result.diagnostic, 'provider_deadline');
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'busy');
  resolve({id: {fromMe: true, _serialized: 'late-id'}, body: f.body.text});
  await new Promise(r => setImmediate(r));
  assert.equal((await f.connection.sendReviewed(f.body)).code, 'outcome_unknown');
  assert.equal(f.calls.length, 1);
});

test('send HTTP route checks authentication, origin, schema and body bounds', async t => {
  const f = await fixture(t), token = 'b'.repeat(64), instance = 'c'.repeat(32);
  const server = createServer(f.connection, token, instance);
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => new Promise(r => server.close(r)));
  const url = `http://127.0.0.1:${server.address().port}/drafts/send`;
  const headers = {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'};
  assert.equal((await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(f.body)})).status, 403);
  assert.equal((await fetch(url, {method: 'POST', headers: {...headers, Origin: 'https://example.com'}, body: JSON.stringify(f.body)})).status, 403);
  assert.equal((await fetch(url, {method: 'POST', headers, body: JSON.stringify({...f.body, confirmation: true})})).status, 400);
  assert.equal((await fetch(url, {method: 'POST', headers, body: 'x'.repeat(17000)})).status, 400);
  assert.equal(f.calls.length, 0);
  const response = await fetch(url, {method: 'POST', headers, body: JSON.stringify(f.body)});
  const receipt = await response.json();
  assert.equal(receipt.code, 'accepted'); assert.equal(receipt.instance, instance);
  assert.ok(!JSON.stringify(receipt).includes(f.body.text));
});

test('request validator rejects empty text, arbitrary IDs, extra fields and controls', () => {
  const body = {ref: 'a'.repeat(24), operation_id: 'b'.repeat(32), text: 'text'};
  for (const changed of [{text: ''}, {text: 'x'.repeat(2001)}, {text: '\u0000'}, {ref: '123@c.us'},
      {operation_id: '../file'}, {options: {sendSeen: true}}]) assert.ok(!validSend({...body, ...changed}));
  assert.ok(validSend({...body, text: 'مرحبا\nhello\t😀'}));
});

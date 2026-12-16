'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {EventEmitter} = require('node:events');
const {Connection, createServer} = require('./connection.cjs');
const {SendJournal} = require('./reviewed_send.cjs');
const {parseAttachment, digestAttachment, attachmentEvidence} = require('./attachment_send.cjs');

const bytes = Buffer.from('SYNTHETIC ATTACHMENT ONLY');
function body() {
  return {ref: 'a'.repeat(24), operation_id: 'b'.repeat(32), caption: 'Exact\nمرحبا', attachment: {
    name: 'synthetic.txt', mime_type: 'text/plain', kind: 'document', size_bytes: bytes.length,
    sha256: crypto.createHash('sha256').update(bytes).digest('hex'), data: bytes.toString('base64')}};
}
async function fixture(t, behavior) {
  const tempRoot = fs.realpathSync(os.tmpdir());
  const root = fs.mkdtempSync(path.join(tempRoot, 'jarvis-attachment-test-'));
  // Only this freshly created test directory is removed.
  t.after(() => {
    const resolved = fs.realpathSync(root);
    if (path.dirname(resolved) !== tempRoot || !path.basename(resolved).startsWith('jarvis-attachment-test-')) throw new Error('Unexpected cleanup path');
    fs.rmSync(resolved, {recursive: true, force: true});
  });
  const client = new EventEmitter(), calls = [];
  client.initialize = async () => {};
  client.getState = async () => 'CONNECTED';
  client.sendMessage = async (id, media, options) => {
    calls.push({id, media, options});
    if (behavior) return behavior(id, media, options);
    return {id: {fromMe: true, _serialized: 'synthetic-only'}, body: options.caption,
      hasMedia: true, type: media.kind === 'photo' ? 'image' : 'document', _data: {filename: media.name}};
  };
  const journal = new SendJournal(root);
  const connection = new Connection({makeClient: () => client, encodeQR: async () => '', journal,
    makeMedia: a => ({...a}),
    lookupChats: async () => ({matches: [{id: '123@c.us', name: 'Test', kind: 'individual'}], has_more: false})});
  await connection.connect(); client.emit('ready');
  const lookup = await connection.findChats('Test');
  const request = {...body(), ref: lookup.matches[0].ref};
  return {connection, client, calls, request, root, journal};
}

test('exact bytes/caption/recipient sent once with read receipts disabled; journal stores no content', async t => {
  const f = await fixture(t);
  assert.equal((await f.connection.sendAttachment(f.request)).code, 'accepted');
  assert.equal((await f.connection.sendAttachment(f.request)).code, 'accepted');
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].id, '123@c.us');
  assert.equal(f.calls[0].media.data, bytes.toString('base64'));
  assert.deepEqual(f.calls[0].options, {sendSeen: false, linkPreview: false, parseVCards: false,
    waitUntilMsgSent: false, caption: f.request.caption, sendMediaAsDocument: true});
  for (const changed of [{caption: 'changed'}, {attachment: {...f.request.attachment, name: 'other.txt'}}])
    assert.equal((await f.connection.sendAttachment({...f.request, ...changed})).code, 'conflict');
  const journal = fs.readFileSync(path.join(f.root, f.request.operation_id + '.json'), 'utf8');
  for (const secret of ['synthetic.txt', '123@c.us', f.request.caption, f.request.attachment.data]) assert.ok(!journal.includes(secret));
  f.connection.journal = new SendJournal(f.root);
  assert.equal((await f.connection.sendAttachment(f.request)).code, 'accepted');
  assert.equal(f.calls.length, 1);
});

test('invalid bytes, hashes, filenames, MIME, options and oversized files cannot reach provider', async t => {
  const f = await fixture(t);
  const changes = [{data: 'bad'}, {sha256: 'f'.repeat(64)}, {name: '../private.txt'},
    {name: 'C:\\private.txt'}, {mime_type: 'not/a mime'}, {size_bytes: 16 * 1024 * 1024 + 1},
    {url: 'https://example.com'}, {path: 'C:\\private.txt'}, {kind: 'video'}];
  for (const change of changes) {
    const invalid = {...f.request, attachment: {...f.request.attachment, ...change}};
    assert.equal(parseAttachment(invalid), null);
    assert.equal((await f.connection.sendAttachment(invalid)).code, 'invalid_request');
  }
  assert.equal((await f.connection.sendAttachment({...f.request, options: {sendSeen: true}})).code, 'invalid_request');
  assert.equal(f.calls.length, 0);
});

test('outbound media evidence checks caption, media type and document filename', () => {
  const request = body();
  const message = {id: {fromMe: true, _serialized: 'id'}, body: request.caption, hasMedia: true,
    type: 'document', _data: {filename: 'synthetic.txt'}};
  assert.equal(attachmentEvidence(message, request), 'outbound_receipt_checked');
  assert.equal(attachmentEvidence({...message, hasMedia: false}, request), 'media_missing');
  assert.equal(attachmentEvidence({...message, body: 'changed'}, request), 'body_mismatch');
  assert.equal(attachmentEvidence({...message, type: 'chat'}, request), 'media_type_mismatch');
  assert.equal(attachmentEvidence({...message, _data: {}}, request), 'media_filename_mismatch');
});

test('uncertain send and write-ahead claim prevent any second submission', async t => {
  const f = await fixture(t, async () => { throw new Error('private provider error'); });
  assert.equal((await f.connection.sendAttachment(f.request)).code, 'outcome_unknown');
  assert.equal((await f.connection.sendAttachment(f.request)).code, 'outcome_unknown');
  assert.equal(f.calls.length, 1);
  const g = await fixture(t);
  g.journal.claim(g.request.operation_id, digestAttachment(g.request));
  assert.equal((await g.connection.sendAttachment(g.request)).code, 'outcome_unknown');
  assert.equal(g.calls.length, 0);
});

test('in-flight media blocks concurrent sends and stop', async t => {
  let resolve;
  const pending = new Promise(r => { resolve = r; });
  const f = await fixture(t, () => pending);
  const first = f.connection.sendAttachment(f.request);
  await new Promise(r => setImmediate(r));
  assert.equal((await f.connection.sendAttachment(f.request)).code, 'busy');
  assert.equal(await f.connection.stop(), false);
  resolve({id: {fromMe: true, _serialized: 'id'}, body: f.request.caption, hasMedia: true,
    type: 'document', _data: {filename: 'synthetic.txt'}});
  assert.equal((await first).code, 'accepted');
  assert.equal(f.calls.length, 1);
});

test('photo bytes use image media while documents force document mode', async t => {
  const f = await fixture(t);
  const photo = Buffer.concat([Buffer.from([137,80,78,71,13,10,26,10]), Buffer.from('synthetic header only')]);
  const request = {...f.request, caption: '', attachment: {...f.request.attachment, name: 'test.png',
    kind: 'photo', mime_type: 'image/png', size_bytes: photo.length, data: photo.toString('base64'),
    sha256: crypto.createHash('sha256').update(photo).digest('hex')}};
  assert.equal((await f.connection.sendAttachment(request)).code, 'accepted');
  assert.equal(f.calls[0].options.sendMediaAsDocument, false);
  assert.equal(parseAttachment({...request, attachment: {...request.attachment, mime_type: 'image/jpeg'}}), null);
});

test('attachment HTTP route authenticates, rejects extra options and returns content-free receipts', async t => {
  const f = await fixture(t), token = 'b'.repeat(64), instance = 'c'.repeat(32);
  const server = createServer(f.connection, token, instance);
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => new Promise(r => server.close(r)));
  const url = `http://127.0.0.1:${server.address().port}/attachments/send`;
  const headers = {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'};
  const send = (data, h = headers) => fetch(url, {method: 'POST', headers: h, body: JSON.stringify(data)});
  assert.equal((await send(f.request, {'Content-Type': 'application/json'})).status, 403);
  assert.equal((await send(f.request, {...headers, Origin: 'https://example.com'})).status, 403);
  assert.equal((await send({...f.request, confirmation: true})).status, 400);
  assert.equal(f.calls.length, 0);
  const response = await send(f.request);
  const receipt = await response.json();
  assert.equal(receipt.code, 'accepted'); assert.equal(receipt.instance, instance);
  for (const secret of [f.request.caption, f.request.attachment.data, f.request.attachment.name])
    assert.ok(!JSON.stringify(receipt).includes(secret));
});

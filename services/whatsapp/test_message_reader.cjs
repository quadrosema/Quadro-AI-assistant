'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const {readRecentMessages} = require('./message_reader.cjs');
const {Connection, createServer} = require('./connection.cjs');

function msg(n, text = 'Message ' + n, type = 'chat') {
  return {id: {$1: 'synthetic-' + n, fromMe: n % 2 === 0}, t: n, body: text, type};
}
function page(messages, loaded = [], failHistory = false) {
  const calls = [];
  const chat = {msgs: {getModelsArray: () => messages}};
  for (const name of ['serialize', 'sendSeen', 'open', 'markRead']) Object.defineProperty(chat, name,
    {get() { throw new Error('Forbidden chat operation'); }});
  const window = {require: name => {
    calls.push(name);
    if (name === 'WAWebCollections') return {Chat: {get: id => { assert.equal(id, '123@lid'); return chat; }}};
    if (name === 'WAWebChatLoadMessages') return {loadEarlierMsgs: async ({chat: target}) => {
      assert.equal(target, chat); if (failHistory) throw new Error('offline'); return loaded;
    }};
    throw new Error('Unapproved module');
  }};
  return {calls, run: limit => vm.runInNewContext('(' + readRecentMessages.toString() + ')', {window})('123@lid', limit)};
}

test('reader stays within selected chat and returns ordered minimal message fields', async () => {
  const messages = [msg(3, 'مرحبا'), msg(1), msg(2)];
  for (const m of messages) Object.defineProperty(m, 'serialize', {get() { throw new Error('Do not serialize'); }});
  const p = page(messages);
  const result = JSON.parse(JSON.stringify(await p.run(2)));
  assert.deepEqual(result.messages.map(m => m.timestamp), [2, 3]);
  assert.equal(result.messages[0].from_me, true);
  assert.deepEqual(Object.keys(result.messages[0]).sort(), ['from_me', 'text', 'timestamp', 'truncated', 'type']);
  assert.equal(p.calls.length, 1);
  assert.ok(!JSON.stringify(result).includes('synthetic-'));
});

test('one earlier page only; dedupes keys and flags unavailable history', async () => {
  const p = page([msg(5)], [msg(3), msg(4), msg(5)]);
  const result = await p.run(10);
  assert.equal(result.messages.length, 3);
  assert.equal(result.history_limited, true);
  assert.equal(p.calls.filter(c => c === 'WAWebChatLoadMessages').length, 1);
  const failed = await page([], [], true).run(5);
  assert.equal(failed.history_limited, true); assert.equal(failed.messages.length, 0);
});

test('media is not opened; revoked/view-once bodies stay hidden and all output is bounded', async () => {
  const hidden = msg(2, 'MUST_NOT_LEAK', 'revoked');
  const viewOnce = {...msg(3, 'MUST_NOT_LEAK', 'image'), isViewOnce: true};
  const result = await page([msg(1, 'caption', 'image'), hidden, viewOnce]).run(3);
  assert.equal(result.messages[0].text, 'caption');
  assert.equal(result.messages[1].text, ''); assert.equal(result.messages[2].text, '');
  assert.ok(!JSON.stringify(result).includes('MUST_NOT_LEAK'));
  const big = await page(Array.from({length: 20}, (_, i) => msg(i, '\n'.repeat(3000)))).run(20);
  assert.ok(JSON.stringify(big.messages).length <= 4400);
  assert.ok(big.messages.some(m => m.truncated));
  await assert.rejects(page([]).run(21), /invalid_limit/);
});

async function fixture(reader) {
  const client = new EventEmitter(); client.initialize = async () => {}; client.getState = async () => 'CONNECTED';
  client.sendMessage = () => { throw new Error('No sending on read path'); };
  const connection = new Connection({makeClient: () => client, encodeQR: async () => '', readMessages: reader,
    lookupChats: async () => ({matches: [{id: '123@lid', name: 'Test', kind: 'individual'}], has_more: false})});
  await connection.connect(); client.emit('ready');
  const ref = (await connection.findChats('Test')).matches[0].ref;
  return {connection, client, ref};
}
const data = limit => ({messages: [{text: 'Exact', from_me: false, timestamp: 123, type: 'chat', truncated: false,
  private: 'strip'}], history_limited: false, requested_limit: limit, scope: 'recent_available'});

test('connection reads exact opaque reference, rejects stale/disconnected input and strips extra fields', async () => {
  const calls = [];
  const f = await fixture(async (client, id, limit) => { calls.push({id, limit}); return data(limit); });
  assert.equal((await f.connection.readRecent('f'.repeat(24), 5)).code, 'stale_recipient');
  assert.equal((await f.connection.readRecent(f.ref, 100)).code, 'invalid_request');
  const result = await f.connection.readRecent(f.ref, 5);
  assert.equal(result.verified, true); assert.equal(result.read_only, true);
  assert.deepEqual(calls, [{id: '123@lid', limit: 5}]);
  assert.ok(!JSON.stringify(result).includes('private'));
  f.connection.phase = 'disconnected';
  assert.equal((await f.connection.readRecent(f.ref, 5)).code, 'not_connected');
});

test('changed session discards a late read and provider exceptions expose no private details', async () => {
  let f;
  f = await fixture(async () => { f.connection.generation++; return data(5); });
  assert.equal((await f.connection.readRecent(f.ref, 5)).code, 'connection_changed');
  const failed = await fixture(async () => { throw new Error('private body token ID'); });
  assert.equal((await failed.connection.readRecent(failed.ref, 5)).code, 'read_failed');
});

test('read HTTP route requires auth, blocks origins and accepts only ref and count', async t => {
  const f = await fixture(async (client, id, limit) => data(limit));
  const token = 'a'.repeat(64), server = createServer(f.connection, token, 'b'.repeat(32));
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => new Promise(r => server.close(r)));
  const url = `http://127.0.0.1:${server.address().port}/messages/recent`;
  const headers = {'Content-Type': 'application/json', Authorization: 'Bearer ' + token};
  const body = JSON.stringify({ref: f.ref, limit: 5});
  assert.equal((await fetch(url, {method: 'POST', body})).status, 403);
  assert.equal((await fetch(url, {method: 'POST', body, headers: {...headers, Origin: 'https://example.com'}})).status, 403);
  assert.equal((await fetch(url, {method: 'POST', headers, body: JSON.stringify({ref: f.ref, limit: 5, chatId: '123@lid'})})).status, 400);
  const result = await (await fetch(url, {method: 'POST', headers, body})).json();
  assert.equal(result.operation, 'message_read'); assert.equal(result.verified, true);
});

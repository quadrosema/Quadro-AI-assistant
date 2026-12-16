'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const {readUnreadChats} = require('./unread_chats.cjs');
const {readRecentMessages} = require('./message_reader.cjs');
const {Connection, createServer} = require('./connection.cjs');

function chat(n, count, extra = {}) {
  const value = {id: {_serialized: n + '@lid'}, formattedTitle: 'Chat ' + n, unreadCount: count, ...extra};
  for (const name of ['serialize', 'msgs', 'lastMessage', 'sendSeen', 'markUnread', 'open'])
    Object.defineProperty(value, name, {get() { throw new Error('No contents or read-state operations'); }});
  return value;
}
function overview(models, limit = 8) {
  const window = {require: name => name === 'WAWebCollections' ? {Chat: {getModelsArray: () => models}} :
    name === 'WAWebContactGetters' ? {getName: c => c.name, getShortName: () => '', getPushname: () => ''} :
      assert.fail('Unexpected module')};
  return vm.runInNewContext('(' + readUnreadChats.toString() + ')', {window})(limit);
}

test('overview reads only names/counts, includes groups/manual flags and excludes locked/channels/zero', () => {
  const models = [chat('1', 3, {contact: {name: 'صديق'}}), chat('2', 0), chat('3', -1),
    chat('4', 9, {isLocked: true}), chat('5', 8, {id: {_serialized: '5@newsletter'}}),
    chat('6', 2, {id: {_serialized: '6@g.us'}})];
  const result = JSON.parse(JSON.stringify(overview(models)));
  assert.equal(result.total_chats, 3); assert.equal(result.incomplete, false);
  assert.deepEqual(result.chats.map(c => c.unread_count), [3, 2, null]);
  assert.equal(result.chats[0].name, 'صديق'); assert.equal(result.chats[1].kind, 'group');
  assert.ok(!JSON.stringify(result).includes('@lid'));
});

test('overview caps output, labels missing counters and never guesses a zero', () => {
  const result = overview([chat('1', 2), chat('2', 4), chat('3', undefined)], 1);
  assert.equal(result.chats.length, 1); assert.equal(result.total_chats, 2);
  assert.equal(result.has_more, true); assert.equal(result.incomplete, true);
  assert.throws(() => overview([], 11), /invalid_limit/);
});

function message(n, fromMe = false, text = 'Text ' + n) {
  return {id: {$1: 'key-' + n, fromMe}, t: n, type: 'chat', body: text};
}
function reader({messages = [], loaded = [], count = 2, anchor = 'key-4', onLoad = () => {}} = {}) {
  const target = {msgs: {getModelsArray: () => messages}, unreadCount: count, lastReceivedKey: {$1: anchor}};
  for (const name of ['serialize', 'sendSeen', 'markRead', 'open'])
    Object.defineProperty(target, name, {get() { throw new Error('No read-state operation'); }});
  const calls = [];
  const window = {require: name => {
    calls.push(name);
    if (name === 'WAWebCollections') return {Chat: {get: id => { assert.equal(id, '1@lid'); return target; }}};
    if (name === 'WAWebChatLoadMessages') return {loadEarlierMsgs: async () => { onLoad(target); return loaded; }};
    assert.fail('Unexpected module');
  }};
  return {target, calls, run: (limit = 5) => vm.runInNewContext('(' + readRecentMessages.toString() + ')', {window})('1@lid', limit, true)};
}

test('unread selection excludes older read text and interleaved outgoing messages', async () => {
  const r = reader({messages: [message(1, false, 'OLDER READ'), message(2), message(3, true, 'OUTGOING'), message(4)]});
  const result = await r.run();
  assert.equal(result.scope, 'unread_available'); assert.equal(result.unread_count, 2);
  assert.deepEqual(Array.from(result.messages, m => m.text), ['Text 2', 'Text 4']);
  assert.equal(result.history_limited, false);
  assert.equal(r.target.unreadCount, 2);
  const outgoingAnchor = reader({messages: [message(1), message(2, true)], count: 1, anchor: 'key-2'});
  assert.equal((await outgoingAnchor.run()).messages[0].text, 'Text 1');
});

test('zero or unknown manual flag never accesses message bodies or history', async () => {
  for (const count of [0, -1]) {
    const r = reader({count});
    Object.defineProperty(r.target, 'msgs', {get() { throw new Error('No message access'); }});
    const result = await r.run();
    assert.equal(result.messages.length, 0);
    assert.equal(result.unread_count, count === -1 ? null : 0);
    assert.equal(r.calls.length, 1);
  }
});

test('one history page, bounded unread tail, no stale summary after count/anchor changes', async () => {
  const r = reader({messages: [message(4)], loaded: [message(1), message(2), message(3)]});
  const result = await r.run(1);
  assert.equal(result.messages.length, 1); assert.equal(result.history_limited, true);
  assert.equal(result.unread_count, 2); assert.equal(result.messages[0].text, 'Text 4');
  for (const onLoad of [target => { target.unreadCount = 0; }, target => { target.lastReceivedKey = {$1: 'changed'}; }]) {
    const changed = reader({messages: [message(4)], loaded: [message(3)], onLoad});
    await assert.rejects(changed.run(), /unread_changed/);
  }
  const missing = reader({messages: [message(1)], loaded: [], anchor: 'missing'});
  await assert.rejects(missing.run(), /unread_boundary_unavailable/);
  assert.equal(missing.calls.filter(c => c === 'WAWebChatLoadMessages').length, 1);
});

const source = limit => ({messages: [{text: 'Unread only', from_me: false, timestamp: 123, type: 'chat', truncated: false}],
  history_limited: false, requested_limit: limit, scope: 'unread_available', unread_count: 1, selection_method: 'unread_count_tail'});
async function fixture({list, read} = {}) {
  const client = new EventEmitter(); client.initialize = async () => {}; client.getState = async () => 'CONNECTED';
  client.sendMessage = () => { throw new Error('No sending'); };
  const connection = new Connection({makeClient: () => client, encodeQR: async () => '',
    unreadChats: list || (async () => ({chats: [{name: 'Test', kind: 'individual', unread_count: 1}], total_chats: 1, has_more: false, incomplete: false})),
    readMessages: read || (async (c, id, limit, unreadOnly) => { assert.equal(unreadOnly, true); return source(limit); }),
    lookupChats: async () => ({matches: [{id: '1@lid', name: 'Test', kind: 'individual'}], has_more: false})});
  await connection.connect(); client.emit('ready');
  const ref = (await connection.findChats('Test')).matches[0].ref;
  return {connection, client, ref};
}

test('connection verifies live readiness and strips unrelated unread metadata', async () => {
  const f = await fixture({list: async () => ({chats: [{name: 'Test', kind: 'individual', unread_count: 1, lastMessage: 'PRIVATE'}],
    total_chats: 1, has_more: false, incomplete: false})});
  const result = await f.connection.listUnread(8);
  assert.equal(result.verified, true); assert.ok(!JSON.stringify(result).includes('PRIVATE'));
  assert.equal((await f.connection.readRecent(f.ref, 5, true)).scope, 'unread_available');
  f.connection.phase = 'disconnected';
  assert.equal((await f.connection.listUnread(8)).code, 'not_connected');
});

test('late overview, invalid unread evidence and unstable read errors are checked', async () => {
  let f;
  f = await fixture({list: async () => { f.connection.generation++; return {}; }});
  assert.equal((await f.connection.listUnread(8)).code, 'connection_changed');
  const bad = await fixture({read: async () => ({...source(5), messages: [{...source(5).messages[0], from_me: true}]})});
  assert.equal((await bad.connection.readRecent(bad.ref, 5, true)).code, 'read_failed');
  const changed = await fixture({read: async () => { throw new Error('unread_changed'); }});
  assert.equal((await changed.connection.readRecent(changed.ref, 5, true)).code, 'unread_changed');
  const missing = await fixture({read: async () => ({...source(5), scope: 'recent_available'})});
  assert.equal((await missing.connection.readRecent(missing.ref, 5, true)).code, 'invalid_messages');
});

test('unread HTTP routes authenticate, enforce narrow schemas and never mark read', async t => {
  const f = await fixture(), token = 'a'.repeat(64), server = createServer(f.connection, token, 'b'.repeat(32));
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => new Promise(r => server.close(r)));
  const base = `http://127.0.0.1:${server.address().port}`;
  const headers = {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'};
  const send = (route, body, h = headers) => fetch(base + route, {method: 'POST', headers: h, body: JSON.stringify(body)});
  assert.equal((await send('/chats/unread', {limit: 8}, {'Content-Type': 'application/json'})).status, 403);
  assert.equal((await send('/chats/unread', {limit: 8}, {...headers, Origin: 'https://example.com'})).status, 403);
  assert.equal((await send('/chats/unread', {limit: 8, messages: true})).status, 400);
  const result = await (await send('/chats/unread', {limit: 8})).json();
  assert.equal(result.verified, true); assert.ok(!JSON.stringify(result).includes('1@lid'));
  assert.equal((await send('/messages/recent', {ref: f.ref, limit: 5, unread_only: 'yes'})).status, 400);
  const read = await (await send('/messages/recent', {ref: f.ref, limit: 5, unread_only: true})).json();
  assert.equal(read.scope, 'unread_available'); assert.equal(read.messages[0].from_me, false);
});

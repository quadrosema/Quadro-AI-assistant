'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {Connection, createServer} = require('./connection.cjs');
const {readChatMetadata} = require('./chat_lookup.cjs');

function fixture(lookupChats = async () => ({matches: [{id: 'private-id@c.us', name: 'Ahmed', kind: 'individual'}], has_more: false})) {
  const client = {on() {}, initialize: async () => {}, getState: async () => 'CONNECTED'};
  const connection = new Connection({makeClient: () => client, encodeQR: async () => '', lookupChats});
  connection.client = client; connection.phase = 'connected'; connection.verifiedAt = Date.now();
  return {connection, client};
}

test('page reader accesses metadata only, supports Arabic/accents and excludes channels', t => {
  const chats = [
    {id: {_serialized: '1@c.us'}, formattedTitle: 'Ahmed'},
    {id: {_serialized: '2@g.us'}, formattedTitle: 'Ahmed family'},
    {id: {_serialized: '3@lid'}, formattedTitle: 'أحمد'},
    {id: {_serialized: '4@c.us'}, formattedTitle: 'José'},
    {id: {_serialized: '5@newsletter'}, formattedTitle: 'Ahmed channel'},
  ];
  for (const chat of chats) {
    for (const key of ['lastMessage', 'msgs', 'serialize', 'sendSeen', 'fetchMessages']) {
      Object.defineProperty(chat, key, {get: () => { throw new Error('message/history access is forbidden'); }});
    }
  }
  const previous = global.window;
  global.window = {require: name => {
    if (name === 'WAWebContactGetters') return {
      getName: c => c.name, getShortName: c => c.shortName, getPushname: c => c.pushname,
    };
    assert.equal(name, 'WAWebCollections'); return {Chat: {getModelsArray: () => chats}};
  }};
  t.after(() => { global.window = previous; });
  assert.deepEqual(readChatMetadata('Ahmed').matches.map(c => c.kind), ['individual', 'group']);
  assert.equal(readChatMetadata('احمد').matches[0].name, 'أحمد');
  assert.equal(readChatMetadata('Jose').matches[0].name, 'José');
  assert.equal(readChatMetadata('not-a-name').matches.length, 0);
  assert.equal(readChatMetadata('Ahmed', 1).has_more, true);
});

test('saved/profile names on existing chats match even when the title is numeric', t => {
  const contact = {name: 'BroJo', shortName: 'Bro', pushname: 'Masri'};
  for (const key of ['serialize', 'phoneNumber', 'getMessages']) {
    Object.defineProperty(contact, key, {get: () => { throw new Error('non-name access is forbidden'); }});
  }
  const chat = {id: {_serialized: 'private@lid'}, formattedTitle: '+000 000 000', contact};
  const previous = global.window;
  global.window = {require: name => {
    if (name === 'WAWebContactGetters') return {
      getName: c => c.name, getShortName: c => c.shortName, getPushname: c => c.pushname,
    };
    assert.equal(name, 'WAWebCollections');
    return {Chat: {getModelsArray: () => [chat]}, Contact: {
      getModelsArray() { throw new Error('address-book enumeration is forbidden'); },
      find() { throw new Error('contact fetching is forbidden'); },
    }};
  }};
  t.after(() => { global.window = previous; });
  assert.equal(readChatMetadata('bro jo').matches[0].name, 'BroJo');
  assert.equal(readChatMetadata('MASRI').matches[0].name, 'BroJo');
  assert.equal(readChatMetadata('Bro').matches[0].kind, 'individual');
});

test('lookup hides raw identifiers and never exposes unrelated metadata', async () => {
  const {connection} = fixture(async () => ({matches: [{id: 'private-id@c.us', name: 'Ahmed', kind: 'individual',
    phone: 'private-phone', lastMessage: 'private-body'}], has_more: false}));
  const result = await connection.findChats('Ahmed');
  assert.equal(result.verified, true);
  assert.match(result.matches[0].ref, /^[a-f0-9]{24}$/);
  assert.equal(JSON.stringify(result).includes('private'), false);
  assert.equal((await connection.findChats('Ahmed')).matches[0].ref, result.matches[0].ref);
  ++connection.generation;
  assert.notEqual((await connection.findChats('Ahmed')).matches[0].ref, result.matches[0].ref);
});

test('disconnected, invalid and busy lookups cannot read metadata', async () => {
  let calls = 0;
  const {connection, client} = fixture(async () => { ++calls; return {matches: [], has_more: false}; });
  for (const query of ['', ' '.repeat(20), '*', 'x'.repeat(121), 'a\nprivate'])
    assert.equal((await connection.findChats(query)).code, 'invalid_query');
  connection.phase = 'stopped';
  assert.equal((await connection.findChats('Ahmed')).code, 'not_connected');
  connection.phase = 'connected'; connection.lookupBusy = true;
  assert.equal((await connection.findChats('Ahmed')).code, 'lookup_busy');
  connection.lookupBusy = false; client.getState = async () => 'TIMEOUT';
  assert.equal((await connection.findChats('Ahmed')).code, 'not_connected');
  assert.equal(calls, 0);
});

test('late metadata after connection changes is discarded, errors contain no private data', async () => {
  let finish;
  const {connection} = fixture(() => new Promise(resolve => { finish = resolve; }));
  const pending = connection.findChats('Ahmed');
  await new Promise(resolve => setImmediate(resolve));
  ++connection.generation;
  finish({matches: [{id: 'private', name: 'private', kind: 'individual'}], has_more: false});
  const result = await pending;
  assert.equal(result.code, 'connection_changed'); assert.deepEqual(result.matches, []);
  connection.lookupChats = async () => { throw new Error('private-phone-and-message'); };
  assert.ok(!JSON.stringify(await connection.findChats('Ahmed')).includes('private'));
});

test('lookup route is authenticated, bounded, body-validated and provides no messaging routes', async t => {
  const {connection} = fixture();
  const token = 'a'.repeat(64), instance = 'b'.repeat(32);
  const server = createServer(connection, token, instance);
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  const base = `http://127.0.0.1:${server.address().port}`;
  const headers = {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'};
  const send = (body, extra = {}) => fetch(base + '/chats/lookup', {method: 'POST', headers: {...headers, ...extra}, body});
  assert.equal((await send('{"query":"Ahmed"}', {Authorization: 'wrong'})).status, 403);
  assert.equal((await send('{"query":"Ahmed"}', {Origin: 'https://evil.invalid'})).status, 403);
  for (const body of ['{}', 'null', '{invalid', '{"query":"Ahmed","send":true}', JSON.stringify({query: 'x'.repeat(3000)})])
    assert.equal((await send(body)).status, 400);
  const result = await (await send('{"query":"Ahmed"}')).json();
  assert.equal(result.verified, true); assert.equal(result.instance, instance);
  assert.ok(!JSON.stringify(result).includes('private-id'));
  for (const route of ['/messages', '/send', '/chats/open', '/contacts'])
    assert.equal((await fetch(base + route, {method: 'POST', headers})).status, 404);
});

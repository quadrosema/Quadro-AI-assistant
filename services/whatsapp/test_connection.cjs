'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {EventEmitter} = require('node:events');
const {Connection, createServer} = require('./connection.cjs');

class FakeClient extends EventEmitter {
  constructor() {
    super(); this.calls = []; this.state = 'CONNECTED';
    this.browserProcess = {exitCode: null, signalCode: null};
    this.pupBrowser = {connected: true, process: () => this.browserProcess, close: async () => {
      this.calls.push('browser.close'); this.pupBrowser.connected = false; this.browserProcess.exitCode = 0;
    }};
    this.authStrategy = {destroy: async () => { this.calls.push('auth.destroy'); }};
  }
  async initialize() { this.calls.push('initialize'); }
  async getState() { this.calls.push('getState'); return this.state; }
  async destroy() { this.calls.push('destroy'); }
  async logout() {
    this.calls.push('logout'); await this.pupBrowser.close();
    assert.equal(this.pupBrowser.isConnected(), false);
  }
  sendMessage() { throw new Error('Messaging must never be called'); }
}
function fixture() {
  const clients = [], markers = [];
  let clock = 100000;
  const connection = new Connection({now: () => clock,
    makeClient: () => { const c = new FakeClient(); clients.push(c); return c; },
    encodeQR: async () => 'data:image/png;base64,cHJpdmF0ZS1xcg==', saveLinked: value => markers.push(value)});
  return {connection, clients, markers, advance: ms => { clock += ms; }};
}

test('QR is private, expires, clears on authentication and ready is verified', async () => {
  const {connection, clients, advance} = fixture();
  await connection.connect();
  clients[0].emit('qr', 'secret-qr-material');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(connection.snapshot().qr_available, true);
  assert.ok(!JSON.stringify(connection.snapshot()).includes('secret'));
  assert.ok(!JSON.stringify(connection.snapshot()).includes('png'));
  advance(45001);
  assert.equal(connection.snapshot().qr_available, false);
  clients[0].emit('authenticated');
  assert.equal(connection.snapshot().connected, false);
  assert.equal(connection.qr, null);
  clients[0].emit('ready');
  assert.equal(connection.snapshot().connected, true);
  assert.equal(connection.snapshot().saved_session, true);
  assert.equal(clients[0].listenerCount('message'), 0);
  assert.equal(clients[0].listenerCount('message_create'), 0);
});
test('stop preserves link, reconnect creates one client, logout removes link', async () => {
  const {connection, clients} = fixture();
  await connection.connect(); clients[0].emit('ready');
  assert.equal(await connection.connect(), false);
  assert.equal(clients.length, 1);
  assert.equal(await connection.stop(), true);
  assert.equal(connection.snapshot().saved_session, true);
  assert.deepEqual(clients[0].calls, ['initialize', 'browser.close', 'auth.destroy']);
  await connection.connect(); clients[1].emit('ready');
  assert.equal(await connection.stop(true), true);
  assert.equal(connection.snapshot().phase, 'logged_out');
  assert.equal(connection.snapshot().saved_session, false);
  assert.ok(clients[1].calls.includes('logout'));
});
test('late callbacks from a stopped browser cannot revive the connection', async () => {
  const {connection, clients} = fixture();
  await connection.connect(); await connection.stop();
  clients[0].emit('ready'); clients[0].emit('qr', 'old');
  assert.equal(connection.snapshot().phase, 'stopped');
  assert.equal(connection.qr, null);
});
test('expired live verification and failed checks do not claim connected', async () => {
  const {connection, clients, advance} = fixture();
  await connection.connect(); clients[0].emit('ready');
  advance(15001); assert.equal(connection.snapshot().connected, false);
  await connection.check(); assert.equal(connection.snapshot().connected, true);
  clients[0].state = 'TIMEOUT';
  await connection.check(); assert.equal(connection.snapshot().connected, false);
  assert.equal(connection.snapshot().phase, 'reconnecting');
});
test('authentication failure and remote logout are sanitized', async () => {
  const {connection, clients} = fixture();
  await connection.connect(); clients[0].emit('auth_failure', 'private phone and token');
  assert.equal(connection.snapshot().phase, 'auth_failed');
  assert.ok(!JSON.stringify(connection.snapshot()).includes('private'));
  clients[0].emit('disconnected', 'LOGOUT');
  assert.equal(connection.snapshot().saved_session, false);
});
test('unverified cleanup blocks a new client instead of overlapping browsers', async () => {
  const {connection, clients} = fixture();
  await connection.connect();
  clients[0].pupBrowser.close = async () => { throw new Error('private browser data'); };
  assert.equal(await connection.stop(), false);
  assert.equal(await connection.connect(), false);
  assert.equal(clients.length, 1);
  assert.equal(connection.snapshot().code, 'stop_unverified');
});
test('HTTP requires token and rejects browser origins, bodies and every message route', async t => {
  const {connection, clients} = fixture();
  const token = 'a'.repeat(64), instance = 'b'.repeat(32);
  const server = createServer(connection, token, instance);
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  const base = `http://127.0.0.1:${server.address().port}`;
  const headers = {Authorization: 'Bearer ' + token};
  assert.equal((await fetch(base + '/status')).status, 403);
  assert.equal((await fetch(base + '/status', {headers: {...headers, Origin: 'https://evil.invalid'}})).status, 403);
  assert.equal((await fetch(base + '/connect', {method: 'POST', headers, body: 'payload'})).status, 400);
  for (const path of ['/send', '/sendMessage', '/messages', '/contacts', '/chats'])
    assert.equal((await fetch(base + path, {method: 'POST', headers})).status, 404);
  assert.equal((await fetch(base + '/connect', {method: 'POST', headers})).status, 202);
  assert.equal(clients.length, 1);
  clients[0].emit('ready');
  const status = await (await fetch(base + '/status', {headers})).json();
  assert.equal(status.connected, true); assert.equal(status.instance, instance);
  assert.ok(!JSON.stringify(status).includes(token));
});
test('one pre-QR bootstrap TypeError gets a clean restart, never a retry loop', async () => {
  const clients = [];
  const connection = new Connection({makeClient: () => {
    const client = new FakeClient();
    client.initialize = async () => { client.calls.push('initialize'); throw new TypeError('private bootstrap details'); };
    clients.push(client); return client;
  }, encodeQR: async () => 'unused'});
  await connection.connect();
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(clients.length, 2);
  assert.deepEqual(clients[0].calls, ['initialize', 'browser.close', 'auth.destroy']);
  assert.equal(connection.snapshot().phase, 'error');
  assert.ok(!JSON.stringify(connection.snapshot()).includes('private'));
});
test('authentication or QR progress disables bootstrap retry', async () => {
  for (const event of ['qr', 'authenticated', 'ready']) {
    let reject;
    const client = new FakeClient();
    client.initialize = () => new Promise((_, r) => { reject = r; });
    let count = 0;
    const connection = new Connection({makeClient: () => { ++count; return client; }, encodeQR: async () => 'png'});
    await connection.connect(); client.emit(event, 'not logged'); reject(new TypeError('private'));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(count, 1);
  }
});
test('a manual stop during bootstrap cleanup cancels recovery', async () => {
  let release;
  const client = new FakeClient();
  client.initialize = async () => { throw new TypeError('bootstrap'); };
  const close = client.pupBrowser.close;
  client.pupBrowser.close = () => new Promise(resolve => { release = async () => { await close(); resolve(); }; });
  let count = 0;
  const connection = new Connection({makeClient: () => { ++count; return client; }, encodeQR: async () => ''});
  await connection.connect();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(await connection.stop(), false);
  release();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(count, 1);
  assert.equal(connection.snapshot().phase, 'stopped');
});

test('Puppeteer 25 cleanup closes the browser even when upstream destroy skips it', async () => {
  const {Client} = require('whatsapp-web.js');
  const {connection, clients} = fixture();
  await connection.connect(); clients[0].emit('ready');
  assert.equal(typeof clients[0].pupBrowser.isConnected, 'undefined');
  // Exercise the installed upstream implementation, then verify our stop avoids
  // that silent no-op and keeps the saved link while releasing the profile.
  await Client.prototype.destroy.call(clients[0]);
  assert.equal(clients[0].browserProcess.exitCode, null);
  assert.equal(await connection.stop(), true);
  assert.equal(clients[0].browserProcess.exitCode, 0);
  assert.equal(connection.snapshot().saved_session, true);
  assert.equal(await connection.connect(), true);
});

test('browser.close returning without a process exit cannot claim a clean stop', async () => {
  const {connection, clients} = fixture();
  await connection.connect();
  clients[0].pupBrowser.close = async () => {};
  assert.equal(await connection.stop(), false);
  assert.equal(connection.snapshot().code, 'stop_unverified');
  assert.equal(await connection.connect(), false);
});

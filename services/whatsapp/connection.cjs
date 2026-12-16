'use strict';
// Narrow metadata and reviewed-text sending; no incoming-message listeners/history API.
const http = require('node:http');
const crypto = require('node:crypto');
const {validSend, receipt, digestFor} = require('./reviewed_send.cjs');
const {outboundEvidence} = require('./send_compat.cjs');
const {parseAttachment, digestAttachment, attachmentEvidence, MAX_ATTACHMENT_BODY} = require('./attachment_send.cjs');

const PHASES = new Set(['stopped', 'starting', 'pairing', 'authenticated', 'connected',
  'reconnecting', 'disconnected', 'auth_failed', 'stopping', 'logged_out', 'error']);
const bounded = (promise, ms = 8000) => {
  let timer;
  return Promise.race([promise, new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('timeout')), ms);
  })]).finally(() => clearTimeout(timer));
};
function initializationCode(error) {
  const message = String(error?.message || '');
  if (/net::ERR_|navigation failed/i.test(message)) return 'network_error';
  if (/timeout/i.test(message)) return 'page_load_timeout';
  if (/failed to launch|executable.*not found|could not find chrome/i.test(message)) return 'browser_start_failed';
  if (/singleton|profile.*in use/i.test(message)) return 'profile_in_use';
  if (/setUserAgent/i.test(message)) return 'browser_user_agent_error';
  if (/puppeteer\.launch/i.test(message)) return 'browser_launch_api_error';
  if (/evaluateOnNewDocument/i.test(message)) return 'browser_injection_api_error';
  if (/reading '([a-zA-Z_]{1,32})'/.test(message)) return 'initialization_missing_property';
  return error?.name === 'TypeError' ? 'initialization_type_error' : 'initialization_failed';
}

class Connection {
  constructor({makeClient, encodeQR, lookupChats, unreadChats, readMessages, makeMedia, journal, saveLinked = () => {}, saved = false, now = Date.now}) {
    Object.assign(this, {makeClient, encodeQR, lookupChats, unreadChats, readMessages, makeMedia, journal, saveLinked, now});
    this.references = new Map();
    this.sendBusy = false;
    this.readBusy = false;
    this.lookupKey = crypto.randomBytes(32);
    this.lookupBusy = false;
    this.saved = saved;
    this.phase = 'stopped';
    this.code = '';
    this.client = null;
    this.generation = 0;
    this.qr = null;
    this.verifiedAt = 0;
    this.checking = false;
    this.busy = false;
    this.bootstrapRetries = 0;
    this.retrySuppressed = false;
  }
  marker(value) {
    this.saved = value;
    try { this.saveLinked(value); } catch { this.code = 'session_marker_failed'; }
  }
  snapshot() {
    return {protocol: 1, mode: this.journal ? 'reviewed_send' : 'read_only', phase: this.phase,
      message_reading: typeof this.readMessages === 'function',
      connected: this.phase === 'connected' && this.now() - this.verifiedAt < 15000,
      saved_session: this.saved,
      qr_available: Boolean(this.qr && this.now() - this.qr.at < 45000), code: this.code};
  }
  async connect(recovering = false) {
    if (this.client || this.busy) return false;
    if (!recovering) { this.bootstrapRetries = 0; this.retrySuppressed = false; }
    const generation = ++this.generation;
    this.phase = 'starting'; this.code = ''; this.qr = null;
    const active = () => generation === this.generation;
    let client;
    try {
      client = this.makeClient();
      this.client = client;
      client.on('qr', async value => {
        if (!active()) return;
        const revision = this.now();
        this.phase = 'pairing'; this.marker(false);
        this.qr = {at: revision, png: null};
        try {
          const png = await this.encodeQR(value);
          if (active() && this.qr?.at === revision) this.qr.png = png;
        } catch { if (active()) { this.phase = 'error'; this.code = 'qr_render_failed'; } }
      });
      client.on('authenticated', () => {
        if (active()) { this.phase = 'authenticated'; this.qr = null; }
      });
      client.on('ready', () => {
        if (active()) {
          this.phase = 'connected'; this.qr = null; this.verifiedAt = this.now(); this.marker(true);
        }
      });
      client.on('auth_failure', () => {
        if (active()) { this.phase = 'auth_failed'; this.code = 'authentication_failed'; this.qr = null; this.marker(false); }
      });
      client.on('disconnected', reason => {
        if (active()) {
          this.phase = 'disconnected'; this.qr = null; this.verifiedAt = 0;
          this.code = reason === 'LOGOUT' ? 'logged_out_remotely' : 'connection_lost';
          if (reason === 'LOGOUT') this.marker(false);
        }
      });
      client.on('change_state', state => {
        if (active() && this.phase === 'connected' && state !== 'CONNECTED') {
          this.phase = 'reconnecting'; this.verifiedAt = 0;
        }
      });
      Promise.resolve(client.initialize()).catch(async error => {
        if (!active()) return;
        // WhatsApp bootstrap occasionally races before the first QR/ready state.
        // One clean restart is allowed ONLY before any pairing/authentication
        // event; never overlap browsers or repeat post-authentication work.
        const recover = error?.name === 'TypeError' && this.phase === 'starting' && this.bootstrapRetries < 1;
        this.phase = 'error'; this.code = initializationCode(error); this.qr = null;
        if (recover) {
          ++this.bootstrapRetries;
          const stopped = await this.stop(false, false);
          if (stopped && !this.retrySuppressed && this.phase === 'stopped') await this.connect(true);
        }
      });
      return true;
    } catch {
      this.phase = 'error'; this.code = 'initialization_failed';
      return false;
    }
  }
  async check() {
    if (!this.client || this.checking || this.busy || !['connected', 'reconnecting'].includes(this.phase)) return;
    const generation = this.generation;
    this.checking = true;
    try {
      const state = await bounded(this.client.getState(), 3000);
      if (generation === this.generation) {
        this.phase = state === 'CONNECTED' ? 'connected' : 'reconnecting';
        this.verifiedAt = state === 'CONNECTED' ? this.now() : 0;
      }
    } catch {
      if (generation === this.generation) { this.phase = 'reconnecting'; this.verifiedAt = 0; }
    } finally { this.checking = false; }
  }
  async findChats(query) {
    const failure = code => ({status: 'error', verified: false, read_only: true,
      operation: 'chat_lookup', code, matches: [], has_more: false});
    if (typeof query !== 'string' || query.length > 120 || !query.trim()
        || /[\p{Cc}\p{Cf}]/u.test(query) || !/[\p{L}\p{N}]/u.test(query)) return failure('invalid_query');
    if (this.busy || this.lookupBusy || this.sendBusy || this.readBusy) return failure('lookup_busy');
    if (!this.client || !this.snapshot().connected) return failure('not_connected');
    if (!this.lookupChats) return failure('lookup_unavailable');
    const client = this.client, generation = this.generation;
    this.lookupBusy = true;
    try {
      // Verify at time of use; cached readiness is not permission to read a
      // disconnected/stopped client's data. Discard any late result after stop.
      if (await bounded(client.getState(), 2500) !== 'CONNECTED') return failure('not_connected');
      if (generation !== this.generation || this.busy) return failure('connection_changed');
      const result = await bounded(this.lookupChats(client, query.trim()), 5000);
      if (generation !== this.generation || !this.snapshot().connected || this.busy) return failure('connection_changed');
      if (!result || !Array.isArray(result.matches) || result.matches.length > 8
          || typeof result.has_more !== 'boolean') return failure('invalid_lookup');
      const matches = result.matches.map(item => {
        if (!item || typeof item.id !== 'string' || item.id.length > 180 || typeof item.name !== 'string'
            || !item.name.trim() || item.name.length > 160 || /[\p{Cc}\p{Cf}]/u.test(item.name)
            || !['individual', 'group'].includes(item.kind)) throw new Error('invalid_lookup');
        if (!/^[\w.-]+@(c\.us|lid|g\.us)$/.test(item.id)) throw new Error('invalid_id');
        const ref = crypto.createHmac('sha256', this.lookupKey).update(generation + '\0' + item.id).digest('hex').slice(0, 24);
        this.references.set(ref, {id: item.id, generation, expires: this.now() + 1800000});
        while (this.references.size > 1024) this.references.delete(this.references.keys().next().value);
        return {name: item.name, kind: item.kind, ref};
      });
      return {status: 'success', verified: true, read_only: true, operation: 'chat_lookup',
        code: '', matches, has_more: result.has_more};
    } catch {
      return failure('lookup_failed'); // Never leak exception text, IDs or profile data.
    } finally { this.lookupBusy = false; }
  }
  async listUnread(limit) {
    const failure = code => ({operation: 'unread_chats', status: 'error', verified: false,
      read_only: true, code, chats: [], total_chats: 0, has_more: false, incomplete: true});
    if (!Number.isInteger(limit) || limit < 1 || limit > 10) return failure('invalid_request');
    if (this.busy || this.lookupBusy || this.sendBusy || this.readBusy) return failure('busy');
    if (!this.client || !this.snapshot().connected) return failure('not_connected');
    if (!this.unreadChats) return failure('upgrade_required');
    const client = this.client, generation = this.generation;
    this.lookupBusy = true;
    try {
      if (await bounded(client.getState(), 2500) !== 'CONNECTED') return failure('not_connected');
      if (generation !== this.generation || this.busy) return failure('connection_changed');
      const data = await bounded(this.unreadChats(client, limit), 5000);
      if (generation !== this.generation || !this.snapshot().connected || this.busy) return failure('connection_changed');
      if (!data || !Array.isArray(data.chats) || data.chats.length > limit
          || !Number.isSafeInteger(data.total_chats) || data.total_chats < data.chats.length
          || typeof data.has_more !== 'boolean' || typeof data.incomplete !== 'boolean'
          || data.has_more !== (data.total_chats > data.chats.length)) return failure('invalid_unread');
      const chats = data.chats.map(c => {
        if (typeof c.name !== 'string' || !c.name.trim() || c.name.length > 160 || /[\p{Cc}\p{Cf}]/u.test(c.name)
            || !['individual', 'group'].includes(c.kind)
            || !(c.unread_count === null || Number.isSafeInteger(c.unread_count) && c.unread_count > 0)) throw new Error('invalid_unread');
        return {name: c.name, kind: c.kind, unread_count: c.unread_count};
      });
      return {operation: 'unread_chats', status: 'success', verified: true, read_only: true, code: '',
        chats, total_chats: data.total_chats, has_more: data.has_more, incomplete: data.incomplete};
    } catch { return failure('unread_unavailable'); }
    finally { this.lookupBusy = false; }
  }
  async readRecent(ref, limit, unreadOnly = false) {
    const failure = code => ({operation: 'message_read', status: 'error', verified: false,
      read_only: true, code, messages: []});
    if (typeof ref !== 'string' || !/^[a-f0-9]{24}$/.test(ref)
        || !Number.isInteger(limit) || limit < 1 || limit > 20 || typeof unreadOnly !== 'boolean') return failure('invalid_request');
    if (this.busy || this.lookupBusy || this.sendBusy || this.readBusy) return failure('busy');
    const target = this.references.get(ref);
    if (!target || target.generation !== this.generation || target.expires <= this.now()) return failure('stale_recipient');
    if (!this.client || !this.snapshot().connected) return failure('not_connected');
    if (!this.readMessages) return failure('upgrade_required');
    const client = this.client, generation = this.generation;
    this.readBusy = true;
    try {
      if (await bounded(client.getState(), 2500) !== 'CONNECTED') return failure('not_connected');
      if (generation !== this.generation || this.busy) return failure('connection_changed');
      const result = await bounded(this.readMessages(client, target.id, limit, unreadOnly), 8000);
      if (generation !== this.generation || !this.snapshot().connected || this.busy) return failure('connection_changed');
      if (!result || !Array.isArray(result.messages) || result.messages.length > limit
          || typeof result.history_limited !== 'boolean' || result.scope !== (unreadOnly ? 'unread_available' : 'recent_available')
          || result.requested_limit !== limit || JSON.stringify(result.messages).length > 4400) return failure('invalid_messages');
      if (unreadOnly && (!(result.unread_count === null || Number.isSafeInteger(result.unread_count) && result.unread_count >= 0)
          || result.selection_method !== 'unread_count_tail'
          || result.messages.length > Math.min(limit, result.unread_count || 0)
          || result.unread_count > result.messages.length && !result.history_limited)) return failure('invalid_messages');
      const messages = result.messages.map(m => {
        if (typeof m?.text !== 'string' || typeof m.from_me !== 'boolean' || typeof m.truncated !== 'boolean'
            || typeof m.type !== 'string' || !/^[a-z_]{1,20}$/.test(m.type)
            || !(m.timestamp === null || (Number.isSafeInteger(m.timestamp) && m.timestamp >= 0))) throw new Error('invalid_messages');
        if (unreadOnly && m.from_me) throw new Error('invalid_messages');
        return {text: m.text, from_me: m.from_me, timestamp: m.timestamp, type: m.type, truncated: m.truncated};
      });
      return {operation: 'message_read', status: 'success', verified: true, read_only: true, code: '',
        messages, history_limited: result.history_limited, requested_limit: limit, scope: result.scope,
        ...(unreadOnly ? {unread_count: result.unread_count, selection_method: result.selection_method} : {})};
    } catch (error) {
      return failure(unreadOnly && ['unread_changed', 'unread_boundary_unavailable', 'unread_count_unavailable'].includes(error?.message)
        ? error.message : 'read_failed');
    }
    finally { this.readBusy = false; }
  }
  async sendAttachment(body) { return this.sendReviewed(body, true); }
  async sendReviewed(body, attachment = false) {
    if (attachment ? !parseAttachment(body) : !validSend(body)) return receipt('invalid_request');
    if (attachment && !this.makeMedia) return receipt('upgrade_required');
    if (!this.journal) return receipt('upgrade_required');
    if (this.busy || this.lookupBusy || this.sendBusy || this.readBusy) return receipt('busy');
    const target = this.references.get(body.ref);
    if (!target || target.generation !== this.generation || target.expires <= this.now()) return receipt('stale_recipient');
    if (!this.client || !this.snapshot().connected) return receipt('not_connected');
    const client = this.client, generation = this.generation;
    this.sendBusy = true;
    let started = false;
    try {
      if (await bounded(client.getState(), 2500) !== 'CONNECTED'
          || generation !== this.generation || this.busy) return receipt('not_connected');
      const media = attachment ? this.makeMedia(body.attachment) : null;
      const digest = attachment ? digestAttachment(body) : digestFor(body);
      const claim = this.journal.claim(body.operation_id, digest);
      if (claim !== 'new') return receipt(claim, {replayed: true, attempted: false});
      // Never re-enter after claim, even on exception, timeout, shutdown or restart.
      const options = {sendSeen: false, linkPreview: false, parseVCards: false, waitUntilMsgSent: false};
      if (attachment) Object.assign(options, {caption: body.caption, sendMediaAsDocument: body.attachment.kind === 'document'});
      const sending = Promise.resolve().then(() => client.sendMessage(target.id, attachment ? media : body.text, options));
      started = true;
      try {
        const message = await bounded(sending, attachment ? 45000 : 12000);
        const diagnostic = attachment ? attachmentEvidence(message, body) : outboundEvidence(message, body.text);
        if (diagnostic !== 'outbound_receipt_checked') return receipt('outcome_unknown', {attempted: true, diagnostic});
        try { this.journal.accepted(body.operation_id, digest); }
        catch { return receipt('outcome_unknown', {attempted: true, diagnostic: 'journal_write_failed'}); }
        return receipt('accepted', {attempted: true, diagnostic});
      } catch (error) { return receipt('outcome_unknown', {attempted: true,
        diagnostic: error?.message === 'timeout' ? 'provider_deadline' : 'provider_error'}); }
      finally {
        // A deadline cannot cancel a WhatsApp send. Block competing operations
        // until the underlying call settles; the journal already blocks retries.
        sending.finally(() => { this.sendBusy = false; }).catch(() => {});
      }
    } catch { return receipt('journal_or_connection_failed'); }
    finally {
      // Once a send was claimed, its promise owns sendBusy until settled.
      // Preflight exits never started a send.
      if (!started) this.sendBusy = false;
    }
  }
  async stop(logout = false, suppressRetry = true) {
    if (suppressRetry) this.retrySuppressed = true;
    if (this.busy || this.sendBusy) return false;
    if (logout && this.phase !== 'connected') { this.code = 'connect_before_logout'; return false; }
    this.busy = true;
    const client = this.client;
    ++this.generation; this.references.clear(); this.qr = null; this.verifiedAt = 0; this.phase = 'stopping';
    try {
      if (client) {
        const deadline = Date.now() + 5000;
        while (!client.pupBrowser && Date.now() < deadline) await new Promise(r => setTimeout(r, 50));
        const browser = client.pupBrowser;
        if (!browser) throw new Error('launch_not_settled');
        const process = browser.process?.();
        if (logout) {
          // whatsapp-web.js still calls isConnected() after logout; Puppeteer
          // 25 exposes connected instead. Scope compatibility to this browser.
          if (typeof browser.isConnected !== 'function' && typeof browser.connected === 'boolean') {
            browser.isConnected = () => browser.connected;
          }
          await bounded(client.logout(), 12000);
          this.marker(false);
        } else {
          // Do not use Client.destroy(): with Puppeteer 25 its optional
          // isConnected() check silently skips browser.close(). Closing the
          // browser directly preserves LocalAuth; destroy() on the auth strategy
          // is cleanup only, unlike logout(), which removes the saved link.
          await bounded(browser.close(), 8000);
          await bounded(client.authStrategy.destroy(), 3000);
        }
        if (process) {
          const exited = () => process.exitCode !== null || process.signalCode !== null;
          const deadline = Date.now() + 2000;
          while (!exited() && Date.now() < deadline) await new Promise(r => setTimeout(r, 25));
          if (!exited()) throw new Error('browser_still_running');
        }
      }
      this.client = null; this.phase = logout ? 'logged_out' : 'stopped'; this.code = '';
      return true;
    } catch {
      this.phase = 'error'; this.code = logout ? 'logout_unverified' : 'stop_unverified';
      return false;
    } finally { this.busy = false; }
  }
}

function createServer(connection, token, instance, {onShutdown = () => {}} = {}) {
  const expected = Buffer.from('Bearer ' + token);
  const server = http.createServer(async (req, res) => {
    const reply = (status, value) => {
      res.writeHead(status, {'Content-Type': 'application/json', 'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff'});
      res.end(JSON.stringify(value));
    };
    const authorization = Buffer.from(req.headers.authorization || '');
    const allowed = authorization.length === expected.length && crypto.timingSafeEqual(authorization, expected);
    if (!allowed || req.headers.origin || req.headers.referer || req.headers.host !== `127.0.0.1:${server.address().port}`) {
      reply(403, {error: 'access_denied'}); req.resume(); return;
    }
    const lookup = req.method === 'POST' && req.url === '/chats/lookup';
    const unread = req.method === 'POST' && req.url === '/chats/unread';
    const send = req.method === 'POST' && req.url === '/drafts/send';
    const attachment = req.method === 'POST' && req.url === '/attachments/send';
    const read = req.method === 'POST' && req.url === '/messages/recent';
    if (!lookup && !send && !read && !attachment && !unread && (req.headers['transfer-encoding'] || Number(req.headers['content-length'] || 0) !== 0)) {
      reply(400, {error: 'body_not_allowed'}); req.resume(); return;
    }
    try {
      if (unread) {
        let body;
        try {
          if (req.headers['content-type'] !== 'application/json') throw new Error('content_type');
          body = await lookupBody(req);
          if (!body || Array.isArray(body) || Object.keys(body).length !== 1 || !Number.isInteger(body.limit)) throw new Error('body');
        } catch { reply(400, {error: 'invalid_unread_request'}); req.resume(); return; }
        reply(200, {protocol: 1, instance, ...await connection.listUnread(body.limit)});
      } else if (attachment) {
        let body;
        try {
          if (req.headers['content-type'] !== 'application/json') throw new Error('content_type');
          body = await lookupBody(req, MAX_ATTACHMENT_BODY, 10000);
          if (!parseAttachment(body)) throw new Error('body');
        } catch { reply(400, {error: 'invalid_attachment_request'}); req.resume(); return; }
        reply(200, {protocol: 1, instance, ...await connection.sendAttachment(body)});
      } else if (read) {
        let body;
        try {
          if (req.headers['content-type'] !== 'application/json') throw new Error('content_type');
          body = await lookupBody(req);
          if (!body || Array.isArray(body) || !Object.hasOwn(body, 'ref') || !Object.hasOwn(body, 'limit')
              || Object.keys(body).some(k => !['ref', 'limit', 'unread_only'].includes(k))
              || Object.hasOwn(body, 'unread_only') && typeof body.unread_only !== 'boolean') throw new Error('body');
        } catch { reply(400, {error: 'invalid_read_request'}); req.resume(); return; }
        reply(200, {protocol: 1, instance, ...await connection.readRecent(body.ref, body.limit, body.unread_only || false)});
      } else if (send) {
        let body;
        try {
          if (req.headers['content-type'] !== 'application/json') throw new Error('content_type');
          body = await lookupBody(req, 16384);
          if (!validSend(body)) throw new Error('body');
        } catch { reply(400, {error: 'invalid_send_request'}); req.resume(); return; }
        reply(200, {protocol: 1, instance, ...await connection.sendReviewed(body)});
      } else if (lookup) {
        let body;
        try {
          if (req.headers['content-type'] !== 'application/json') throw new Error('content_type');
          body = await lookupBody(req);
          if (!body || Array.isArray(body) || Object.keys(body).length !== 1 || !Object.hasOwn(body, 'query')) throw new Error('body');
        } catch { reply(400, {error: 'invalid_lookup_request'}); req.resume(); return; }
        reply(200, {protocol: 1, instance, ...await connection.findChats(body.query)});
      } else if (req.method === 'GET' && req.url === '/status') {
        reply(200, {...connection.snapshot(), instance});
      } else if (req.method === 'GET' && req.url === '/qr') {
        const qr = connection.snapshot().qr_available && connection.qr?.png;
        reply(200, {instance, png: qr || null});
      } else if (req.method === 'POST' && req.url === '/connect') {
        const accepted = await connection.connect();
        reply(accepted ? 202 : 409, {accepted});
      } else if (req.method === 'POST' && ['/stop', '/logout', '/shutdown'].includes(req.url)) {
        connection.retrySuppressed = true;
        const logout = req.url === '/logout';
        if (connection.busy || connection.sendBusy || (logout && connection.phase !== 'connected')) {
          reply(409, {error: 'not_ready'}); return;
        }
        const operation = connection.stop(logout);
        reply(202, {accepted: true});
        if (req.url === '/shutdown') operation.finally(onShutdown);
      } else reply(404, {error: 'unsupported_operation'});
    } catch { reply(500, {error: 'operation_failed'}); }
  });
  server.requestTimeout = 15000;
  server.headersTimeout = 5000;
  return server;
}

function lookupBody(req, maxBytes = 2048, timeout = 2000) {
  return new Promise((resolve, reject) => {
    const chunks = []; let size = 0;
    const finish = (error, value) => {
      clearTimeout(timer); req.off('data', data); req.off('end', end);
      req.off('error', failed); req.off('aborted', failed);
      error ? reject(error) : resolve(value);
    };
    const failed = () => finish(new Error('request_failed'));
    const data = chunk => {
      size += chunk.length;
      if (size > maxBytes) { finish(new Error('too_large')); req.resume(); }
      else chunks.push(chunk);
    };
    const end = () => {
      try { finish(null, JSON.parse(Buffer.concat(chunks).toString('utf8'))); }
      catch { finish(new Error('invalid_json')); }
    };
    const timer = setTimeout(failed, timeout);
    req.on('data', data); req.once('end', end); req.once('error', failed); req.once('aborted', failed);
  });
}

module.exports = {Connection, createServer, PHASES};

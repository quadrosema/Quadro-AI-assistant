'use strict';
// Durable at-most-once intent journal. No bodies, names, chat IDs or tokens on disk.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

class SendJournal {
  constructor(root) { this.root = root; }
  claim(id, digest) {
    fs.mkdirSync(this.root, {recursive: true});
    const file = path.join(this.root, id + '.json');
    let fd;
    try { fd = fs.openSync(file, 'wx'); }
    catch (error) {
      if (error.code !== 'EEXIST') throw error;
      const old = JSON.parse(fs.readFileSync(file, 'utf8'));
      if (old.digest !== digest) return 'conflict';
      return old.state === 'accepted' ? 'accepted' : 'outcome_unknown';
    }
    try {
      fs.writeFileSync(fd, JSON.stringify({digest, state: 'outcome_unknown'}));
      fs.fsyncSync(fd); // Persist BEFORE calling WhatsApp, including across a crash.
    } finally { fs.closeSync(fd); }
    return 'new';
  }
  accepted(id, digest) {
    const temp = path.join(this.root, id + '.tmp');
    const fd = fs.openSync(temp, 'wx');
    try { fs.writeFileSync(fd, JSON.stringify({digest, state: 'accepted'})); fs.fsyncSync(fd); }
    finally { fs.closeSync(fd); }
    fs.renameSync(temp, path.join(this.root, id + '.json'));
  }
}

function validSend(body) {
  return body && !Array.isArray(body) && Object.keys(body).length === 3
    && /^[a-f0-9]{32}$/.test(body.operation_id || '')
    && /^[a-f0-9]{24}$/.test(body.ref || '') && typeof body.text === 'string'
    && body.text.trim() && [...body.text].length <= 2000
    && !/[\p{Cc}]/u.test(body.text.replace(/[\r\n\t]/g, ''));
}
function receipt(code, extra = {}) {
  return {operation: 'reviewed_send', code, status: code === 'accepted' ? 'success' : 'error',
    verified: code === 'accepted', delivery_verified: false, ...extra};
}
function digestFor(body) {
  return crypto.createHash('sha256').update(JSON.stringify([body.ref, body.text])).digest('hex');
}

module.exports = {SendJournal, validSend, receipt, digestFor};

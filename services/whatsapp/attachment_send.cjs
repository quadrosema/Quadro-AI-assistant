'use strict';
const crypto = require('node:crypto');
const {outboundEvidence} = require('./send_compat.cjs');
const MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024;
const MAX_ATTACHMENT_BODY = 4 * Math.ceil(MAX_ATTACHMENT_BYTES / 3) + 16384;
const keys = (value, expected) => value && typeof value === 'object' && !Array.isArray(value)
  && Object.keys(value).sort().join(',') === [...expected].sort().join(',');

function parseAttachment(body) {
  if (!keys(body, ['ref', 'operation_id', 'caption', 'attachment'])
      || !/^[a-f0-9]{24}$/.test(body.ref || '') || !/^[a-f0-9]{32}$/.test(body.operation_id || '')
      || typeof body.caption !== 'string' || [...body.caption].length > 1000
      || /[\p{Cc}]/u.test(body.caption.replace(/[\r\n\t]/g, ''))) return null;
  const a = body.attachment;
  if (!keys(a, ['name', 'mime_type', 'kind', 'size_bytes', 'sha256', 'data'])
      || typeof a.name !== 'string' || !a.name.trim() || a.name.length > 255
      || /[\\/:<>"|?*\p{Cc}]/u.test(a.name) || ['.', '..'].includes(a.name)
      || typeof a.mime_type !== 'string' || !/^[a-z0-9.+-]+\/[a-z0-9.+-]+$/i.test(a.mime_type)
      || !['document', 'photo'].includes(a.kind) || !Number.isSafeInteger(a.size_bytes)
      || a.size_bytes < 1 || a.size_bytes > MAX_ATTACHMENT_BYTES
      || !/^[a-f0-9]{64}$/.test(a.sha256 || '') || typeof a.data !== 'string'
      || a.data.length !== 4 * Math.ceil(a.size_bytes / 3)) return null;
  const bytes = Buffer.from(a.data, 'base64');
  if (bytes.length !== a.size_bytes || bytes.toString('base64') !== a.data
      || crypto.createHash('sha256').update(bytes).digest('hex') !== a.sha256) return null;
  if (a.kind === 'photo') {
    const header = {'image/png': bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10])),
      'image/jpeg': bytes.subarray(0, 3).equals(Buffer.from([255, 216, 255])),
      'image/webp': bytes.subarray(0, 4).toString() === 'RIFF' && bytes.subarray(8, 12).toString() === 'WEBP',
      'image/gif': ['GIF87a', 'GIF89a'].includes(bytes.subarray(0, 6).toString())};
    if (!header[a.mime_type]) return null;
  }
  return bytes;
}

function digestAttachment(body) {
  const a = body.attachment;
  return crypto.createHash('sha256').update(JSON.stringify(['attachment-v1', body.ref, body.caption,
    a.name, a.mime_type, a.kind, a.size_bytes, a.sha256])).digest('hex');
}

function attachmentEvidence(message, body) {
  const base = outboundEvidence(message, body.caption);
  if (base !== 'outbound_receipt_checked') return base;
  if (message.hasMedia !== true) return 'media_missing';
  if (message.type !== (body.attachment.kind === 'photo' ? 'image' : 'document')) return 'media_type_mismatch';
  if (body.attachment.kind === 'document' && message._data?.filename !== body.attachment.name) return 'media_filename_mismatch';
  return 'outbound_receipt_checked';
}

module.exports = {parseAttachment, digestAttachment, attachmentEvidence, MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_BODY};

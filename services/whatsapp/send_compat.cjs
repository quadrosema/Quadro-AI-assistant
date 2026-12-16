'use strict';
const vm = require('node:vm');

// Backport only the two outbound receipt fixes from wwebjs#201832. Compile
// trusted, pinned LOCAL SDK source before Client captures LoadUtils; never eval
// downloaded/page-provided source and never modify node_modules on disk.
function patchedUtils(original) {
  let source = Function.prototype.toString.call(original);
  const replacements = [
    ['.Msg.get(newMsgKey._serialized)', '.Msg.get(newMsgKey._serialized || newMsgKey.$1)'],
    ['const msg = message.serialize();', `const msg = message.serialize();
        if (msg.id && msg.id._serialized == null && typeof msg.id.$1 === 'string') {
            msg.id = {...msg.id, _serialized: msg.id.$1};
        }`],
    ['        // Bot\'s won\'t reply if canonicalUrl is set (linking)',
      '        delete message.__x_id; // MediaData internals must not shadow the outgoing message ID.\n\n        // Bot\'s won\'t reply if canonicalUrl is set (linking)'],
  ];
  for (const [before, after] of replacements) {
    if (source.split(before).length !== 2) throw new Error('unsupported_send_receipt_source');
    source = source.replace(before, after);
  }
  return vm.runInThisContext('(' + source + ')', {filename: 'jarvis-whatsapp-send-compat.js'});
}

function installSendCompatibility() {
  const sdk = require('whatsapp-web.js/package.json');
  if (sdk.version !== '1.34.7') throw new Error('unsupported_send_receipt_version');
  const injected = require('whatsapp-web.js/src/util/Injected/Utils');
  injected.LoadUtils = patchedUtils(injected.LoadUtils);
}

function outboundEvidence(message, text) {
  if (!message) return 'missing_message';
  if (message.id?.fromMe !== true) return 'outgoing_identity_missing';
  if (typeof message.id._serialized !== 'string' || !message.id._serialized) return 'message_id_missing';
  if (message.body !== text) return 'body_mismatch';
  return 'outbound_receipt_checked';
}

module.exports = {patchedUtils, installSendCompatibility, outboundEvidence};

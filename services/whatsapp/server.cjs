'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {Connection, createServer} = require('./connection.cjs');
const {readChatMetadata} = require('./chat_lookup.cjs');
const {SendJournal} = require('./reviewed_send.cjs');
const {readRecentMessages} = require('./message_reader.cjs');
const {readUnreadChats} = require('./unread_chats.cjs');

// No third-party console output: exceptions can contain QR/session data or IDs.
console.log = console.warn = console.error = console.info = console.debug = () => {};
process.on('unhandledRejection', () => {});
const token = process.env.JARVIS_WA_TOKEN;
const instance = process.env.JARVIS_WA_INSTANCE;
const root = process.env.JARVIS_WA_ROOT;
const executablePath = process.env.JARVIS_WA_BROWSER;
if (!/^[a-f0-9]{64}$/.test(token || '') || !/^[a-f0-9]{32}$/.test(instance || '') || !root || !executablePath) process.exit(2);

// Must run before Client.js destructures LoadUtils during require().
require('./send_compat.cjs').installSendCompatibility();
const {Client, LocalAuth, MessageMedia} = require('whatsapp-web.js');
const QR = require('qrcode');
const marker = path.join(root, 'linked.json');
let saved = false;
try { saved = JSON.parse(fs.readFileSync(marker, 'utf8')).linked === true; } catch {}
const browserEnv = {};
for (const [key, value] of Object.entries(process.env)) {
  if (['PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'USERPROFILE', 'LOCALAPPDATA',
    'APPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'HOMEDRIVE', 'HOMEPATH'].includes(key.toUpperCase())) browserEnv[key] = value;
}
const connection = new Connection({saved,
  journal: new SendJournal(path.join(root, 'send-journal')),
  makeMedia: a => new MessageMedia(a.mime_type, a.data, a.name, a.size_bytes),
  lookupChats: (client, query) => client.pupPage.evaluate(readChatMetadata, query, 8),
  readMessages: (client, id, limit, unreadOnly) => client.pupPage.evaluate(readRecentMessages, id, limit, unreadOnly),
  unreadChats: (client, limit) => client.pupPage.evaluate(readUnreadChats, limit),
  saveLinked: linked => {
    const temp = marker + '.tmp'; fs.writeFileSync(temp, JSON.stringify({linked})); fs.renameSync(temp, marker);
  },
  encodeQR: value => QR.toDataURL(value, {width: 360, margin: 3, errorCorrectionLevel: 'M'}),
  makeClient: () => new Client({
    authStrategy: new LocalAuth({clientId: 'jarvis', dataPath: path.join(root, 'auth')}),
    puppeteer: {headless: true, executablePath, env: browserEnv,
      protocolTimeout: 60000, args: ['--disable-notifications', '--no-first-run', '--no-default-browser-check']},
    webVersionCache: {type: 'local', path: path.join(root, 'cache')},
    takeoverOnConflict: false, authTimeoutMs: 60000, qrMaxRetries: 5,
  }),
});
const timer = setInterval(() => connection.check(), 5000);
const server = createServer(connection, token, instance, {onShutdown: () => {
  clearInterval(timer); server.close(() => process.exit(0));
}});
server.listen(0, '127.0.0.1', () => {
  // Port/instance are public metadata. The token and QR are never on stdout.
  process.stdout.write(JSON.stringify({port: server.address().port, instance}) + '\n');
});
server.on('error', () => process.exit(3));

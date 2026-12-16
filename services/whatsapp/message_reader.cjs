'use strict';

// Runs only in the dedicated hidden page, for ONE resolved existing chat.
// Deliberately avoids chat/message serialization, sendSeen, UI navigation,
// media downloads and enumeration of other chats' message collections.
async function readRecentMessages(chatId, limit, unreadOnly = false) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 20) throw new Error('invalid_limit');
  if (typeof unreadOnly !== 'boolean') throw new Error('invalid_unread');
  const collection = window.require('WAWebCollections').Chat;
  const chat = collection.get(chatId);
  if (!chat) throw new Error('messages_unavailable');
  if (unreadOnly && chat.isLocked === true) throw new Error('unread_boundary_unavailable');
  const key = value => value?._serialized || value?.$1;
  const unreadCount = unreadOnly ? chat.unreadCount : null;
  const anchor = unreadOnly ? key(chat.lastReceivedKey) : null;
  if (unreadOnly && (!Number.isSafeInteger(unreadCount) || unreadCount < -1)) throw new Error('unread_count_unavailable');
  const envelope = messages => ({messages, history_limited: unreadCount > messages.length,
    scope: 'unread_available', requested_limit: limit, unread_count: unreadCount === -1 ? null : unreadCount,
    selection_method: 'unread_count_tail'});
  // -1 is a manual unread flag, not evidence that any particular message is unread.
  if (unreadOnly && unreadCount <= 0) return envelope([]);
  if (unreadOnly && !anchor) throw new Error('unread_boundary_unavailable');
  if (!chat.msgs || typeof chat.msgs.getModelsArray !== 'function') throw new Error('messages_unavailable');
  const wanted = unreadOnly ? Math.min(limit, unreadCount) : limit;
  const supported = new Set(['chat', 'image', 'video', 'audio', 'ptt', 'document', 'sticker',
    'location', 'vcard', 'multi_vcard', 'revoked', 'poll_creation']);
  const eligible = msg => !msg.isNotification;
  let models = chat.msgs.getModelsArray().filter(eligible);
  models.sort((a, b) => (Number(a.t) || 0) - (Number(b.t) || 0));
  // Match SDK fetchMessages' history-loading mechanism, but cap it at ONE page.
  // No open-chat/seen operation is involved. Linked-device history can be partial.
  let historyLimited = false;
  const incomingThroughAnchor = list => {
    const index = list.findIndex(m => key(m.id) === anchor);
    if (index < 0 || list.slice(index + 1).some(m => m.id?.fromMe === false)) return [];
    return list.slice(0, index + 1).filter(m => m.id?.fromMe === false);
  };
  if (unreadOnly ? incomingThroughAnchor(models).length < wanted : models.length < limit) {
    try {
      const loaded = await window.require('WAWebChatLoadMessages').loadEarlierMsgs({chat});
      const key = msg => msg.id?._serialized || msg.id?.$1 || msg;
      const seen = new Set(models.map(key));
      for (const msg of loaded || []) if (eligible(msg) && !seen.has(key(msg))) { models.push(msg); seen.add(key(msg)); }
    } catch { historyLimited = true; }
  }
  models.sort((a, b) => (Number(a.t) || 0) - (Number(b.t) || 0));
  if (unreadOnly && (chat.unreadCount !== unreadCount || key(chat.lastReceivedKey) !== anchor)) throw new Error('unread_changed');
  const candidates = unreadOnly ? incomingThroughAnchor(models) : models;
  if (unreadOnly && candidates.length < wanted) throw new Error('unread_boundary_unavailable');
  const chosen = candidates.slice(-wanted);
  let budget = 3000;
  const messages = chosen.map(msg => {
    const type = msg.type;
    const hidden = type === 'revoked' || msg.isViewOnce === true || !supported.has(type);
    const raw = !hidden && typeof msg.body === 'string' ? msg.body : '';
    const characters = [...raw.replace(/[\p{Cc}]/gu, c => '\n\r\t'.includes(c) ? c : '')];
    const text = characters.slice(0, Math.min(1000, budget)).join('');
    budget -= [...text].length;
    return {from_me: msg.id?.fromMe === true, timestamp: Number.isSafeInteger(msg.t) && msg.t >= 0 ? msg.t : null,
      type: hidden ? 'unavailable' : type, text, truncated: characters.length > [...text].length};
  });
  // Keep the COMPLETE envelope comfortably inside Jarvis's 6k evidence limit.
  // Truncation is explicit; never chop JSON or imply full chat history was read.
  while (JSON.stringify(messages).length > 4400) {
    const longest = messages.reduce((a, b) => a.text.length >= b.text.length ? a : b);
    if (!longest.text) break;
    longest.text = [...longest.text].slice(0, Math.floor([...longest.text].length / 2)).join('');
    longest.truncated = true;
  }
  if (unreadOnly) return envelope(messages);
  return {messages, history_limited: historyLimited || messages.length < limit,
    scope: 'recent_available', requested_limit: limit};
}

module.exports = {readRecentMessages};

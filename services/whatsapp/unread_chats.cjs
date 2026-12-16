'use strict';
// Name/count metadata from already-synced Chat models only. No message collection,
// serialization, opening, read-state updates or contact enumeration.
function readUnreadChats(limit = 8) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 10) throw new Error('invalid_limit');
  const collection = window.require('WAWebCollections').Chat;
  const getters = window.require('WAWebContactGetters');
  if (typeof collection?.getModelsArray !== 'function') throw new Error('unread_unavailable');
  const display = value => String(value || '').replace(/[\p{Cc}\p{Cf}]/gu, '')
    .replace(/\s+/gu, ' ').trim().slice(0, 160);
  const models = collection.getModelsArray(), found = new Map();
  let skipped = 0;
  for (const chat of models.slice(0, 5000)) {
    const id = chat.id?._serialized;
    if (typeof id !== 'string' || !/^[\w.-]+@(c\.us|lid|g\.us)$/.test(id) || chat.isLocked === true) continue;
    const count = chat.unreadCount;
    if (!Number.isSafeInteger(count) || count < -1) { skipped++; continue; }
    if (count === 0) continue;
    const group = id.endsWith('@g.us'), contact = chat.contact;
    const name = display(group ? chat.formattedTitle || chat.name :
      (contact && getters.getName(contact)) || contact?.name || (contact && getters.getShortName(contact))
      || (contact && getters.getPushname(contact)) || chat.formattedTitle || chat.name);
    if (!name) { skipped++; continue; }
    found.set(id, {name, kind: group ? 'group' : 'individual', unread_count: count === -1 ? null : count});
  }
  const chats = [...found.values()].sort((a, b) => (b.unread_count || 0) - (a.unread_count || 0)
    || a.name.localeCompare(b.name));
  return {chats: chats.slice(0, limit), total_chats: chats.length, has_more: chats.length > limit,
    incomplete: skipped > 0 || models.length > 5000};
}

module.exports = {readUnreadChats};

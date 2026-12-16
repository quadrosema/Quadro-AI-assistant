'use strict';

// Runs inside the dedicated WhatsApp page. Read ONLY names, chat kind and IDs
// needed for opaque local references. Never serialize chats/getChats(): upstream
// serialization includes last-message data. Do not fetch, open or mark a chat read.
function readChatMetadata(query, limit = 8) {
  const normalize = value => String(value || '').normalize('NFKD')
    .replace(/\p{M}/gu, '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  const display = value => String(value || '').replace(/[\p{Cc}\p{Cf}]/gu, '')
    .replace(/\s+/gu, ' ').trim().slice(0, 160);
  const collection = window.require('WAWebCollections').Chat;
  const contactNames = window.require('WAWebContactGetters');
  if (typeof collection?.getModelsArray !== 'function') throw new Error('chat_metadata_unavailable');
  const needle = normalize(query);
  const compact = value => normalize(value).replace(/ /g, '');
  const wanted = compact(query);
  if (!needle) throw new Error('invalid_query');
  const found = new Map();
  for (const chat of collection.getModelsArray()) {
    const id = chat.id?._serialized;
    if (typeof id !== 'string' || !/@(c\.us|lid|g\.us)$/.test(id)) continue;
    // Modern Web can keep a numeric/stale formattedTitle while the saved name
    // lives on the chat's already-attached Contact model. Inspect its name
    // getters only; never enumerate/fetch contacts or serialize their records.
    const contact = chat.contact;
    const savedName = contact && contactNames.getName(contact);
    const shortName = contact && contactNames.getShortName(contact);
    const profileName = contact && contactNames.getPushname(contact);
    const aliases = [savedName, contact?.name, shortName, contact?.shortName,
      profileName, contact?.pushname, chat.formattedTitle, chat.name].map(display).filter(Boolean);
    if (!aliases.some(name => compact(name).includes(wanted))) continue;
    const name = id.endsWith('@g.us') ? display(chat.formattedTitle || chat.name || aliases[0]) : aliases[0];
    if (!name) continue;
    found.set(id, {id, name, kind: id.endsWith('@g.us') ? 'group' : 'individual'});
  }
  const ordered = [...found.values()].sort((a, b) => {
    const exact = Number(normalize(b.name) === needle) - Number(normalize(a.name) === needle);
    return exact || a.name.localeCompare(b.name) || a.id.localeCompare(b.id);
  });
  return {matches: ordered.slice(0, limit), has_more: ordered.length > limit};
}

module.exports = {readChatMetadata};

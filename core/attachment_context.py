"""Loop-owned SQLite adapters; expose only scoped metadata until content is asked for."""
MAX_CATALOG_ITEMS = 40


def providers(store):
    def key(session_id):
        if not session_id.startswith('chat_'):
            raise ValueError('Saved attachments require a GUI conversation')
        return session_id[5:]

    async def catalog(session_id, request_id, goal):
        rows = store.attachment_catalog(key(session_id), request_id)
        # Keep explicit filename matches even when they are older than the recent
        # inventory. Full history remains available in the user-facing picker.
        matches = [r for r in rows if r['name'].casefold() in goal.casefold()]
        selected = []
        seen = set()
        for row in matches + rows:
            if row['id'] not in seen:
                seen.add(row['id'])
                selected.append({**row, 'name': row['name'][:200], 'message': row['message'][:160]})
            if len(selected) == MAX_CATALOG_ITEMS:
                break
        return {'files': selected, 'total': len(rows), 'omitted': max(0, len(rows) - len(selected))}

    async def load(session_id, request_id, ids):
        return store.load_attachments(key(session_id), ids, request_id)

    return catalog, load

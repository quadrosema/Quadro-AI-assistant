"""Short-lived provider health, never a cache of research facts.

Engine names/capabilities come from the configured SearXNG instance. Cooldowns
are scoped to that endpoint and use a monotonic clock. No provider is enabled
or contacted outside that instance, and CAPTCHA handling is simply backoff.
"""
import re
import time
from threading import Lock


class SearchRecovery:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._catalogs = {}
        self._failures = {}
        self._services = {}
        self._lock = Lock()

    def reset(self):
        with self._lock:
            self._catalogs.clear()
            self._failures.clear()
            self._services.clear()

    def catalog(self, endpoint):
        with self._lock:
            saved = self._catalogs.get(endpoint)
            return saved[1] if saved and saved[0] > self.clock() else None

    def remember_catalog(self, endpoint, data):
        if not isinstance(data, dict) or not isinstance(data.get('engines'), list):
            raise ValueError('SearXNG engine catalog is invalid; check the local service /config endpoint.')
        engines = []
        for entry in data['engines'][:400]:
            if not isinstance(entry, dict):
                continue
            name, categories = entry.get('name'), entry.get('categories')
            if not isinstance(name, str) or not re.fullmatch(r'[\w .-]{1,70}', name):
                continue
            if not isinstance(categories, list):
                continue
            engines.append({'name': name, 'enabled': entry.get('enabled') is True,
                            'categories': [c for c in categories if isinstance(c, str)],
                            'shortcut': entry.get('shortcut')})
        if not engines:
            raise ValueError('SearXNG returned no usable engine catalog.')
        with self._lock:
            # Do not accumulate endpoints indefinitely in a long-running app.
            if len(self._catalogs) >= 8 and endpoint not in self._catalogs:
                oldest = next(iter(self._catalogs))
                self._catalogs.pop(oldest, None)
                self._services.pop(oldest, None)
                self._failures = {key: value for key, value in self._failures.items() if key[0] != oldest}
            self._catalogs[endpoint] = (self.clock() + 600, engines)
        return engines

    def select(self, endpoint, catalog, category, specialist=None):
        pool = [e['name'] for e in catalog if (e['name'] == specialist if specialist else
                e['enabled'] and category in e['categories'])]
        with self._lock:
            now = self.clock()
            avoided = [name for name in pool if self._failures.get((endpoint, name), (0, 0))[0] > now]
            selected = [name for name in pool if name not in avoided][:8]
            retry = min((self._failures[(endpoint, name)][0] - now for name in avoided), default=0)
        return selected, avoided, max(0, int(retry + .999))

    def observe(self, endpoint, selected, failures):
        # Only names we actually selected may change health. A remote page or
        # an unrelated reported engine cannot poison another provider's state.
        failed = {row[0]: str(row[1]) for row in failures if isinstance(row, (list, tuple))
                  and len(row) >= 2 and row[0] in selected}
        with self._lock:
            for name in selected:
                key = (endpoint, name)
                if name not in failed:
                    self._failures.pop(key, None)  # Empty results are not an engine failure.
                    continue
                old = self._failures.get(key, (0, 0))
                attempts = min(old[1] + 1, 4)
                blocked = re.search(r'captcha|forbidden|access denied|too many|rate.?limit|429|403|suspend', failed[name], re.I)
                delay = min(1800, (300 if blocked else 30) * 2 ** (attempts - 1))
                self._failures[key] = (self.clock() + delay, attempts)

    def service_failure(self, endpoint, reason):
        with self._lock:
            self._services[endpoint] = (self.clock() + 10, reason)

    def service_status(self, endpoint):
        with self._lock:
            saved = self._services.get(endpoint)
            if saved and saved[0] > self.clock():
                return saved[1]
            self._services.pop(endpoint, None)
        return None


recovery = SearchRecovery()

"""Name matching for applications registered on the local Windows desktop."""

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import unicodedata


@dataclass(frozen=True)
class AppEntry:
    name: str
    source: str
    target: str


@dataclass(frozen=True)
class AppMatch:
    status: str
    entry: AppEntry | None = None
    choices: tuple[AppEntry, ...] = ()


_IGNORED = {'app', 'application', 'program', 'the'}
_OPEN_VERBS = {'open', 'launch', 'start', 'run'}
_SOURCE_ORDER = {'appsfolder': 0, 'shortcut': 1, 'app_path': 2, 'path': 3}


def normalize_name(value: str) -> str:
    """Normalize spoken app names without inventing a path or executable."""
    value = unicodedata.normalize('NFKC', value).casefold()
    value = re.sub(r'[^\w]+', ' ', value, flags=re.UNICODE)
    words = value.split()
    if words and words[0] in _OPEN_VERBS:
        words.pop(0)
    words = [word for word in words if word not in _IGNORED]
    if words and words[-1] == 'exe':
        words.pop()
    return ' '.join(words)


def _ranked(entries):
    """Collapse alternate registrations for the same displayed app name."""
    by_name = {}
    for entry in entries:
        key = normalize_name(entry.name)
        if not key:
            continue
        current = by_name.get(key)
        if current is None or _SOURCE_ORDER.get(entry.source, 9) < _SOURCE_ORDER.get(current.source, 9):
            by_name[key] = entry
    return by_name


def match_application(request: str, entries) -> AppMatch:
    query = normalize_name(request)
    if not query:
        return AppMatch('not_found')
    catalog = _ranked(entries)
    if query in catalog:
        return AppMatch('resolved', catalog[query])

    tokens = set(query.split())
    contained = [entry for key, entry in catalog.items()
                 if tokens.issubset(set(key.split()))]
    if len(contained) == 1:
        return AppMatch('resolved', contained[0])
    if len(contained) > 1:
        return AppMatch('ambiguous', choices=tuple(sorted(contained, key=lambda item: item.name)[:5]))

    scores = sorted(
        ((SequenceMatcher(None, query, key).ratio(), entry) for key, entry in catalog.items()),
        key=lambda pair: pair[0], reverse=True,
    )
    if not scores:
        return AppMatch('not_found')
    top, candidate = scores[0]
    runner_up = scores[1][0] if len(scores) > 1 else 0.0
    # A high-confidence typo can resolve automatically. Less certain names are
    # suggestions only; an app launch should not guess between near matches.
    if top >= 0.92 and top - runner_up >= 0.12:
        return AppMatch('resolved', candidate)
    suggestions = tuple(entry for score, entry in scores[:3] if score >= 0.60)
    return AppMatch('ambiguous' if suggestions else 'not_found', choices=suggestions)

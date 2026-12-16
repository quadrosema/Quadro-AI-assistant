"""Shared research-retention policy; does not delete existing history."""
from config.domain_keywords import EPHEMERAL_KEYWORDS, FORCE_ARCHIVE_KEYWORDS
import re

def is_ephemeral_query(goal: str) -> bool:
    text = goal.lower()
    if any(word in text for word in FORCE_ARCHIVE_KEYWORDS):
        return False
    # Wording such as "developments reported in the past 48 hours" contains
    # none of the old weather/score keywords. Treat bounded recent lookups and
    # news as temporary too. Historical/background analysis remains retainable.
    historical = bool(re.search(r'\b(history|historical|evolution|architecture)\b', text))
    if not historical and (re.search(r'\bnews\b', text) or re.search(
            r'\b(?:past|last|previous)\s+\d+\s+(?:hours?|days?|weeks?)\b'
            r'|\b(?:latest|current|recent)\s+(?:\w+\s+){0,2}(?:developments?|releases?|versions?|updates?)\b', text)):
        return True
    return any(word in text for word in EPHEMERAL_KEYWORDS)

"""Research effort is independent of answer length and the chosen model."""
from dataclasses import asdict, dataclass
import os
import re


@dataclass(frozen=True)
class ResearchPolicy:
    mode: str = 'normal'
    max_calls: int = 8
    timeout: float = 75.0
    reserve: float = 12.0
    max_questions: int = 5
    max_reviews: int = 2

    def as_dict(self):
        return asdict(self)


def research_policy(text, mode=None):
    # "Explain in detail" changes presentation, not automatically research cost.
    if mode is None:
        mode = 'deep' if re.search(
            r'\b(deep research|research deeply|investigate thoroughly|in.depth research)\b'
            r'|بحث\s+(?:عميق|معمق)|investigaci[oó]n\s+profunda|recherche\s+approfondie',
            text, re.I) else 'normal'
    if mode not in {'normal', 'deep'}:
        raise ValueError('Research mode must be normal or deep')
    prefix = 'JARVIS_RESEARCH_' + mode.upper()
    calls = int(os.environ.get(prefix + '_CALLS', '24' if mode == 'deep' else '8'))
    timeout = float(os.environ.get(prefix + '_SECONDS', '180' if mode == 'deep' else '75'))
    if not 2 <= calls <= 40 or not 20 <= timeout <= 600:
        raise ValueError('Research limits must be 2–40 calls and 20–600 seconds')
    return ResearchPolicy(mode=mode, max_calls=calls, timeout=timeout)

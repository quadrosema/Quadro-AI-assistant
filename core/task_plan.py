"""Bounded task definitions and dependency checks, independent of execution order."""
from pydantic import BaseModel, ConfigDict, Field
import re


class PlanTask(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(min_length=1, max_length=64)
    agent: str
    task: str = Field(min_length=1, max_length=3000)
    depends_on: list[str] = Field(default_factory=list, max_length=8)


def validate_plan(tasks, allowed):
    if not tasks or len(tasks) > 8:
        raise ValueError('A dispatched request needs a plan of one to eight tasks')
    parsed = [PlanTask.model_validate(t) for t in tasks]
    ids = {t.id for t in parsed}
    if len(ids) != len(parsed):
        raise ValueError('Duplicate task ID')
    for task in parsed:
        if task.agent not in allowed - {'FINISH', 'READ_ATTACHMENTS'}:
            raise ValueError('Invalid task agent')
        if task.id in task.depends_on or not set(task.depends_on).issubset(ids):
            raise ValueError('Invalid task dependency')
    visited = set()
    while len(visited) < len(parsed):
        ready = {t.id for t in parsed if set(t.depends_on).issubset(visited)} - visited
        if not ready:
            raise ValueError('Cyclic task dependencies')
        visited.update(ready)
    return [t.model_dump() for t in parsed]


def task_progress(plan, results):
    latest = {r.get('task_id'): r for r in results if r.get('task_id')}
    succeeded = {key for key, r in latest.items() if r.get('status') == 'succeeded'}
    pending = [t for t in plan if t['id'] not in latest]
    ready = [t for t in pending if set(t['depends_on']).issubset(succeeded)]
    return latest, pending, ready


def consolidate_research_plan(plan, goal):
    """One web request shares a ledger, budget, repair and synthesis.

    Only research-only plans are consolidated. Mixed-agent dependency and
    confirmation semantics remain unchanged.
    """
    if len(plan) > 1 and all(t['agent'] == 'research_agent' for t in plan):
        return [{**plan[0], 'task': goal, 'depends_on': []}]
    return plan


def consolidate_browser_plan(plan, goal):
    """Keep a browser-only workflow in one specialist invocation/observation ledger.

    Do not merge mixed agents or unrelated desktop/file tasks: their dependency
    and confirmation boundaries must remain intact.
    """
    browser_step = re.compile(r'https?://|\b(browser|website|webpage|web page|form|hyperlink|(?:up|down)load(?:ed|ing)?)\b', re.I)
    if (len(plan) > 1 and browser_step.search(goal) and
            all(t['agent'] == 'os_agent' and browser_step.search(t['task']) for t in plan)):
        return [{**plan[0], 'task': goal, 'depends_on': []}]
    return plan


def consolidate_window_inspection_plan(plan, goal):
    """A read-only window examination needs one target selection and one snapshot."""
    if re.search(r'https?://|\b(browser|website|webpage)\b', goal, re.I):
        return plan
    read_step = re.compile(r'^\s*(inspect|list|read|identify|describe|find|enumerate|report|tell)\b', re.I)
    window_target = re.compile(r'\b(window|notepad|controls?|editor|applications?)\b', re.I)
    if (len(plan) > 1 and window_target.search(goal) and
            all(t['agent'] == 'os_agent' and read_step.search(t['task']) and window_target.search(t['task']) for t in plan)):
        return [{**plan[0], 'task': goal, 'depends_on': []}]
    return plan


def consolidate_media_plan(plan, goal):
    """One Spotify sequence shares its operation evidence and execution budget."""
    media = re.compile(r'\b(spotify|playback|tracks?|songs?|music|volume)\b', re.I)
    media_verb = re.compile(r'^\s*(play|resume|pause|skip|restart|next|previous|set|adjust|change|read|check|get|report|tell|identify|inspect)\b', re.I)
    unrelated = re.compile(r'\b(open|launch|focus|close|kill|files?|folders?|browser|website|notepad|research|search|save|write|delete|copy)\b', re.I)
    if (len(plan) > 1 and re.search(r'\bspotify\b', goal, re.I)
            and all(t['agent'] == 'os_agent' and media.search(t['task'])
                    and media_verb.search(t['task']) and not unrelated.search(t['task']) for t in plan)):
        return [{**plan[0], 'task': goal, 'depends_on': []}]
    return plan

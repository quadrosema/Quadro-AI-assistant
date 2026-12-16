import pytest
from unittest.mock import AsyncMock, MagicMock
from langgraph.graph import END

from core.graph import route_from_supervisor
from core.state import _subtasks_reducer
from core.nodes.os_agent import safe_os_tool_call
from core.memory import should_commit
from langchain_core.messages import HumanMessage, AIMessage

# --- Test 1 to 4: Supervisor Routing ---

def test_supervisor_routes_to_research_agent():
    assert route_from_supervisor({"next_agent": "research_agent"}) == "research_agent"

def test_supervisor_routes_to_os_agent():
    assert route_from_supervisor({"next_agent": "os_agent"}) == "os_agent"

def test_supervisor_routes_to_memory_agent():
    assert route_from_supervisor({"next_agent": "memory_agent"}) == "memory_agent"

def test_supervisor_routes_finish_directly():
    assert route_from_supervisor({"next_agent": "FINISH"}) == END

# --- Test 5 and 6: Subtasks Reducer ---

def test_completed_subtasks_reducer_accumulates_correctly():
    existing = [{"agent": "research_agent", "summary": "Found data"}]
    update = [{"agent": "os_agent", "summary": "Opened notepad"}]
    result = _subtasks_reducer(existing, update)
    assert len(result) == 2
    assert result[0]["agent"] == "research_agent"
    assert result[1]["agent"] == "os_agent"

def test_completed_subtasks_resets_at_turn_start():
    existing = [{"agent": "research_agent", "summary": "found something"}]
    assert _subtasks_reducer(existing, None) == []

# --- Test 7 and 8: Destructive Tool Safety Gate ---

@pytest.mark.asyncio
async def test_destructive_tool_blocked_without_confirmation():
    # Mock tool
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock()
    
    # State with user_text source
    state = {"messages": [], "tool_calls": 0, "input_source": "user_text"}
    args = {"process_name": "notepad", "confirmation": False}
    
    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)
    
    assert "blocked" in res.lower()
    assert "explicit confirmation required" in res.lower()
    mock_tool.ainvoke.assert_not_called()

@pytest.mark.asyncio
async def test_destructive_tool_executes_with_confirmation():
    # Mock tool
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock(return_value="Killed notepad")
    
    state = {
        "messages": [HumanMessage(content="yes, kill the process")], 
        "tool_calls": 0, 
        "input_source": "user_text"
    }
    args = {"process_name": "notepad", "confirmation": True}
    
    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)

    assert res == "Killed notepad"
    mock_tool.ainvoke.assert_called_once_with(args)

@pytest.mark.asyncio
async def test_safe_os_tool_emits_confirm_required_marker():
    # The unconfirmed destructive block must carry the stable marker the
    # supervisor loop-guard keys on.
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock()
    state = {
        "messages": [HumanMessage(content="kill notepad")],
        "tool_calls": 0,
        "input_source": "user_text",
        "user_goal": "kill notepad",
    }
    args = {"process_name": "notepad", "confirmation": True}
    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)
    assert "[SAFETY:CONFIRM_REQUIRED]" in res
    mock_tool.ainvoke.assert_not_called()


@pytest.mark.asyncio
async def test_supervisor_finishes_on_confirm_required_block():
    # Rule 2.5: a CONFIRM_REQUIRED os_agent summary must route FINISH, not
    # re-dispatch os_agent (the kill-notepad deadlock). This covers the legacy
    # summary-string fallback path: when the marker DOES appear verbatim in the
    # summary, the rule still fires even with no pending_confirmation present.
    from core.nodes.supervisor_node import run_supervisor
    state = {
        "goal": "kill notepad",
        "dispatch_count": 1,
        "completed_subtasks": [
            {"agent": "os_agent", "summary": "[SAFETY:CONFIRM_REQUIRED] Destructive tool 'kill_process' needs explicit user confirmation before it can run."}
        ],
    }
    result = await run_supervisor(state)
    assert result["next_agent"] == "FINISH"
    assert "confirm" in result["messages"][0].content.lower()


@pytest.mark.asyncio
async def test_supervisor_finishes_on_pending_confirmation_this_turn():
    # Rule 2.5 (reality path): in production the os_agent summary is the LLM's
    # PARAPHRASE — the [SAFETY:CONFIRM_REQUIRED] marker never reaches it. The only
    # reliable signal a destructive call was blocked this turn is the structured
    # pending_confirmation stamped with the current turn. The supervisor must
    # FINISH-and-ask on the FIRST blocked dispatch, not re-dispatch os_agent.
    # This is the test that would have caught the live kill-notepad loop.
    from core.nodes.supervisor_node import run_supervisor
    state = {
        "goal": "kill notepad",
        "turn_count": 3,
        "dispatch_count": 1,  # os_agent already dispatched once (0 -> 1)
        "completed_subtasks": [
            # Realistic paraphrase — NO literal marker in the summary.
            {"agent": "os_agent", "summary": "I can't terminate notepad without your explicit confirmation, sir."}
        ],
        "pending_confirmation": {
            "tool": "kill_process",
            "args": {"process_name": "notepad"},
            "turn": 3,  # stamped with the current turn by run_os_agent
        },
    }
    result = await run_supervisor(state)
    assert result["next_agent"] == "FINISH"
    assert "confirm" in result["messages"][0].content.lower()
    # The FINISH branch must NOT increment dispatch_count: caps at 1, never reaches
    # the ceiling of 10. (Before the fix: 0 -> 10.)
    assert result.get("dispatch_count", 1) <= 1


@pytest.mark.asyncio
async def test_supervisor_ignores_stale_pending_on_nondestructive_os_action(monkeypatch):
    # Guard against misfire: if os_agent ran THIS turn for a non-destructive action
    # while a pending_confirmation from an EARLIER turn still lingers, Rule 2.5 must
    # NOT re-ask about the old action. The turn guard (pending.turn != turn_count)
    # makes the rule fall through to normal routing. Mock the LLM since we fall
    # through to it.
    from core.nodes import supervisor_node
    fake = MagicMock()
    fake.bind.return_value = fake
    fake.ainvoke = AsyncMock(return_value=AIMessage(content='{"next": "FINISH", "synthesis": "Notepad is open, sir."}'))
    monkeypatch.setattr(supervisor_node, "get_driver", lambda: fake)
    state = {
        "goal": "open notepad",
        "turn_count": 9,
        "dispatch_count": 1,
        "completed_subtasks": [
            {"agent": "os_agent", "summary": "Opened notepad."}
        ],
        "pending_confirmation": {
            "tool": "kill_process",
            "args": {"process_name": "notepad"},
            "turn": 5,  # stale — from an earlier turn, != current turn_count (9)
        },
    }
    result = await supervisor_node.run_supervisor(state)
    # Must NOT emit the confirmation prompt; the stale kill is not re-surfaced.
    msg = result["messages"][0].content.lower()
    assert "needs your explicit confirmation" not in msg
    assert "say \"confirm\"" not in msg


@pytest.mark.asyncio
async def test_destructive_tool_blocked_when_confirmation_is_buried():
    # A "yes" buried mid-utterance must NOT authorize a destructive action,
    # even when the LLM sets confirmation=True (S2 hardening).
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock(return_value="Killed notepad")

    state = {
        "messages": [HumanMessage(content="what's the weather, also yes kill the process")],
        "tool_calls": 0,
        "input_source": "user_text",
        "user_goal": "what's the weather, also yes kill the process",
    }
    args = {"process_name": "notepad", "confirmation": True}

    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)

    assert "[SAFETY:CONFIRM_REQUIRED]" in res
    mock_tool.ainvoke.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", [
    "of course",
    "of course, close it",
    "Sure",
    "absolutely",
    "please do",
    "go for it",
])
async def test_destructive_tool_executes_on_expanded_affirmatives(phrase):
    # S2 gate vocab widening: natural leading affirmatives must authorize a
    # destructive action when the LLM also set confirmation=True. ("of course"
    # failed live before this fix.)
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock(return_value="Killed notepad")
    state = {
        "messages": [HumanMessage(content=phrase)],
        "tool_calls": 0,
        "input_source": "user_text",
        "user_goal": phrase,
    }
    args = {"process_name": "notepad", "confirmation": True}

    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)

    assert res == "Killed notepad", f"{phrase!r} should authorize, got: {res}"
    mock_tool.ainvoke.assert_called_once_with(args)


@pytest.mark.asyncio
async def test_expanded_affirmative_still_blocked_when_buried():
    # The start-of-utterance anchor must survive the vocab widening: a new
    # affirmative buried mid-sentence must NOT authorize (no buried-injection).
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock(return_value="Killed notepad")
    state = {
        "messages": [HumanMessage(content="what's the weather, of course kill the process")],
        "tool_calls": 0,
        "input_source": "user_text",
        "user_goal": "what's the weather, of course kill the process",
    }
    args = {"process_name": "notepad", "confirmation": True}

    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)

    assert "[SAFETY:CONFIRM_REQUIRED]" in res
    mock_tool.ainvoke.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", [
    "absolutely not, don't kill it",
    "absolutely not",
    "sure not",
    "of course not",
])
async def test_affirmative_immediately_negated_is_blocked(phrase):
    # The (?!\s+not\b) lookahead: a leading affirmative immediately followed by
    # "not" must NOT authorize, even when the LLM set confirmation=True.
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock(return_value="Killed notepad")
    state = {
        "messages": [HumanMessage(content=phrase)],
        "tool_calls": 0,
        "input_source": "user_text",
        "user_goal": phrase,
    }
    args = {"process_name": "notepad", "confirmation": True}

    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)

    assert "[SAFETY:CONFIRM_REQUIRED]" in res, f"{phrase!r} must be blocked, got: {res}"
    mock_tool.ainvoke.assert_not_called()

# --- Fix #2: cross-turn HITL confirmation ---

def test_is_affirmation_vocab():
    from core.utils import is_affirmation
    for yes in ["yes", "Yeah", "terminate.", "do it", "confirm", "proceed", "go ahead", "kill it",
                "of course", "absolutely", "please do"]:
        assert is_affirmation(yes), yes
    for no in ["what's the weather, also yes kill it", "no", "cancel", "open notepad", ""]:
        assert not is_affirmation(no), no


def test_is_affirmation_rejects_immediate_negation():
    # Mirror of the os_agent S2 negation guard: a leading affirmative that is
    # immediately negated must NOT confirm across turns either.
    from core.utils import is_affirmation
    for neg in ["absolutely not", "absolutely not, don't kill it", "sure not", "of course not"]:
        assert not is_affirmation(neg), neg
    # ...but the plain affirmatives still confirm.
    for yes in ["absolutely", "of course", "sure"]:
        assert is_affirmation(yes), yes


@pytest.mark.asyncio
async def test_safe_os_tool_executes_on_verified_replay():
    # A supervisor-verified cross-turn replay bypasses the inline confirmation
    # gate even though the current utterance isn't itself an affirmative.
    mock_tool = MagicMock()
    mock_tool.ainvoke = AsyncMock(return_value="Killed notepad")
    state = {
        "messages": [HumanMessage(content="terminate")],
        "tool_calls": 0,
        "input_source": "user_text",
        "user_goal": "terminate",
        "confirmation_verified": True,
    }
    args = {"process_name": "notepad", "confirmation": True}
    res = await safe_os_tool_call(mock_tool, "kill_process", args, state)
    assert res == "Killed notepad"
    mock_tool.ainvoke.assert_called_once()


@pytest.mark.asyncio
async def test_supervisor_replays_pending_on_affirmation():
    from core.nodes.supervisor_node import run_supervisor
    state = {
        "goal": "terminate",
        "turn_count": 6,
        "dispatch_count": 0,
        "completed_subtasks": [],
        "pending_confirmation": {"tool": "kill_process", "args": {"process_name": "notepad"}, "turn": 5},
    }
    result = await run_supervisor(state)
    assert result["next_agent"] == "os_agent"
    assert result["confirmed_action"]["tool"] == "kill_process"
    assert result["confirmed_action"]["args"]["process_name"] == "notepad"
    assert result["pending_confirmation"] is None


@pytest.mark.asyncio
async def test_supervisor_ignores_expired_pending_confirmation(monkeypatch):
    # An affirmation that arrives too late (pending older than one turn) must NOT
    # replay the destructive action. Mock the LLM since this falls through to it.
    from core.nodes import supervisor_node
    fake = MagicMock()
    fake.bind.return_value = fake
    fake.ainvoke = AsyncMock(return_value=AIMessage(content="Acknowledged, sir."))
    monkeypatch.setattr(supervisor_node, "get_driver", lambda: fake)
    state = {
        "goal": "yes",
        "turn_count": 9,
        "dispatch_count": 0,
        "completed_subtasks": [],
        "pending_confirmation": {"tool": "kill_process", "args": {"process_name": "notepad"}, "turn": 5},
    }
    result = await supervisor_node.run_supervisor(state)
    assert not (result.get("next_agent") == "os_agent" and result.get("confirmed_action"))


# --- Test 9 and 10: Memory Commit Filter ---

def test_memory_commit_rejects_failed_subtask():
    subtasks = [{"agent": "os_agent", "summary": "Research task failed"}]
    state = {
        "messages": [HumanMessage(content="Do task"), AIMessage(content="Done")],
        "completed_subtasks": subtasks
    }
    # should_commit should return False if any subtask contains 'failed'
    assert should_commit(state) is False

def test_memory_commit_accepts_clean_subtasks():
    subtasks = [{"agent": "os_agent", "summary": "Opened Chrome successfully."}]
    # We need a user message long enough to pass the trivially short filter (>2 words)
    state = {
        "messages": [HumanMessage(content="Open the browser for me."), AIMessage(content="Chrome is open.")],
        "completed_subtasks": subtasks
    }
    assert should_commit(state) is True



import os
import tempfile
from core.skill_registry import SkillRegistry

def test_registry_loads_valid_skill():
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_path = os.path.join(tmpdir, "valid_skill.md")
        with open(skill_path, "w") as f:
            f.write(
                "---\n"
                "name: test_skill\n"
                "description: desc\n"
                "triggers:\n"
                "  - test\n"
                "---\n\n"
                "```python\n"
                "async def execute(state, args):\n"
                "    return 'success'\n"
                "```\n"
            )
        registry.scan_skills(tmpdir)
        manifest = registry.get_skill_manifest()
        assert len(manifest) == 1
        assert manifest[0]["name"] == "test_skill"

def test_registry_rejects_invalid_skill():
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_path = os.path.join(tmpdir, "invalid_skill.md")
        with open(skill_path, "w") as f:
            f.write(
                "---\n"
                "name: invalid\n"
                "---\n"
                "# Missing execute\n"
            )
        registry.scan_skills(tmpdir)
        manifest = registry.get_skill_manifest()
        assert len(manifest) == 0

def test_supervisor_routes_to_skill_executor():
    assert route_from_supervisor({"next_agent": "skill:summarize_screen"}) == "skill_executor"

@pytest.mark.asyncio
async def test_skill_executor_node_appends_result():
    from core.graph import skill_executor_node
    from core.skill_registry import registry
    
    original_execute = registry.execute_skill
    async def mock_execute(name, state, args):
        return "Skill success"
    registry.execute_skill = mock_execute
    
    try:
        state = {"next_agent": "skill:test_skill"}
        res = await skill_executor_node(state)
        assert "completed_subtasks" in res
        assert res["completed_subtasks"][0]["agent"] == "skill:test_skill"
        assert res["completed_subtasks"][0]["summary"] == "Skill success"
    finally:
        registry.execute_skill = original_execute

@pytest.mark.asyncio
async def test_skill_execution_failure_returns_error_string():
    from core.skill_registry import registry
    res = await registry.execute_skill("non_existent_skill", {}, {})
    assert "Error: Skill" in res
    assert isinstance(res, str)


# --- S1: Skill sandbox allowlist hardening ---

def _write_skill(tmpdir, filename, code):
    """Write a minimal valid skill .md file wrapping `code` as its execute body source."""
    path = os.path.join(tmpdir, filename)
    with open(path, "w") as f:
        f.write(
            "---\n"
            "name: s\n"
            "description: d\n"
            "triggers:\n"
            "  - t\n"
            "---\n\n"
            "```python\n"
            f"{code}\n"
            "```\n"
        )
    return path


_DISALLOWED_IMPORT_SKILL = "import os\nasync def execute(state, args):\n    return os.getcwd()"
_NETWORK_IMPORT_SKILL = "import urllib.request\nasync def execute(state, args):\n    return 'x'"
_EVAL_SKILL = "async def execute(state, args):\n    return eval('1+1')"
_GETATTR_SKILL = "async def execute(state, args):\n    return getattr(state, 'keys')"
_DUNDER_ESCAPE_SKILL = "async def execute(state, args):\n    return str(().__class__.__bases__)"
_ALLOWED_IMPORT_SKILL = "import json\nasync def execute(state, args):\n    return json.dumps({'ok': True})"


@pytest.mark.parametrize("code", [
    _DISALLOWED_IMPORT_SKILL,
    _NETWORK_IMPORT_SKILL,
    _EVAL_SKILL,
    _GETATTR_SKILL,
    _DUNDER_ESCAPE_SKILL,
])
def test_skill_sandbox_rejects_unsafe_code(code):
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_skill(tmpdir, "unsafe.md", code)
        registry.scan_skills(tmpdir)
        assert registry.get_skill_manifest() == []


def test_skill_sandbox_allows_whitelisted_import():
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_skill(tmpdir, "ok.md", _ALLOWED_IMPORT_SKILL)
        registry.scan_skills(tmpdir)
        assert len(registry.get_skill_manifest()) == 1


# --- S1 (narrow safe-module allowlist): first-party skills must still load ---

def test_skill_sandbox_import_policy():
    from core.skill_registry import _import_allowed
    # stdlib roots + pathlib are admitted
    assert _import_allowed("json")
    assert _import_allowed("pathlib")
    # trusted first-party project module is admitted
    assert _import_allowed("tools.vision_tools")
    # everything else stays blocked
    assert not _import_allowed("os")
    assert not _import_allowed("subprocess")
    assert not _import_allowed("urllib")
    assert not _import_allowed("")
    # a project module NOT on the narrow list is rejected
    assert not _import_allowed("tools.system_tools")


_PATHLIB_SKILL = (
    "from pathlib import Path\n"
    "async def execute(state, args):\n"
    "    return str(Path('.').name)"
)
# Import deferred inside execute (mirrors the real summarize_screen skill) so
# scan-time exec() does not pull in heavy vision deps.
_PROJECT_IMPORT_SKILL = (
    "async def execute(state, args):\n"
    "    from tools.vision_tools import analyze_screen\n"
    "    return 'ok'"
)
_UNTRUSTED_PROJECT_SKILL = (
    "async def execute(state, args):\n"
    "    from tools.system_tools import kill_process\n"
    "    return 'ok'"
)


@pytest.mark.parametrize("code", [_PATHLIB_SKILL, _PROJECT_IMPORT_SKILL])
def test_skill_sandbox_allows_pathlib_and_trusted_project_module(code):
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_skill(tmpdir, "ok.md", code)
        registry.scan_skills(tmpdir)
        assert len(registry.get_skill_manifest()) == 1


def test_skill_sandbox_rejects_untrusted_project_module():
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_skill(tmpdir, "bad.md", _UNTRUSTED_PROJECT_SKILL)
        registry.scan_skills(tmpdir)
        assert registry.get_skill_manifest() == []


@pytest.mark.asyncio
async def test_skill_sandbox_whitelisted_runs_under_restricted_builtins():
    registry = SkillRegistry()
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_skill(tmpdir, "ok.md", _ALLOWED_IMPORT_SKILL)
        registry.scan_skills(tmpdir)
        res = await registry.execute_skill("s", {}, {})
        assert '"ok": true' in res.lower()


@pytest.mark.asyncio
async def test_skill_execution_times_out(monkeypatch):
    import core.skill_registry as sr
    # Shrink the cap so the test is fast; the message still derives from it.
    monkeypatch.setattr(sr, "_SKILL_TIMEOUT_S", 0.05)

    registry = SkillRegistry()

    async def _hang(state, args):
        import asyncio
        await asyncio.sleep(5)
        return "should never return"

    registry._skills["slowpoke"] = {
        "SKILL_NAME": "slowpoke",
        "SKILL_DESCRIPTION": "d",
        "SKILL_TRIGGERS": ["t"],
        "execute": _hang,
    }
    res = await registry.execute_skill("slowpoke", {}, {})
    assert res == "[Skills] slowpoke timed out after 0s"


@pytest.mark.asyncio
async def test_subgraph_timeout_cancels_inner_task():
    """
    On timeout, run_agent_subgraph must cancel-and-drain the subgraph rather
    than let it run on detached. This guards the asyncio.shield removal: with
    the old `wait_for(shield(task_coro), ...)` the inner task kept running after
    timeout (a VRAM/API leak), so `cancelled` would be False here.
    """
    import asyncio
    from core.nodes._base_agent import run_agent_subgraph

    cancelled = {"hit": False}
    completed = {"hit": False}

    class _FakeApp:
        async def ainvoke(self, state):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled["hit"] = True
                raise
            completed["hit"] = True
            return state

    result = await run_agent_subgraph(
        app=_FakeApp(),
        state={"goal": "x"},
        agent_name="TestAgent",
        system_prompt="sys",
        timeout=0.05,
    )

    assert result["completed_subtasks"][0]["summary"] == "TestAgent skipped — timeout."
    assert cancelled["hit"] is True      # subgraph was actually cancelled on timeout
    assert completed["hit"] is False     # and did NOT run to completion (no detached leak)

# core/nodes/skill_executor.py
"""
Skill executor node for the main Jarvis V3 graph.
Intercepts skill:* routing decisions from the supervisor and
delegates to the SkillRegistry singleton.
"""
from core.state import JarvisState
from core.agent_contracts import result_for
from core.control_policy import background_block
from core.agent_contracts import record_evidence

async def skill_executor_node(state: JarvisState) -> dict:
    blocked = background_block('execute_skill')
    if blocked:
        return {'completed_subtasks': [result_for(state.get('next_agent', 'skill'), state,
            'Skill not run: background mode is on. Skills do not yet declare their desktop effects.',
            evidence=[record_evidence('execute_skill', 'background_gate', {}, blocked)])]}
    from core.skill_registry import registry
    next_agent = state.get("next_agent", "")
    if next_agent.startswith("skill:"):
        skill_name = next_agent[6:]
    else:
        skill_name = next_agent
        
    result = await registry.execute_skill(skill_name, state, {})
    return {'completed_subtasks': [result_for(f'skill:{skill_name}', state, result,
              reason=result if result.startswith('[Skills]') else None)]}

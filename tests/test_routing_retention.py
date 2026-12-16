import json
from unittest.mock import MagicMock, AsyncMock
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from core.nodes import supervisor_node as node
from core import memory

@pytest.mark.asyncio
async def test_disabled_billing_reaches_the_user_for_model_dependent_requests(monkeypatch):
    from google.genai.errors import ClientError
    cause = ClientError(403, {'error': {'details': [{'reason': 'BILLING_DISABLED'}]}})
    wrapped = RuntimeError('driver failed')
    wrapped.__cause__ = cause
    driver = MagicMock()
    driver.bind.return_value.ainvoke = AsyncMock(side_effect=wrapped)
    monkeypatch.setattr(node, 'get_driver', lambda: driver)
    result = await node.run_supervisor({'goal': 'Tell me a story.'})
    assert 'billing is disabled' in result['turn_error']
    assert result['messages'][0].content == result['turn_error']

@pytest.mark.asyncio
@pytest.mark.parametrize('payload', ['plain prose', '[]', 'null', '{"next":2}', '{"next":"unknown","task":"do it"}', '{"next":"os_agent"}', '{"next":"FINISH"}'])
async def test_invalid_decision_cannot_dispatch(monkeypatch, payload):
    driver=MagicMock()
    driver.bind.return_value=driver
    driver.ainvoke=AsyncMock(return_value=AIMessage(content=payload))
    monkeypatch.setattr(node,'get_driver',lambda:driver)
    result=await node.run_supervisor({'goal':'hello there'})
    assert result['next_agent']=='FINISH'
    assert 'internal routing error' in result['messages'][0].content
    assert driver.bind.call_args.kwargs['response_mime_type']=='application/json'

@pytest.mark.asyncio
@pytest.mark.parametrize('route,fields', [('FINISH',{'synthesis':'Hello, sir.'}),('os_agent',{'task':'Open Notepad'}),('skill:demo',{'task':'Run demo'})])
async def test_valid_decision(monkeypatch, route, fields):
    if route != 'FINISH':
        fields = {**fields, 'task_id':'test', 'plan':[{'id':'test', 'agent':route,
                  'task':fields['task'], 'depends_on':[]}]}
    driver=MagicMock(); driver.bind.return_value=driver
    driver.ainvoke=AsyncMock(return_value=AIMessage(content=json.dumps({'next':route,**fields})))
    monkeypatch.setattr(node,'get_driver',lambda:driver)
    result=await node.run_supervisor({'goal':'hello there','available_skills':[{'name':'demo','description':'demo','triggers':[]}]})
    assert result['next_agent']==route

@pytest.mark.asyncio
async def test_weather_ignores_old_memory(monkeypatch):
    monkeypatch.setattr(node,'get_driver',lambda:pytest.fail('must dispatch before model'))
    result=await node.run_supervisor({'goal':"What's the weather in Amman?",'retrieved_memories':['Yesterday: 24 degrees']})
    assert result['next_agent']=='research_agent'

@pytest.mark.parametrize('goal,expected',[("What's the weather in Amman?",False),('What is the stock price today?',False),('Remember this weather report for my trip',True),('Research Python architecture patterns',True)])
def test_research_retention(monkeypatch,goal,expected):
    monkeypatch.setattr(memory,'get_collection',lambda:object())
    state={'goal':goal,'messages':[HumanMessage(content=goal),AIMessage(content='Result available.')], 'completed_subtasks':[{'agent':'research_agent','summary':'Result available.'}]}
    assert memory.should_commit(state) is expected

def test_preference_without_research_retained(monkeypatch):
    monkeypatch.setattr(memory,'get_collection',lambda:object())
    assert memory.should_commit({'messages':[HumanMessage(content='I prefer cold weather'),AIMessage(content='Noted, sir.')]})

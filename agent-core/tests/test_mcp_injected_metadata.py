"""Framework routing metadata must not relax the driver's input schema."""
import asyncio
import json
from importlib import import_module
from unittest.mock import AsyncMock, Mock, call

import pytest

TOOL = 'mcp__demo__lookup'
STRICT = {'type': 'object', 'properties': {'key': {'type': 'string'}},
          'required': ['key'], 'additionalProperties': False}
DECLARED = {**STRICT, 'required': ['key', 'instance_id'], 'properties': {
    **STRICT['properties'], 'instance_id': {'type': 'string', 'maxLength': 4},
    '_trace_id': {'type': 'string', 'maxLength': 4},
}}


@pytest.fixture
def mcp(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # Keep turn logs and the import-time config DB isolated.
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'config.db'))
    import mcp_client

    driver = {'url': 'http://driver.invalid/mcp', 'online': True, 'tools': ['lookup'],
              'schemas': {TOOL: {'name': TOOL, 'parameters': STRICT}}, 'input_schemas': {}}
    monkeypatch.setattr(mcp_client, 'registry', {'demo': driver})
    monkeypatch.setattr(mcp_client, '_jrpc', AsyncMock(return_value={'text': 'ok'}))
    return mcp_client


@pytest.mark.parametrize('schema', [STRICT, DECLARED, None], ids=['strict', 'declared', 'no-schema'])
def test_injected_metadata_reaches_driver_not_control_fields(mcp, schema):
    if schema:
        mcp.registry['demo']['input_schemas'][TOOL] = schema
    args = {'key': 'k', '_trace_id': 't1', '_injected_instance_id': 'card', '_cancel_event': asyncio.Event()}
    assert asyncio.run(mcp.call_tool(TOOL, args)) == 'ok'
    mcp._jrpc.assert_awaited_once()
    assert mcp._jrpc.await_args.args[3] == {
        'name': 'lookup', 'arguments': {'key': 'k', '_trace_id': 't1', 'instance_id': 'card'},
    }


@pytest.mark.parametrize('schema, args', [
    (STRICT, {'instance_id': 'user'}),
    (STRICT, {'unexpected': 1, '_injected_instance_id': 'card'}),
    (DECLARED, {}),
    (DECLARED, {'_injected_instance_id': 'too-long'}),
    (DECLARED, {'_injected_instance_id': 'card', '_trace_id': 'too-long'}),
    (DECLARED, {'_injected_instance_id': 'card', 'instance_id': 'too-long'}),
])
def test_schema_violations_never_reach_driver(mcp, schema, args):
    mcp.registry['demo']['input_schemas'][TOOL] = schema
    result = asyncio.run(mcp.call_tool(TOOL, {'key': 'k', **args}))
    assert isinstance(result, mcp.ToolCallError)
    mcp._jrpc.assert_not_awaited()


def test_canvas_dispatch_marks_only_framework_instance_ids(mcp, monkeypatch):
    import hooks
    llm = import_module('event.llm')
    layout = {'cards': [{'id': 'core', 'mcpId': 'agentcore'}], 'execConnections': [
        {'fromCardId': 'core', 'toCardId': 'card', 'toMcpId': 'demo', 'toToolName': 'lookup'},
    ]}
    monkeypatch.setattr(llm.config, 'main', {'canvas_layout': layout})
    monkeypatch.setattr(mcp, '_pending_actions', {})
    monkeypatch.setattr(hooks, 'fire', AsyncMock(return_value=[]))
    monkeypatch.setattr(llm, 'push_event', AsyncMock())
    monkeypatch.setattr(llm, '_on_task_started', Mock())
    monkeypatch.setattr(llm.collector, 'note_tool_call', Mock())
    monkeypatch.setattr(llm.prompt_mod, 'build_system', Mock(return_value={}))
    monkeypatch.setattr(llm.prompt_mod, 'build', Mock(return_value=[{'role': 'user', 'content': 'test'}]))
    inputs = [{'key': 'bad', '_injected_instance_id': 'forged'}, {'key': 'a'}, {'key': 'b', 'instance_id': 'user'}]
    calls = [{'id': str(i), 'type': 'function', 'function': {'name': TOOL, 'arguments': json.dumps(args)}}
             for i, args in enumerate(inputs)]
    model = AsyncMock(return_value={'role': 'assistant', 'tool_calls': calls})
    monkeypatch.setattr(llm.client, 'call', model)
    # Stop at the dispatch boundary, before another model round or history write.
    dispatch = AsyncMock(side_effect=['ok', llm.TurnCancelled()])
    monkeypatch.setattr(mcp, 'call_tool', dispatch)
    event = llm.Event()
    event._desktop_tools = Mock()
    event._flush_current_turn = Mock()
    cancel = asyncio.Event()
    with pytest.raises(llm.TurnCancelled):
        asyncio.run(event._one_turn({'source': 'test', 'text': 'test'}, cancel))
    control = {'_trace_id': model.await_args.kwargs['trace_id'], '_cancel_event': cancel}
    assert dispatch.await_args_list == [
        call(TOOL, {'key': 'a', '_injected_instance_id': 'card', **control}),
        call(TOOL, {'key': 'b', 'instance_id': 'user', **control}),
    ]

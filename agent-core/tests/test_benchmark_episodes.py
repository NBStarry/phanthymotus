"""Offline HTTP tests for motus.episode.v1 using synthetic SQLite history."""

import hashlib
import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

VERSION = 'motus.episode.v1'
API = '/api/benchmark'
TASK = 'L4-01 桌面抓水放高台（标准位）'


@pytest.fixture
def client(tmp_path, monkeypatch):
    # config seeds its database at import and may already be loaded by another test.
    path = str(tmp_path / 'episodes.db')
    monkeypatch.setenv('DB_PATH', path)
    import config
    monkeypatch.setattr(config, 'DB_PATH', path)
    from api import benchmark

    monkeypatch.setitem(sys.modules, 'event', SimpleNamespace(llm=None))
    app = FastAPI()
    app.include_router(benchmark.router, prefix='/api')
    with TestClient(app) as http:
        yield http


def session(*turns):
    import chat_history
    sid = chat_history.create_session()
    for index in reversed(range(len(turns))):  # Insertion order is not turn order.
        chat_history.save_turn(sid, index, turns[index])
    return sid


def exported(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['schema_version'] == VERSION
    return body['episodes']


def test_lossless_repeat_export_and_live_bindings(client, monkeypatch):
    import benchmark_store as store
    import chat_history

    schemas = [{'name': 'mcp__arm__pick', 'parameters': {'type': 'object'}}]

    class BoundAgent:
        def __init__(self):
            self._bound_instance_ids = {'mcp__arm__pick': 'card-1'}

        def _get_bound_tool_schemas(self):
            self._bound_instance_ids = {}
            return schemas

    agent = BoundAgent()
    monkeypatch.setitem(sys.modules, 'event', SimpleNamespace(llm=agent))
    first = [{'role': 'system', 'content': '原始系统消息'},
             {'role': 'user', 'content': '拿水', 'extra': {'source': 'test'}}]
    call = {'id': 'a', 'type': 'function', 'function': {
        'name': 'mcp__arm__pick', 'arguments': json.dumps({'label': 'x' * 5000})}}
    second = [
        {'role': 'assistant', 'content': None, 'reasoning': '思' * 4200,
         'reasoning_content': '考' * 4300, 'tool_calls': [call]},
        {'role': 'tool', 'tool_call_id': 'a', 'name': 'pick', 'content': '水' * 5001 + '\nEND'},
        {'role': 'assistant', 'content': '  完成了  '},
    ]
    sid = session(first, second)
    run = store.create_run('different run name', llm_model='model-v1', llm_provider='provider',
                           session_id=session([{'role': 'user', 'content': 'wrong'}]))
    physical = {'delivered': 1, 'collision_incidents': 0}
    store.add_case(run, scenario=TASK, repeat_idx=0, seed=73, session_id=sid,
                   ok=True, outcome='ok', score=98.5, elapsed_ms=3123,
                   facts={'physical': {'epoch': 0, 'bottle_pos': [0.4, 0.11, 0.9]}},
                   observations={'physical': physical})
    store.finish_run(run)
    before = store.get_run(run)
    url = f'{API}/runs/{run}/episodes'
    ep, = exported(client, url)
    assert ep['schema_version'] == VERSION and ep['stage'] == 'rtf'
    assert ep['episode_id'] == f'standalone/{run}/r00'
    assert ep['run_id'] == run and ep['suite_run_id'] == ''
    assert ep['repeat_idx'] == 0 and ep['seed'] == 73
    assert ep['task_id'] == ep['scenario'] == TASK
    assert ep['world'] == {'robot': 'tron2', 'sim_epoch': 0, 'bottle_xy': [0.4, 0.11]}
    assert ep['policy'] == {'model': 'model-v1', 'provider': 'provider',
                            'base_model': 'model-v1', 'adapter': None}
    assert ep['messages'] == first + second
    assert ep['messages_source'] == 'chat_history' and ep['system_source'] == 'messages'
    assert ep['tools'] == schemas and ep['tools_source'] == 'live_bound'
    assert ep['outcome'] == {'ok': True, 'outcome': 'ok', 'score': 98.5,
                             'elapsed_ms': 3123, 'physical': physical,
                             'safety_incidents': 0, 'failures': []}
    assert ep['correction'] == dict.fromkeys([
        'source_failed_episode_id', 'teacher_model', 'prefix_turn_index',
        'divergence_step', 'chosen_action', 'rejected_action',
    ])
    assert json.loads(client.get(url + '?format=jsonl').content) == ep
    assert agent._bound_instance_ids == {'mcp__arm__pick': 'card-1'}
    assert store.get_run(run) == before
    assert chat_history.get_session_messages(sid) == [first, second]


def test_dedup_normalizes_arguments_not_call_order(client):
    import benchmark_store as store

    pick = {'function': {'name': 'mcp__arm__pick', 'arguments': '{"z": 2, "a": "水"}'}}
    same = {'function': {'name': 'mcp__arm__pick', 'arguments': '{"a":"水","z":2}'}}
    look = {'function': {'name': 'look', 'arguments': 'not-json'}}
    run = store.create_run('dedup', n_repeats=3)
    for i, calls in enumerate(([pick, look], [same, look], [look, pick])):
        sid = session([{'role': 'assistant', 'content': 'first', 'tool_calls': calls}],
                      [{'role': 'assistant', 'content': '  完成了  '},
                       {'role': 'assistant', 'content': '   '}])
        store.add_case(run, scenario=TASK, repeat_idx=i, session_id=sid)
    canonical = {'task': TASK, 'tools': [['mcp__arm__pick', {'a': '水', 'z': 2}],
                                        ['look', 'not-json']], 'final': '完成了'}
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    a, b, c = exported(client, f'{API}/runs/{run}/episodes')
    assert a['dedup_key'] == b['dedup_key'] == digest
    assert c['dedup_key'] != digest


def test_legacy_session_and_unavailable_sources(client):
    import benchmark_store as store
    import chat_history

    legacy = [{'role': 'user', 'content': '没有系统消息'}]
    deleted = session([{'role': 'assistant', 'content': 'deleted'}])
    chat_history.delete_session(deleted)
    run = store.create_run('legacy', n_repeats=2, session_id=session(legacy))
    store.add_case(run, scenario='legacy', outcome='failed', assertions=['未送达'],
                   observations={'physical': {'sim_epoch': 42, 'bottle_xy': [0, 0.1]}})
    store.add_case(run, scenario='deleted', repeat_idx=1, session_id=deleted,
                   agent_track=[{'says': ['must not substitute this']}], outcome='error')
    store.finish_run(run, agent_track=[{'says': ['or this']}])
    old, missing = exported(client, f'{API}/runs/{run}/episodes')
    assert old['messages'] == legacy and old['messages_source'] == 'chat_history'
    assert old['system_source'] == 'unavailable'
    assert old['world'] == {'robot': 'tron2', 'sim_epoch': 42, 'bottle_xy': [0, 0.1]}
    assert old['outcome']['failures'] == ['未送达'] and old['outcome']['ok'] is False
    assert old['outcome']['safety_incidents'] is None
    assert missing['messages'] == [] and missing['messages_source'] == 'unavailable'
    assert missing['system_source'] == 'unavailable'
    assert missing['tools'] == [] and missing['tools_source'] == 'unavailable'
    assert missing['world'] == {'robot': 'tron2', 'sim_epoch': None, 'bottle_xy': None}
    assert missing['outcome']['physical'] is None
    assert missing['outcome']['safety_incidents'] is None


def test_suite_and_run_ndjson_match_json_in_stored_order(client):
    import benchmark_store as store

    suite = store.create_suite_run('综合', case_count=2, n_repeats=2)
    runs = []
    for task in ('先挥手', '再转头'):
        run = store.create_run(task, n_repeats=2, suite_run_id=suite)
        runs.append(run)
        for i in range(2):
            store.add_case(run, scenario=task, repeat_idx=i, seed=i,
                           facts={'sim_epoch': 7, 'bottle_xy': [0.4, 0]})
        store.finish_run(run)
    store.finish_suite_run(suite, run_ids=runs)
    other = store.create_run('excluded')
    store.add_case(other, scenario='not in suite')
    url = f'{API}/suites/{suite}/episodes'
    episodes = exported(client, url)
    assert [e['episode_id'] for e in episodes] == [
        f'{suite}/{run}/r{i:02d}' for run in runs for i in range(2)]
    assert all(e['suite_run_id'] == suite and e['messages'] == [] for e in episodes)
    assert episodes[0]['world'] == {'robot': 'tron2', 'sim_epoch': 7, 'bottle_xy': [0.4, 0]}
    for path, expected in [(url, episodes), (f'{API}/runs/{runs[0]}/episodes', episodes[:2])]:
        assert exported(client, path + '?format=json') == expected
        response = client.get(path, params={'format': 'jsonl'})
        assert response.status_code == 200
        assert response.headers['content-type'].split(';')[0] == 'application/x-ndjson'
        assert '先挥手'.encode() in response.content
        assert response.content == b''.join(
            (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
            for row in expected)
        assert client.get(path, params={'format': 'csv'}).status_code == 422


@pytest.mark.parametrize('parent', ['runs', 'suites'])
@pytest.mark.parametrize('fmt', ['json', 'jsonl'])
def test_unknown_parent_returns_404(client, parent, fmt):
    response = client.get(f'{API}/{parent}/missing/episodes', params={'format': fmt})
    assert response.status_code == 404

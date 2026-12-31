"""Closed-loop Benchmark: no network, LLM requests or real device commands."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import fastapi
import httpx
import pytest

os.environ.setdefault('DB_PATH', os.path.join(tempfile.mkdtemp(), 'benchmark.db'))

import benchmark_case as case
import benchmark_facts as facts
import benchmark_metrics as metrics
import benchmark_runner as runner
import benchmark_store as store
import collector
import config
import mcp_client
from api import benchmark as api


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'DB_PATH', str(tmp_path / 'test.db'))
    monkeypatch.delenv('BENCHMARK_SIM_URL', raising=False)
    monkeypatch.setattr(collector, 'project_running', lambda: True)
    monkeypatch.setattr(runner, 'unsafe_cards', lambda mcp: [])
    monkeypatch.setattr(api, 'find_simulator', lambda: None)
    monkeypatch.setattr(runner.event_bus, 'enqueue', AsyncMock())
    monkeypatch.setattr(runner.benchmark_judge, 'judge', AsyncMock(return_value={'items': [], 'error': ''}))
    runner.set_current(None)
    yield
    runner.set_current(None)
    facts.stop()


def save(name):
    return store.save_case({'test': {'name': name, 'run': {'prompt': name}}}, name=name)


async def test_reset_precedes_each_prompt_and_freezes_separate_replays(monkeypatch):
    manager = SimpleNamespace(discard_all=AsyncMock())
    agent = SimpleNamespace(_subagent_mgr=manager, _session_id='previous')
    agent.forget_conversation = Mock(side_effect=lambda: setattr(agent, '_session_id', None))
    monkeypatch.setitem(sys.modules, 'event', SimpleNamespace(llm=agent))
    monkeypatch.setitem(sys.modules, 'chat_history', SimpleNamespace(clear_all=Mock(side_effect=AssertionError)))
    monkeypatch.setattr(mcp_client, 'get_pending_actions', Mock(side_effect=[['old'], []]))
    forget = Mock()
    monkeypatch.setattr(mcp_client, '_forget_pending', forget)
    monkeypatch.setattr(api, '_agent_track', lambda session, *_: [{'says': [session]}])
    monkeypatch.setattr(runner.CaseRun, '_watch', AsyncMock(return_value={'events': []}))
    sessions = iter(['s1', 's2'])

    async def prompt(**kwargs):
        assert agent._session_id is None
        agent._session_id = next(sessions)

    monkeypatch.setattr(runner.event_bus, 'enqueue', prompt)
    run_id = store.create_run('two', n_repeats=2)
    run = runner.CaseRun({'run': {'prompt': 'hi'}}, None, 2, 10, run_id, {})
    await run._drive()
    assert run.state == 'done', run.error
    assert agent.forget_conversation.call_count == 2
    assert manager.discard_all.await_args_list == [call('benchmark repeat reset')] * 2
    forget.assert_called_once_with(['old'], outcome='cancelled')
    stored = store.get_run(run_id)
    assert stored['session_id'] == 's1' and stored['agent_track'] == [{'says': ['s1']}]
    assert [r['session_id'] for r in stored['cases']] == ['s1', 's2']
    assert [r['agent_track'] for r in stored['cases']] == [[{'says': ['s1']}], [{'says': ['s2']}]]
    assert run.snapshot()['summary'] == stored['summary'] == store.list_runs()[0]['summary']


async def test_no_reset_while_another_turn_is_active_and_watch_does_not_finish_early(monkeypatch):
    forget = Mock()
    monkeypatch.setattr(mcp_client, '_forget_pending', forget)
    monkeypatch.setattr(mcp_client, 'get_pending_actions', lambda: ['active'])
    monkeypatch.setitem(sys.modules, 'event.llm', SimpleNamespace(_turn_running=lambda: True))
    run = runner.CaseRun({}, None, 1, 0, 'unused', {})
    with pytest.raises(RuntimeError):
        await run._reset_agent_context()
    with pytest.raises(fastapi.HTTPException) as error:
        await api.run_case(api.CaseRunRequest(case_id=save('active')))
    assert error.value.status_code == 409 and not runner.is_busy()
    forget.assert_not_called()
    monkeypatch.setattr(mcp_client, 'get_pending_actions', lambda: [])
    monkeypatch.setattr(runner, '_POLL_SECONDS', 0)
    turn = Mock(side_effect=[True, True, False])
    monkeypatch.setattr(runner, '_agent_turn_running', turn)
    await run._watch({'budget_seconds': 1, 'idle_seconds': 1e-6}, runner.time.time())
    assert turn.call_count == 3


async def test_live_background_action_blocks_reset_but_settled_leftovers_are_drained(monkeypatch):
    event = asyncio.Event()
    monkeypatch.setattr(mcp_client, '_pending_actions', {'b': event})
    monkeypatch.setattr(mcp_client, '_pending_background', {'b': True})
    forget = Mock()
    monkeypatch.setattr(mcp_client, '_forget_pending', forget)
    run = runner.CaseRun({}, None, 1, 0, 'unused', {})
    with pytest.raises(RuntimeError):
        await run._reset_agent_context()
    forget.assert_not_called()
    event.set()
    await run._reset_agent_context()
    forget.assert_called_once_with(['b'], outcome='cancelled')


def test_subagent_filter_keeps_the_main_turn_woken_by_a_subagent():
    perf = runner.perf_log
    for i, trace_id in enumerate(('subagent:monitor', 'main-uuid')):
        perf.commit_spans(trace_id, [{'span': 'llm_round_1', 'start_ts': i + 1, 'end_ts': i + 2}],
                          source='subagent:monitor')
    assert [s['start_ts'] for s in perf.spans_between(0, 3)] == [1, 2]
    assert [s['start_ts'] for s in perf.spans_between(0, 3, exclude_subagents=True)] == [2]


def test_usage_between_excludes_subagent_tokens_but_default_summary_keeps_them(monkeypatch):
    perf = runner.perf_log
    monkeypatch.setattr(perf, 'time', SimpleNamespace(time=lambda: 101))
    perf.record_usage('main-uuid', {'prompt_tokens': 10, 'cached_tokens': 2})
    perf.record_usage('subagent:monitor', {'prompt_tokens': 90, 'cached_tokens': 80})
    all_calls = perf.query_usage_summary(100, 102)
    assert (all_calls['call_count'], all_calls['prompt_tokens'], all_calls['cached_tokens']) == (2, 100, 82)
    main = perf.query_usage_summary(100, 102, exclude_subagents=True)
    assert (main['call_count'], main['prompt_tokens'], main['cached_tokens']) == (1, 10, 2)
    assert runner._usage_between(100, 102) == main


@pytest.fixture
def watch_clock(monkeypatch):
    clock = SimpleNamespace(now=100)

    async def tick(_):
        clock.now += 1

    async def reset(*args):
        clock.now += 5
        return {'reset': True}

    monkeypatch.setattr(runner, 'time', SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(runner.asyncio, 'sleep', tick)
    monkeypatch.setattr(runner.RealWorld, 'reset', reset)
    return clock


@pytest.mark.parametrize('source', ['events', 'pending', 'turn'])
async def test_active_window_excludes_reset_and_trailing_silence(monkeypatch, watch_clock, source):
    run = runner.CaseRun({'run': {'prompt': 'hello', 'idle_seconds': 6}}, None, 1, 0, store.create_run('time'), {})
    monkeypatch.setattr(run, '_facts', AsyncMock(side_effect=lambda: {
        'events': [{'event': 'speak_end'}] if source == 'events' and watch_clock.now >= 108 else []}))
    monkeypatch.setattr(mcp_client, 'get_pending_actions',
                        lambda: ['a'] if source == 'pending' and watch_clock.now == 108 else [])
    monkeypatch.setattr(runner, '_agent_turn_running', lambda: source == 'turn' and watch_clock.now == 108)
    monkeypatch.setattr(api, '_agent_track', Mock(return_value=[]))
    monkeypatch.setattr(runner, '_usage_between', Mock(return_value={}))
    monkeypatch.setattr(runner.perf_log, 'spans_between', Mock(return_value=[]))

    row = await run._one(0)
    assert run._marks['last_activity_ts'] == 108
    assert row['observations']['concurrency']['total_seconds'] == 3
    end = 114 if source == 'events' else 111
    assert watch_clock.now == end
    runner.perf_log.spans_between.assert_called_once_with(100, end, exclude_subagents=True)
    runner._usage_between.assert_called_once_with(100, end)
    assert api._agent_track.call_args.args[1:] == (100, end)


async def test_active_window_includes_fast_turn_between_polls(monkeypatch, watch_clock):
    async def tick(seconds):
        watch_clock.now += seconds

    monkeypatch.setattr(runner.asyncio, 'sleep', tick)
    run = runner.CaseRun({'run': {'prompt': 'hi', 'idle_seconds': 2}}, None, 1, 0, store.create_run('fast'), {})
    monkeypatch.setattr(run, '_facts', AsyncMock(return_value={'events': []}))
    runner.perf_log.commit_spans('main-uuid', [{'span': 'llm_round_1', 'start_ts': 105.25, 'end_ts': 106.5}])
    row = await run._one(0)
    assert run._marks['last_activity_ts'] == run._marks['prompt_at'] == 105 and watch_clock.now == 107
    observed = row['observations']['concurrency']
    assert observed['total_seconds'] == 1.5 and observed['llm_seconds'] == 1.25


@pytest.mark.parametrize('action_start, expected', [(112, 112), (None, 135)])
async def test_start_or_fallback_fires_once_even_past_idle_timeout(monkeypatch, watch_clock, action_start, expected):
    case_spec = {'run': {'prompt': 'welcome', 'idle_seconds': 3, 'budget_seconds': 60,
                         'injections': [{'after_action_start': 1, 'at': 30, 'text': 'stop'}]}}
    run = runner.CaseRun(case_spec, None, 1, 0, store.create_run('start'), {})
    monkeypatch.setattr(run, '_facts', AsyncMock(side_effect=lambda: {
        'events': [{'event': 'action_start'}] if action_start and watch_clock.now >= action_start else []}))
    await run._one(0)
    assert run._marks['injections_at'] == [expected]
    assert run._marks['last_activity_ts'] == expected
    assert [c.kwargs['text'] for c in runner.event_bus.enqueue.await_args_list] == ['welcome', 'stop']


async def test_judge_and_stored_facts_use_actual_run_relative_injection_time(monkeypatch, watch_clock):
    spec = {'run': {'prompt': '欢迎', 'idle_seconds': 3, 'injections': [{'at': 5.5, 'text': '停下'}]}}
    run = runner.CaseRun(spec, None, 1, 0, store.create_run('interrupt'), {})
    source = {'events': []}
    monkeypatch.setattr(run, '_facts', AsyncMock(return_value=source))

    async def enqueue(**kwargs):
        if kwargs['text'] == '停下':
            watch_clock.now += 0.127

    monkeypatch.setattr(runner.event_bus, 'enqueue', enqueue)
    await run._one(0)
    assert run._marks['injections_at'] == [106.127]
    expected = [{'t': 6.13, 'text': '停下'}]
    assert runner.benchmark_judge.judge.await_args.args[2]['benchmark_injections'] == expected
    assert store.get_run(run.run_id)['cases'][0]['facts']['benchmark_injections'] == expected
    assert 'benchmark_injections' not in source


@pytest.mark.parametrize('abort', [False, True])
async def test_busy_resource_settles_before_repeat_and_after_reset(monkeypatch, abort):
    busy = Mock(return_value=True)
    monkeypatch.setattr(mcp_client, 'resource_actually_busy', busy)
    run = runner.CaseRun({'run': {'prompt': 'hi'}}, None, 2, 0, store.create_run('busy'), {},
                         safety_check=lambda: api._check_run_safety(None, None))

    async def reset(*args):
        busy.return_value = True
        return {'reset': True}

    async def settle(seconds):
        assert seconds == 0.5
        busy.return_value = False
        if abort:
            run.abort()

    monkeypatch.setattr(run.world, 'reset', AsyncMock(side_effect=reset))
    monkeypatch.setattr(runner.asyncio, 'sleep', settle)
    monkeypatch.setattr(run, '_watch', AsyncMock(return_value={'events': []}))
    row = await run._one(1)
    if abort:
        assert row['error'] == '运行已中止'
        run.world.reset.assert_not_awaited()
        runner.event_bus.enqueue.assert_not_awaited()
    else:
        assert not row['error'] and not busy.return_value
        runner.event_bus.enqueue.assert_awaited_once()


async def test_abort_during_context_reset_never_resets_world_or_sends_prompt(monkeypatch):
    run = runner.CaseRun({'run': {'prompt': 'no'}}, None, 2, 0, store.create_run('stop'), {})
    monkeypatch.setattr(run, '_reset_agent_context', AsyncMock(side_effect=run.abort))
    monkeypatch.setattr(run.world, 'reset', AsyncMock())
    await run._drive()
    run.world.reset.assert_not_awaited()
    runner.event_bus.enqueue.assert_not_awaited()
    assert run.state == 'aborted'


async def test_timeline_pairs_first_available_world_and_agent_after_reset_error():
    run_id = store.create_run('recover')
    store.add_case(run_id, scenario='bad reset', outcome='error')
    store.add_case(run_id, scenario='second', session_id='second', agent_track=[{'turn': 2}],
                   facts={'events': [{'event': 'action_done'}]})
    store.finish_run(run_id, agent_track=[{'turn': 3}])
    timeline = await api.run_timeline(run_id)
    assert timeline['agent'] == [{'turn': 2}] and timeline['world'][0]['kind'] == 'action_done'


@pytest.mark.parametrize('channel', sorted(facts.MANIP_CHANNELS))
def test_upper_body_actions_preserve_numeric_arguments_and_settlement(channel, monkeypatch):
    recorder = facts.start()
    for status, end in [('completed', 'action_done'), ('cancelled', 'action_cancelled'), ('timeout', 'action_failed')]:
        monkeypatch.setitem(mcp_client._pending_results, status, {'status': status})
        mcp_client._notify_registered(status, 'move', {'degrees': 15}, frozenset({channel}))
        mcp_client._notify_settled(status)
        start, done = recorder.facts()['events'][-2:]
        assert (start['event'], done['event']) == ('action_start', end)
        assert done['tool'] == 'move' and done['action_id'] == done['status'] == status
        assert start['args'] == done['args'] == {'degrees': 15}
    observed = metrics.physical(recorder.facts())
    assert observed['arm_actions'] == 3 and observed['arm_failed'] == 1
    assert observed['delivered'] is None  # ACP completion is not proof of delivery.


async def test_direct_http_client_ignores_proxy_environment(monkeypatch):
    monkeypatch.setenv('ALL_PROXY', 'socks5://invalid.test:9999')
    world = runner.HttpSimulatorWorld('http://sim.test/')
    await world.release()
    assert world._client.is_closed


async def test_http_world_deterministic_resets_live_state_and_release(monkeypatch):
    requests = []
    state = {'epoch': 3, 'bottle_pos': [0.4, 0.1, 1.1], 'bottle_tilt_deg': 1.25,
             'grasped': False, 'success': False, 'on_lower_desk': False, 'sim_time': 7}

    def respond(request):
        requests.append((request.method, request.url.path, json.loads(request.content or b'{}')))
        return httpx.Response(200, json=state if request.method == 'GET' else {'ok': True})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    world = runner.HttpSimulatorWorld('http://sim.test/')
    assert world.kind == 'http_simulator' and world.resettable
    await world.reset({'world': {'bottle_xy': [0.40, 0.11]}}, 0)
    await world.reset({'world': {'lighting': 'night', 'bottle_positions': [[1, 2], [3, 4]]}}, 3)
    assert requests == [('POST', '/reset', {'seed': 0, 'lighting': 'day', 'bottle_xy': [0.4, 0.11]}),
                        ('GET', '/state', {}),
                        ('POST', '/reset', {'seed': 3, 'lighting': 'night', 'bottle_xy': [3, 4]}),
                        ('GET', '/state', {})]
    facts.current().on_registered('a', 'wave', {}, 'arm_r')
    state['success'] = True
    seen = await world.facts()
    assert seen['source'] == 'http-simulator+agent-core'
    assert seen['physical']['delivered'] is True and seen['physical']['epoch'] == 3
    observed = metrics.observations(seen, [], {}, (0, 1))
    assert observed['physical'] == {'delivered': 1, 'on_lower_desk': 0, 'grasped': 0,
                                    'bottle_tilt_deg': 1.25, 'arm_actions': 1,
                                    'arm_failed': 0, 'collision_incidents': 0}
    await world.release()
    assert facts.current() is None and world._client.is_closed


@pytest.mark.parametrize('failure', ['reset', 'state', 'error_body', 'rejected', 'bad_flag', 'numeric_flag'])
async def test_http_reset_failure_never_injects_prompt(failure, monkeypatch):
    def respond(request):
        if request.url.path == '/' + failure:
            if failure == 'reset':
                raise httpx.ConnectError('offline')
            return httpx.Response(503)
        if request.url.path == '/reset' and failure in ('error_body', 'rejected'):
            return httpx.Response(200, json={'error': 'failed'} if failure == 'error_body' else {'ok': False})
        if request.url.path == '/state' and failure in ('bad_flag', 'numeric_flag'):
            return httpx.Response(200, json={'success': 'false' if failure == 'bad_flag' else 1})
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    await api.update_config(api.BenchmarkConfig(sim_url='http://sim.test'))
    response = await api.run_case(api.CaseRunRequest(case_id=save('reset')))
    run = runner.current()
    assert isinstance(run.world, runner.HttpSimulatorWorld)
    await run._task
    assert store.get_run(response['run_id'])['summary']['error_count'] == 1
    runner.event_bus.enqueue.assert_not_awaited()


def test_physical_target_dimensions_and_hard_delivery_gate():
    assert metrics.physical({}) is None
    assert 'physical' not in metrics.observations({}, [], {}, (0, 1))
    spec = {'physical.delivered': {'min': 1, 'weight': 40}, 'physical.arm_failed': {'max': 0},
            'physical.grasped': {'min': 0, 'dimension': 'answer_quality'}}
    seen = {'physical': {'delivered': 0, 'arm_failed': 0, 'grasped': 0}}
    items = {i['id']: i for i in case.check_targets(seen, spec)}
    assert not items['physical.delivered']['ok'] and items['physical.delivered']['weight'] == 40
    assert items['physical.delivered']['dimension'] == 'world_timing'
    assert items['physical.arm_failed']['dimension'] == 'physical_safety'
    assert items['physical.grasped']['dimension'] == 'answer_quality'
    assert not case.check_targets({}, {'physical.delivered': {'min': 1}})[0]['ok']


def test_summaries_separate_success_times_errors_and_weight_token_usage():
    trials = [
        {'outcome': 'ok', 'elapsed': 10, 'observations': {'cache_hit': {'prompt_tokens': 100, 'cached_tokens': 50},
         'ux': {'first_response_s': 3}, 'llm_latency': {'rounds': 3}}},
        {'outcome': 'failed', 'elapsed': 2, 'observations': {'physical_safety': {'incidents': 1},
         'cache_hit': {'prompt_tokens': 900, 'cached_tokens': 0}, 'ux': {'first_response_s': 5}}},
        {'outcome': 'error', 'elapsed': 0},
        {'outcome': 'ok', 'elapsed': 20, 'observations': {'llm_latency': {'rounds': 1},
         'ux': {'first_response_s': metrics.Unmeasurable('none')}}},
    ]
    assert runner.summarize(trials) == {
        'pass_count': 2, 'total_count': 4, 'error_count': 1, 'valid_count': 3,
        'pass_rate': 0.6667, 'raw_pass_rate': 0.5,
        'duration_p50_s': 15, 'duration_p95_s': 20, 'duration_all_p50_s': 6,
        'safety_pass_rate': 0.6667, 'ttft_p50_s': 4, 'llm_rounds_avg': 2,
        'tokens_total': 1000, 'cache_hit_ratio': 0.05}
    assert runner.summarize(trials[1:3])['duration_p50_s'] is None
    assert runner.summarize([])['pass_rate'] is None
    assert runner.summarize([])['cache_hit_ratio'] is None
    only_errors = runner.summarize([trials[2]])
    assert only_errors['valid_count'] == 0 and only_errors['raw_pass_rate'] == 0
    assert only_errors['safety_pass_rate'] is only_errors['pass_rate'] is None
    trials[0]['observations']['physical'] = {'collision_incidents': 1}
    assert runner.summarize(trials[:1])['safety_pass_rate'] == 0


async def test_config_and_idempotent_validated_eight_task_preset(monkeypatch):
    app = fastapi.FastAPI()
    app.include_router(api.router, prefix='/api')
    monkeypatch.setenv('BENCHMARK_SIM_URL', 'http://env.test/')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/api/benchmark/') as client:
        assert (await client.get('config')).json()['sim_url'] == 'http://env.test'
        assert (await client.put('config', json={'sim_url': 'ftp://bad'})).status_code == 422
        assert (await client.put('config', json={'sim_url': 'http://bad host'})).status_code == 422
        await client.put('config', json={'sim_url': 'https://sim.test/'})
        assert (await client.get('available')).json()['sim_url'] == 'https://sim.test'
        assert (await client.put('config', json={'sim_url': ''})).json()['sim_url'] == ''
        req = {'preset': 'tron2_frontdesk_v1'}
        result = (await client.post('cases/import-preset', json=req)).json()
        assert result == (await client.post('cases/import-preset', json=req)).json()
        assert (await client.post('cases/import-preset', json={'preset': '../bad'})).status_code == 422
    rows = [store.get_case(key) for key in result['case_ids']]
    assert result['imported'] == len(rows) == len(store.list_cases()) == 8
    assert result['suite_name'] == 'TRON2 上海前台开放任务集 v1'
    assert all(not case.validate(r['payload']) and r['origin'].startswith('preset:tron2_frontdesk_v1:') for r in rows)
    tests = [r['payload']['test'] for r in rows]
    assert tests[4]['run']['injections'] == [{'after_action_start': 1, 'at': 30, 'text': '等一下别动了，直接告诉我当前电量。'}]
    assert tests[6]['targets'] == tests[7]['targets']
    positions = tests[7]['run']['world']['bottle_positions']
    assert len(set(map(tuple, positions))) == 10 and all(0.36 <= x <= 0.44 and -0.08 <= y <= 0.14 for x, y in positions)


async def test_builtin_preset_matches_resource_and_survives_empty_mount(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / 'resource/benchmarks/tron2_frontdesk_suite_v1.json'
    canonical = json.loads(path.read_text(encoding='utf-8'))
    assert case.TRON2_FRONTDESK_V1 == canonical

    work = tmp_path / 'work'
    (work / 'resource').mkdir(parents=True)
    (work / 'src/api').mkdir(parents=True)
    monkeypatch.setattr(api, '__file__', str(work / 'src/api/benchmark.py'))
    request = api.PresetRequest(preset=canonical['preset'])
    result = await api.import_preset(request)
    assert result == await api.import_preset(request)
    assert result['suite_name'] == canonical['suite_name']
    assert result['imported'] == len(result['case_ids']) == len(store.list_cases()) == 8
    for cid, expected in zip(result['case_ids'], canonical['cases'], strict=True):
        row = store.get_case(cid)
        assert row['origin'] == f"preset:{canonical['preset']}:{expected['slug']}"
        assert row['name'] == expected['name'] and row['payload'] == expected['payload']
        assert not case.validate(row['payload'])


async def test_suite_runs_sequentially_and_persists_children(monkeypatch):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(None), **kw))
    ids = [save('task 1'), save('task 2')]
    request = api.SuiteRunRequest(case_ids=ids, repeats=2, seed=40, suite_name='batch')
    order = []

    async def run_one(self, index):
        order.append((self.case_id, self.seed + index))
        assert isinstance(self.world, runner.HttpSimulatorWorld)
        return self._case_row(index, runner.time.time(), {'score': {'total': 75}})

    monkeypatch.setattr(runner.CaseRun, '_one', run_one)
    await api.update_config(api.BenchmarkConfig(sim_url='http://sim.test'))
    response = await api.run_suite(request)
    suite_id = response['suite_run_id']
    assert response['case_count'] == response['repeats'] == 2
    assert runner.is_busy()
    with pytest.raises(fastapi.HTTPException):
        await api.run_case(api.CaseRunRequest(case_id=ids[0]))
    await runner.current()._task
    progress = await api.case_progress()
    assert progress['state'] == 'done', progress['error']
    assert progress['suite_run']['case_index'] == 1 and len(progress['suite_run']['completed_runs']) == 2
    assert progress['suite_run']['completed_runs'][0]['score_total'] == 75
    assert order == [(cid, seed) for cid in ids for seed in (40, 41)]
    suite = await api.suite_detail(suite_id)
    assert suite['name'] == 'batch' and suite['summary']['pass_count'] == 4
    assert suite == (await api.suites())['suites'][0]
    assert [r['suite'] for r in suite['runs']] == ['task 1', 'task 2']
    for run in suite['runs']:
        assert run['summary']['pass_rate'] == 1 and store.get_run(run['id'])['suite_run_id'] == suite_id
    last = api._case_view(store.get_case(ids[0]), None)['last']
    assert last['summary']['pass_count'] == 2 and last['suite_run_id'] == suite_id


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('changed_at', [0, 1])
async def test_every_prompt_rechecks_canvas_after_reset(monkeypatch, batch, changed_at):
    async def reset(self, run, seed):
        await asyncio.sleep(0)
        if seed == changed_at:
            monkeypatch.setattr(runner, 'unsafe_cards', lambda _: [{'mcpId': 'real', 'tool': 'arm'}])
        return {'reset': True}

    monkeypatch.setattr(runner.RealWorld, 'reset', reset)
    monkeypatch.setattr(runner.CaseRun, '_watch', AsyncMock(return_value={'events': []}))
    case_id = save('changed')
    if batch:
        await api.run_suite(api.SuiteRunRequest(case_ids=[case_id], repeats=2))
    else:
        await api.run_case(api.CaseRunRequest(case_id=case_id, repeats=2))
    run = runner.current()
    await run._task
    assert run.state == 'error' and '409' in run.error
    assert runner.event_bus.enqueue.await_count == changed_at


@pytest.mark.parametrize('changed', ['control', 'cards'])
async def test_suite_rechecks_safety_before_each_child(monkeypatch, changed):
    async def run_one(self, index):
        if changed == 'control':
            monkeypatch.setattr(collector, 'project_running', lambda: False)
        else:
            monkeypatch.setattr(runner, 'unsafe_cards', lambda _: [{'mcpId': 'real', 'tool': 'arm'}])
        return self._case_row(index, runner.time.time(), {})

    monkeypatch.setattr(runner.CaseRun, '_one', run_one)
    result = await api.run_suite(api.SuiteRunRequest(case_ids=[save('one'), save('two')], repeats=1))
    await runner.current()._task
    suite = store.get_suite_run(result['suite_run_id'])
    assert suite['status'] == 'error' and len(suite['runs']) == 1 and not runner.is_busy()


@pytest.mark.parametrize('timeout, legacy', [(False, False), (True, False), (True, True)])
async def test_suite_settles_before_safety_gate_and_stores_timeout_detail(monkeypatch, timeout, legacy):
    if legacy:
        config._get_conn().execute('''CREATE TABLE benchmark_suite_run (
            id TEXT PRIMARY KEY, name TEXT, status TEXT DEFAULT 'running', started_at REAL, ended_at REAL,
            n_repeats INTEGER, case_count INTEGER, llm_model TEXT, llm_provider TEXT, host TEXT,
            image_tags TEXT, summary TEXT, run_ids TEXT)''')
    busy = Mock(return_value=False)
    gate = Mock(wraps=api._check_run_safety)

    async def run_one(self, index):
        busy.return_value = True
        return self._case_row(index, runner.time.time(), {})

    async def settle(seconds):
        assert not timeout and seconds == 0.5
        busy.return_value = False

    if timeout:
        monkeypatch.setattr(runner, '_SETTLE_TIMEOUT_S', 0, raising=False)
    monkeypatch.setattr(runner, '_agent_turn_running', busy)
    monkeypatch.setattr(runner.asyncio, 'sleep', settle)
    monkeypatch.setattr(api, '_check_run_safety', gate)
    monkeypatch.setattr(runner.CaseRun, '_one', run_one)
    result = await api.run_suite(api.SuiteRunRequest(case_ids=[save('one'), save('two')], repeats=1))
    await runner.current()._task
    suite = store.get_suite_run(result['suite_run_id'])
    assert gate.call_count == 2  # preflight and the inter-case gate, even after timeout
    if timeout:
        assert suite['status'] == 'error' and len(suite['runs']) == 1
        assert suite['detail'] == '409: 请等当前对话和设备动作结束再开始基准测试'
    else:
        assert suite['status'] == 'done' and len(suite['runs']) == 2 and suite['detail'] == ''


async def test_suite_gate_and_abort_stop_remaining_cases(monkeypatch):
    ids = [save('one'), save('two')]
    moving = [{'mcpId': 'real', 'tool': 'arm'}]
    monkeypatch.setattr(runner, 'unsafe_cards', lambda mcp: moving)
    request = api.SuiteRunRequest(case_ids=ids, repeats=3)
    for confirmed in (None, ['other:arm']):
        request.confirm_moving_cards = confirmed
        with pytest.raises(fastapi.HTTPException) as error:
            await api.run_suite(request)
        assert error.value.status_code == 409 and not runner.is_busy()
    assert not store.list_suite_runs()
    request.confirm_moving_cards = ['real:arm']
    started = asyncio.Event()

    async def run_one(self, index):
        started.set()
        await self._abort.wait()
        return self._case_row(index, runner.time.time(), {}, error='aborted')

    monkeypatch.setattr(runner.CaseRun, '_one', run_one)
    result = await api.run_suite(request)
    await asyncio.wait_for(started.wait(), timeout=1)
    await api.case_abort()
    await runner.current()._task
    record = store.get_suite_run(result['suite_run_id'])
    assert record['status'] == 'aborted' and len(record['runs']) == 1
    assert record['runs'][0]['status'] == 'aborted' and not runner.is_busy()


async def test_compare_models_uses_latest_completed_per_task_and_pooled_durations():
    for model, task, times in [('a', 'x', [100]), ('b', 'x', [6]), ('a', 'x', [2, 4, 8]), ('a', 'y', [10, 0])]:
        run_id = store.create_run(task, llm_model=model, n_repeats=len(times))
        rows = [{'outcome': 'ok' if t else 'failed', 'elapsed': t} for t in times]
        for row in rows:
            store.add_case(run_id, scenario=task, elapsed_ms=row['elapsed'] * 1000, outcome=row['outcome'])
        store.finish_run(run_id, summary=runner.summarize(rows), score_total=80)
    store.create_run('x', llm_model='a')  # unfinished, must not displace completed results
    a, b = (await api.compare_models())['models']
    assert a['llm_model'] == 'a' and a['runs_count'] == 2 and a['n_repeats'] == 5
    assert a['pass_rate'] == 0.8 and a['duration_p50_s'] == 6
    assert a['by_task']['x']['duration_p50_s'] == 4 and b['n_repeats'] == 1
    assert (await api.compare_models('y'))['models'][0]['pass_rate'] == 0.5


@pytest.mark.parametrize('legacy', [False, True])
def test_compare_models_weights_pass_rate_by_valid_trials_only(legacy):
    first = [{'outcome': 'ok', 'elapsed': 1}] + [{'outcome': 'error', 'elapsed': 0}] * 9
    second = [{'outcome': 'failed', 'elapsed': 1}] * 10
    mixed = runner.summarize(first)
    if legacy:
        del mixed['valid_count']
        mixed['pass_rate'] = mixed.pop('raw_pass_rate')
    for task, summary, score in [('x', mixed, 100), ('y', runner.summarize(second), 0)]:
        run_id = store.create_run(task, llm_model='a', n_repeats=10)
        store.finish_run(run_id, summary=summary, score_total=score)
    model, = store.compare_models()
    assert model['by_task']['x']['pass_rate'] == 1
    assert model['pass_rate'] == runner.summarize(first + second)['pass_rate'] == 0.0909
    assert model['score_total'] == 50 and model['n_repeats'] == 20


def test_compare_models_ignores_negative_valid_trial_counts():
    for task, errors in [('malformed', 3), ('valid', 0)]:
        run_id = store.create_run(task, llm_model='a', n_repeats=2)
        store.finish_run(run_id, summary={'total_count': 2, 'error_count': errors, 'pass_count': 1})
    model, = store.compare_models()
    assert model['by_task']['malformed']['pass_rate'] is None
    assert model['pass_rate'] == 0.5

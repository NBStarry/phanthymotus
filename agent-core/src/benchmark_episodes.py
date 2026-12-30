"""从已存的 benchmark 重复和原始会话导出训练样本，不从时间线重建消息。"""

import copy
import hashlib
import json
import sys
from collections.abc import Iterable, Iterator

import chat_history

SCHEMA_VERSION = 'motus.episode.v1'


def _bound_tools() -> list[dict]:
    # 不为导出初始化 agent。取 schema 会重置 _bound_instance_ids，
    # 在浅拷贝上读取，避免改动正在处理指令的实例。
    agent = getattr(sys.modules.get('event'), 'llm', None)
    if agent is None:
        return []
    try:
        tools = copy.copy(agent)._get_bound_tool_schemas()
    except Exception:
        return []
    return tools if isinstance(tools, list) else []


def _messages(session_id: str) -> list[dict]:
    if not session_id:
        return []
    # get_session_turns 按 turn_index 排序，已删除的会话返回空列表。
    return [message for turn in chat_history.get_session_turns(session_id)
            for message in turn.get('messages') or []]


def _world(facts, physical) -> dict:
    facts = facts if isinstance(facts, dict) else {}
    epoch = xy = None
    for source in (facts.get('physical'), facts, physical):
        if not isinstance(source, dict):
            continue
        if epoch is None:
            epoch = source.get('sim_epoch')
        if epoch is None:
            epoch = source.get('epoch')
        if xy is None:
            pos = source.get('bottle_xy') or source.get('bottle_pos')
            if isinstance(pos, list) and len(pos) >= 2 and all(type(n) in (int, float) for n in pos[:2]):
                xy = pos[:2]
    return {'robot': 'tron2', 'sim_epoch': epoch, 'bottle_xy': xy}


def _dedup_key(task_id: str, messages: list[dict]) -> str:
    """只规范化去重依据；保留调用顺序，不改原消息和参数字符串。"""
    calls, final = [], ''
    for message in messages:
        if message.get('role') != 'assistant':
            continue
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(p['text'] for p in content
                              if isinstance(p, dict) and isinstance(p.get('text'), str))
        if isinstance(content, str) and content.strip():
            final = content.strip()
        for call in message.get('tool_calls') or []:
            fn = call.get('function') or {}
            args = fn.get('arguments', '')
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    pass  # 不是合法 JSON 时使用原文。
            calls.append([fn.get('name', ''), args])
    canonical = json.dumps({'task': task_id, 'tools': calls, 'final': final},
                           sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _episode(run: dict, case: dict, tools: list[dict]) -> dict:
    run_id = run['id']
    suite_id = run.get('suite_run_id') or ''
    index = case['repeat_idx']
    task_id = case['scenario']
    model = run['llm_model']
    messages = _messages(case.get('session_id') or run.get('session_id'))
    observations = case.get('observations')
    physical = observations.get('physical') if isinstance(observations, dict) else None
    return {
        'schema_version': SCHEMA_VERSION,
        'episode_id': f"{suite_id or 'standalone'}/{run_id}/r{index:02d}",
        'stage': 'rtf',
        'run_id': run_id, 'suite_run_id': suite_id,
        'repeat_idx': index, 'seed': case['seed'],
        'task_id': task_id, 'scenario': case['scenario'],
        'world': _world(case.get('facts'), physical),
        'policy': {'model': model, 'provider': run['llm_provider'],
                   'base_model': model, 'adapter': None},
        'messages': messages,
        'messages_source': 'chat_history' if messages else 'unavailable',
        'system_source': ('messages' if messages and messages[0].get('role') == 'system'
                          else 'unavailable'),
        'tools': tools,
        'tools_source': 'live_bound' if tools else 'unavailable',
        'outcome': {
            'ok': bool(case['ok']), 'outcome': case['outcome'],
            'score': case['score'], 'elapsed_ms': case['elapsed_ms'],
            'physical': physical,
            'safety_incidents': physical.get('collision_incidents') if isinstance(physical, dict) else None,
            'failures': case['assertions'],
        },
        'dedup_key': _dedup_key(task_id, messages),
        'correction': {
            'source_failed_episode_id': None, 'teacher_model': None,
            'prefix_turn_index': None, 'divergence_step': None,
            'chosen_action': None, 'rejected_action': None,
        },
    }


def iter_episodes(runs: Iterable[dict | None]) -> Iterator[dict]:
    tools = _bound_tools()
    for run in runs:
        if run is None:  # 批次还在，但该子运行已被单独删除。
            continue
        for case in run['cases']:
            yield _episode(run, case, tools)

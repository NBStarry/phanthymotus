"""Hub contract tests with private SQLite storage and no external HTTP."""

import importlib.util
import stat
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

spec = importlib.util.spec_from_file_location('modelforge_hub', Path(__file__).parents[1] / 'app.py')
hub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hub)

ADMIN = '/api/admin'
AUTH = {'x-api-key': 'test-key'}
CORE = {'imageRef': 'reg/mf/core:one', 'registryImage': 'core', 'tag': 'one',
        'category': 'core', 'name': 'Agent Core', 'acc_arch': 'agnostic', 'cpu_arch': 'amd64',
        'cards': [{'name': 'decision_core', 'type': 'controller'}]}


@pytest.fixture(autouse=True)
def upstream(tmp_path, monkeypatch):
    monkeypatch.setenv('MODELFORGE_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('MODELFORGE_ADMIN_KEY', 'test-key')
    for key in ('OVERLAY_MODE', 'UPSTREAM_URL', 'PUBLIC_URL'):
        monkeypatch.delenv('MODELFORGE_' + key, raising=False)
    get = Mock(return_value=httpx.Response(200, json={'ok': True, 'data': []},
                                           request=httpx.Request('GET', 'https://upstream.test')))
    monkeypatch.setattr(hub.httpx, 'get', get)
    return get


@pytest.fixture
def client():
    with TestClient(hub.app) as c:
        yield c


def register(client, **kwargs):
    response = client.post(ADMIN + '/register', headers=AUTH, json={**CORE, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


def response(**kwargs):
    return httpx.Response(200, request=httpx.Request('GET', 'https://upstream.test'), **kwargs)


def test_key_generation_and_persistent_storage(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv('MODELFORGE_ADMIN_KEY')
    path = tmp_path / '.admin_key'
    for _ in range(2):
        with TestClient(hub.app) as client:
            if not _:
                key = path.read_text().strip()
                assert len(key) == 43 and stat.S_IMODE(path.stat().st_mode) == 0o600
            auth = {'Authorization': f'Bearer {key}'}
            assert client.get(ADMIN + '/settings', headers=auth).status_code == 200
    assert caplog.text.count(str(path)) == 1 and key not in caplog.text
    assert (tmp_path / 'modelforge.db').is_file()


@pytest.mark.parametrize('method,path', [('GET', '/releases'), ('POST', '/register'),
                                        ('POST', '/releases/1/channel'), ('DELETE', '/releases/1'),
                                        ('GET', '/settings'), ('PUT', '/settings')])
def test_admin_requires_auth_before_body_validation(client, method, path):
    for headers in ({}, {'x-api-key': 'wrong'}, {'Authorization': 'Bearer invalid'}):
        assert client.request(method, ADMIN + path, headers=headers).status_code == 401


def test_register_channel_visibility_and_retraction(client):
    assert client.get('/health').json() == {'ok': True, 'service': 'modelforge-hub', 'overlay': True}
    assert client.get('/', follow_redirects=False).headers['location'] == '/admin'
    result = register(client)
    record = result['data']
    assert record['channel'] == 'unlisted' and record['approved_at'] is None
    assert result['test_command'] == 'curl -fsSL http://testserver/run-pr-image.sh | sudo bash -s -- reg/mf/core:one'
    assert register(client, notes='retry')['data']['id'] == record['id']
    path = f"{ADMIN}/releases/{record['id']}"
    assert client.post(path + '/channel', headers=AUTH, json={'channel': 'bad'}).status_code == 422
    assert client.post(ADMIN + '/register', headers=AUTH, json={**CORE, 'channel': 'bad'}).status_code == 422
    for channel, visible in [('unlisted', []), ('preview', ['preview']), ('release', ['preview', 'release']),
                             ('ga', ['preview', 'release', 'ga', 'bad', None]), ('unlisted', [])]:
        change = client.post(path + '/channel', headers=AUTH, json={'channel': channel})
        assert change.status_code == 200
        row = change.json()['data']
        assert row['notes'] == 'retry'
        if channel == 'preview':
            assert row['approved_at'] == row['published_at'] > record['published_at']
        for query in ('ga', 'release', 'preview', 'bad', None):
            params = {'channel': query} if query else {}
            catalog = client.get('/api/images', params=params).json()
            assert catalog['ok'] and catalog['generatedAt'].endswith('Z')
            assert bool(catalog['data']) == (query in visible)
    rows = client.get(ADMIN + '/releases?channel=unlisted&category=core&q=ReTRY', headers=AUTH).json()
    assert rows['data'] == [row]
    assert rows['counts'] == {'all': 1, 'unlisted': 1, 'preview': 0, 'release': 0, 'ga': 0}
    assert client.get(ADMIN + '/releases?q=missing', headers=AUTH).json()['data'] == []
    assert client.delete(path, headers=AUTH).status_code == 200
    assert client.delete(path, headers=AUTH).status_code == 404
    assert client.post(path + '/channel', headers=AUTH, json={'channel': 'ga'}).status_code == 404


def test_overlay_dedup_order_metadata_and_stale_fallback(client, upstream, monkeypatch):
    stamp = register(client, channel='ga')['data']['published_at']
    register(client, channel='ga', imageRef='reg/mf/extra:v1', registryImage='extra', category='driver')
    upstream.return_value = response(json={'ok': True, 'data': [
        {'category': 'core', 'registryImage': 'core', 'name': 'upstream', 'description': 'original', 'tags': [
            {'imageRef': CORE['imageRef'], 'publishedAt': stamp},
            {'imageRef': 'official/core:old', 'publishedAt': '2020-01-02T00:00:00Z'},
            {'imageRef': 'official/core:tie', 'publishedAt': stamp},
            {'imageRef': 'official/core:private', 'channel': 'unlisted'},
        ]},
        {'category': 'perception', 'registryImage': 'perception', 'port': 1234,
         'tags': [{'imageRef': 'official/perception:one'}]},
    ]})
    catalog = client.get('/api/images').json()
    assert catalog['source'] == 'modelforge' and catalog['overlay'] is True
    core, upstream_only, local_only = catalog['data']
    assert core['name'] == CORE['name'] and core['description'] == 'original'
    assert core['cards'] == CORE['cards']
    assert [(t['imageRef'], t['source']) for t in core['tags']] == [
        (CORE['imageRef'], 'modelforge'), ('official/core:tie', 'official'), ('official/core:old', 'official')]
    assert upstream_only['port'] == 1234 and upstream_only['tags'][0]['source'] == 'official'
    assert local_only['registryImage'] == 'extra'
    upstream.side_effect = httpx.ConnectError('offline')
    assert client.get('/api/images').json()['data'] == catalog['data']
    assert upstream.call_count == 1
    monkeypatch.setattr(hub, 'CACHE_TTL', 0)
    assert client.get('/api/images').json()['data'] == catalog['data']
    assert upstream.call_count == 2
    local = client.get('/api/images?channel=release').json()['data']
    assert {i['registryImage'] for i in local} == {'core', 'extra'}
    assert all(t['source'] == 'modelforge' for i in local for t in i['tags'])
    client.put(ADMIN + '/settings', headers=AUTH, json={'overlay_mode': False})
    assert client.get('/api/images').json()['data'] == local
    assert upstream.call_count == 3


def test_arch_filter_on_merged_groups(client, upstream):
    register(client, channel='ga', cpu_arch='arm64', acc_arch='jetson-jp6')
    register(client, channel='ga', imageRef='reg/mf/extra:one', registryImage='extra', cpu_arch='amd64')
    upstream.return_value = response(json={'ok': True, 'filter': {'hidden_tags': 3, 'hidden_images': 1}, 'data': [
        {'category': 'core', 'registryImage': 'core', 'tags': [
            {'imageRef': 'official/core:x86', 'cpuArch': 'amd64'},
            {'imageRef': 'official/core:any', 'cpuArch': None, 'accArch': ''}]},
        {'category': 'driver', 'registryImage': 'robot', 'tags': [
            {'imageRef': 'official/robot:one', 'accArch': 'driveos-7'}]},
    ]})
    params = {'channel': 'release', 'acc_arch': 'jetson', 'cpu_arch': 'arm64'}
    catalog = client.get('/api/images', params=params).json()
    assert upstream.call_args.kwargs['params'] == params
    assert catalog['filter'] == {'acc_arch': 'jetson', 'cpu_arch': 'arm64', 'hidden_tags': 6, 'hidden_images': 3}
    core, = catalog['data']
    assert [tag['imageRef'] for tag in core['tags']] == [CORE['imageRef'], 'official/core:any']
    assert core['tags'][0]['accArch'] == 'jetson-jp6'
    assert len(client.get('/api/images').json()['data']) == 3


@pytest.mark.parametrize('path,assignment', [('/install.sh', 'SITE_BASE="{}"'),
                                             ('/run-pr-image.sh', 'SCRIPT_URL="{}/run-pr-image.sh"')])
def test_scripts_cache_rewrite_and_settings(client, upstream, path, assignment, monkeypatch):
    upstream.return_value = response(text=assignment.format(hub.OFFICIAL))
    headers = {'x-forwarded-proto': 'https', 'x-forwarded-host': 'public.test'}
    result = client.get(path, headers=headers)
    assert result.text == assignment.format('https://public.test')
    assert result.headers['content-type'].startswith('text/x-shellscript')
    monkeypatch.setenv('MODELFORGE_PUBLIC_URL', 'https://fallback.test/')
    assert client.get(path, headers=headers).text == assignment.format('https://fallback.test')
    assert upstream.call_count == 1
    values = {'public_url': 'https://hub.test', 'upstream_url': 'https://origin.test', 'overlay_mode': False}
    assert client.put(ADMIN + '/settings', headers=AUTH, json=values).json()['data'] == values
    assert client.get(path, headers=headers).text == assignment.format('https://hub.test')
    assert upstream.call_count == 2 and upstream.call_args.args[0] == 'https://origin.test' + path
    monkeypatch.setattr(hub, 'CACHE_TTL', 0)
    upstream.side_effect = httpx.ReadTimeout('offline')
    assert client.get(path).text == assignment.format('https://hub.test')
    client.put(ADMIN + '/settings', headers=AUTH, json={'public_url': ''})
    assert client.get(path).status_code == 502


def test_proxy_preserves_status_and_raw_query(client, upstream):
    upstream.return_value = httpx.Response(404, json={'message': 'missing'})
    path = '/api/skills/path/one?q=s%20t&q=a+b'
    result = client.get(path)
    assert result.status_code == 404 and result.json() == {'message': 'missing'}
    assert upstream.call_args.args[0] == hub.OFFICIAL + path
    upstream.side_effect = httpx.ConnectError('offline')
    assert client.get(path).status_code == 502
    assert client.post(path).status_code == 405


def test_settings_are_persisted_and_bad_upstreams_degrade(upstream):
    with TestClient(hub.app, root_path='/hub') as client:
        assert client.get(ADMIN + '/settings').status_code == 401
        client.put(ADMIN + '/settings', headers=AUTH, json={'public_url': 'https://mf.test/'})
    with TestClient(hub.app) as client:
        assert client.get(ADMIN + '/settings', headers=AUTH).json()['data']['public_url'] == 'https://mf.test'
        for bad in [response(json={'ok': False, 'data': []}), response(text='not json'),
                    httpx.Response(503, request=httpx.Request('GET', 'https://upstream.test'))]:
            upstream.return_value = bad
            assert client.get('/api/images').json()['data'] == []
        assert upstream.call_count == 3


def test_reject_unsafe_shell_interpolation(client):
    assert client.post(ADMIN + '/register', headers=AUTH, json={**CORE, 'imageRef': 'img;echo'}).status_code == 422
    assert client.get('/install.sh', headers={'x-forwarded-host': 'bad$(echo)'}).status_code == 400
    assert client.put(ADMIN + '/settings', headers=AUTH, json={'public_url': 'file:///tmp'}).status_code == 400

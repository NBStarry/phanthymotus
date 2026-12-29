"""Catalog provenance, without contacting either registry."""
import io
import json
import runpy
from unittest.mock import Mock

import fastapi
import pytest
from fastapi.testclient import TestClient

from api import registry

HUB = 'http://hub.invalid:290'
OFFICIAL = 'https://motus.phanthy.com'


def test_default_and_overridden_resource_center(monkeypatch):
    monkeypatch.delenv('RESOURCE_CENTER_URL', raising=False)
    assert runpy.run_path(registry.__file__)['RESOURCE_CENTER_URL'] == 'http://10.100.121.226:59290'
    monkeypatch.setenv('RESOURCE_CENTER_URL', HUB + '/')
    assert runpy.run_path(registry.__file__)['RESOURCE_CENTER_URL'] == HUB


@pytest.fixture
def fetch(monkeypatch):
    monkeypatch.setattr(registry, 'RESOURCE_CENTER_URL', HUB)
    monkeypatch.setattr(registry, '_current_channel', lambda: 'ga')
    monkeypatch.setattr(registry, '_cache', {})
    monkeypatch.setattr(registry, '_last_filter', registry._last_filter.copy())
    monkeypatch.setattr(registry, '_last_source', registry._last_source.copy())
    request = Mock()
    monkeypatch.setattr(registry.urllib.request, 'urlopen', request)
    return request


def test_overlay_and_tag_sources_survive_catalog_cache(fetch):
    tags = [{'tag': 'mf.1', 'source': 'modelforge'}, {'tag': 'release.1', 'source': 'official'}]
    payload = {'ok': True, 'source': 'modelforge', 'overlay': True,
               'data': [{'category': 'core', 'registryImage': 'core', 'tags': tags}]}
    fetch.return_value = io.BytesIO(json.dumps(payload).encode())
    app = fastapi.FastAPI()
    app.include_router(registry.router)
    with TestClient(app) as client:
        for cached in (False, True):
            result = client.get('/registry/catalog').json()
            assert result['code'] == 200 and result['cached'] is cached
            assert result['source'] == {'url': HUB, 'name': 'ModelForge', 'overlay': True, 'reachable': True}
            assert [t['source'] for t in result['data']['core'][0]['tags']] == ['modelforge', 'official']
    fetch.assert_called_once()
    assert fetch.call_args.args[0].full_url.startswith(HUB + '/api/images?')
    assert registry._last_source['url'] == HUB


def test_official_payload_without_source(fetch, monkeypatch):
    monkeypatch.setattr(registry, 'RESOURCE_CENTER_URL', OFFICIAL)
    fetch.return_value = io.BytesIO(b'{"ok":true,"data":[{"category":"core","tags":[{"tag":"release.1"}]}]}')
    catalog = registry._build_catalog_sync('ga')
    assert catalog['core'][0]['tags'][0]['source'] == ''
    assert registry._last_source == {'url': OFFICIAL, 'name': '官方源', 'overlay': False, 'reachable': True}


@pytest.mark.parametrize('url, name, failure', [
    (HUB, 'ModelForge', OSError('offline')),
    (HUB, 'ModelForge', b'null'),
    (OFFICIAL, '官方源', b'{"ok":true,"data":{}}'),
])
def test_unavailable_or_invalid_catalog_clears_source_status(fetch, monkeypatch, url, name, failure):
    monkeypatch.setattr(registry, 'RESOURCE_CENTER_URL', url)
    registry._last_source.update(overlay=True, reachable=True)
    fetch.side_effect = [io.BytesIO(failure) if isinstance(failure, bytes) else failure]
    assert registry._build_catalog_sync('ga') == registry.empty_catalog()
    assert registry._last_source == {'url': url, 'name': name, 'overlay': False, 'reachable': False}

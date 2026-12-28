"""ModelForge release hub: private approvals, public Motus-compatible catalog."""

import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import Counter
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, StrictBool

OFFICIAL = 'https://motus.phanthy.com'
VISIBLE = {'ga': ('ga',), 'release': ('release', 'ga'), 'preview': ('preview', 'release', 'ga')}
Channel = Literal['unlisted', 'preview', 'release', 'ga']
CACHE_TTL = 300
_cache_lock = Lock()


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def admin_key(root):
    key = os.getenv('MODELFORGE_ADMIN_KEY')
    if key:
        return key
    path = root / '.admin_key'
    if not path.exists():
        key = secrets.token_urlsafe(32)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
            f.write(key + '\n')
        logging.warning('ModelForge admin key generated at %s', path)
        return key
    path.chmod(0o600)
    key = path.read_text().strip()
    if not key:
        raise RuntimeError(f'Empty admin key file: {path}')
    return key


@contextmanager
def database():
    with closing(sqlite3.connect(app.state.db)) as db, db:
        db.row_factory = sqlite3.Row
        yield db


@asynccontextmanager
async def lifespan(app):
    root = Path(os.getenv('MODELFORGE_DATA_DIR') or '/data')
    root.mkdir(parents=True, exist_ok=True)
    app.state.db = root / 'modelforge.db'
    app.state.key = admin_key(root).encode()
    app.state.cache = {}
    with database() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS releases (
                id INTEGER PRIMARY KEY AUTOINCREMENT, imageRef TEXT UNIQUE NOT NULL,
                metadata TEXT NOT NULL, channel TEXT NOT NULL, notes TEXT NOT NULL,
                created_at TEXT NOT NULL, published_at TEXT NOT NULL, approved_at TEXT
            );
        ''')
        defaults = {'overlay_mode': os.getenv('MODELFORGE_OVERLAY_MODE', 'true').lower() not in ('false', '0', 'no'),
                    'upstream_url': (os.getenv('MODELFORGE_UPSTREAM_URL') or OFFICIAL).rstrip('/'),
                    'public_url': ''}
        db.executemany('INSERT OR IGNORE INTO settings VALUES (?, ?)',
                       [(key, json.dumps(value)) for key, value in defaults.items()])
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware('http')
async def authenticate(request: Request, call_next):
    path = request.scope['path']
    root = request.scope.get('root_path', '').rstrip('/')
    if path.startswith(('/api/admin/', root + '/api/admin/')):
        scheme, _, token = request.headers.get('authorization', '').partition(' ')
        if not (hmac.compare_digest(request.headers.get('x-api-key', '').encode(), app.state.key)
                or (scheme.lower() == 'bearer' and hmac.compare_digest(token.strip().encode(), app.state.key))):
            return JSONResponse({'detail': 'Invalid or missing admin key'}, status_code=401)
    return await call_next(request)


def settings():
    with database() as db:
        values = {k: json.loads(v) for k, v in db.execute('SELECT key, value FROM settings')}
    if not values['public_url']:
        values['public_url'] = os.getenv('MODELFORGE_PUBLIC_URL', '').rstrip('/')
    return values


def checked_url(value):
    # These URLs also appear in executable shell scripts and copyable commands.
    value = value.rstrip('/')
    if not re.fullmatch(r'https?://(?:[A-Za-z0-9_.-]+|\[[0-9a-fA-F:]+\])(?::\d{1,5})?(?:/[\w./~-]*)?', value):
        raise HTTPException(400, 'Expected an HTTP(S) base URL without credentials or query')
    try:
        if urlsplit(value).port == 0:
            raise ValueError
    except ValueError:
        raise HTTPException(400, 'Invalid base URL') from None
    return value


def public_base(request, config):
    if config['public_url']:
        return checked_url(config['public_url'])
    base = request.base_url
    scheme = request.headers.get('x-forwarded-proto', base.scheme).split(',')[0].strip()
    host = request.headers.get('x-forwarded-host', base.netloc).split(',')[0].strip()
    return checked_url(f'{scheme}://{host}{base.path}')


@app.get('/health')
def health():
    return {'ok': True, 'service': 'modelforge-hub', 'overlay': settings()['overlay_mode']}


@app.get('/')
def index():
    return RedirectResponse('/admin')


@app.get('/admin')
def admin():
    return FileResponse(Path(__file__).parent / 'static' / 'admin.html')


class Release(BaseModel):
    imageRef: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9._/@:-]*$')
    registryImage: str = Field(min_length=1)
    tag: str = Field(min_length=1)
    category: str = Field(min_length=1)
    acc_arch: str | None = 'agnostic'
    cpu_arch: str | None = 'agnostic'
    hardware_provider: str | None = None
    hardware_model: str | None = None
    name: str | None = None
    description: str | None = None
    port: int | None = None
    cards: list[dict] = []
    notes: str = ''
    channel: Channel = 'unlisted'


class Promotion(BaseModel):
    channel: Channel
    notes: str | None = None


class Settings(BaseModel):
    overlay_mode: StrictBool | None = None
    upstream_url: str | None = None
    public_url: str | None = None


def record(row):
    if row is None:
        raise HTTPException(404, 'Release not found')
    data = dict(row)
    return {**json.loads(data.pop('metadata')), **data}


@app.post('/api/admin/register')
def register(release: Release, request: Request):
    base = public_base(request, settings())
    stamp = now()
    metadata = release.model_dump_json(exclude={'imageRef', 'channel', 'notes'})
    with database() as db:
        row = db.execute('''
            INSERT INTO releases (imageRef, metadata, channel, notes, created_at, published_at, approved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(imageRef) DO UPDATE SET metadata=excluded.metadata, channel=excluded.channel,
                notes=excluded.notes, published_at=excluded.published_at, approved_at=excluded.approved_at
            RETURNING *
        ''', (release.imageRef, metadata, release.channel, release.notes, stamp, stamp,
              None if release.channel == 'unlisted' else stamp)).fetchone()
    command = f'curl -fsSL {base}/run-pr-image.sh | sudo bash -s -- {release.imageRef}'
    return {'ok': True, 'data': record(row), 'test_command': command}


@app.get('/api/admin/releases')
def releases(channel: str = '', category: str = '', q: str = ''):
    with database() as db:
        rows = [record(r) for r in db.execute('SELECT * FROM releases ORDER BY published_at DESC, id DESC')]
    counts = Counter(r['channel'] for r in rows)
    query = q.strip().casefold()
    data = [r for r in rows if (not channel or r['channel'] == channel)
            and (not category or r['category'] == category)
            and (not query or any(query in str(v).casefold() for v in r.values() if v is not None))]
    return {'ok': True, 'data': data,
            'counts': {'all': len(rows), **{k: counts[k] for k in ('unlisted', *VISIBLE)}}}


@app.post('/api/admin/releases/{release_id}/channel')
def promote(release_id: int, body: Promotion):
    with database() as db:
        row = db.execute('''
            UPDATE releases SET channel=:channel, notes=coalesce(:notes, notes),
                approved_at=CASE WHEN :channel='unlisted' THEN NULL WHEN channel='unlisted' THEN :stamp ELSE approved_at END,
                published_at=CASE WHEN channel='unlisted' AND :channel!='unlisted' THEN :stamp ELSE published_at END
            WHERE id=:id RETURNING *
        ''', {'channel': body.channel, 'notes': body.notes, 'stamp': now(), 'id': release_id}).fetchone()
    return {'ok': True, 'data': record(row)}


@app.delete('/api/admin/releases/{release_id}')
def delete(release_id: int):
    with database() as db:
        if not db.execute('DELETE FROM releases WHERE id=?', (release_id,)).rowcount:
            raise HTTPException(404, 'Release not found')
    return {'ok': True}


@app.get('/api/admin/settings')
def get_settings():
    return {'ok': True, 'data': settings()}


@app.put('/api/admin/settings')
def update_settings(body: Settings):
    changes = body.model_dump(exclude_none=True)
    for key in ('upstream_url', 'public_url'):
        if key in changes and (key == 'upstream_url' or changes[key]):
            changes[key] = checked_url(changes[key])
    with database() as db:
        db.executemany('UPDATE settings SET value=? WHERE key=?',
                       [(json.dumps(value), key) for key, value in changes.items()])
    with _cache_lock:
        app.state.cache = {}
    return get_settings()


def upstream(base, path, params=None):
    # Only upstream data is cached. Approvals and withdrawals apply on every request.
    cache = app.state.cache
    key = (base, path, tuple((params or {}).items()))
    with _cache_lock:
        cached = cache.get(key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL:
        return cached[1]
    try:
        response = httpx.get(base + path, params=params, timeout=8)
        response.raise_for_status()
        if params is None:
            data = response.text
        else:
            data = response.json()
            if not isinstance(data, dict) or not data.get('ok') or not isinstance(data.get('data'), list):
                raise ValueError('Invalid upstream catalog')
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, RuntimeError):
        if cached:
            return cached[1]
        if params is None:
            raise HTTPException(502, f'Upstream script unavailable: {path}') from None
        return {'data': []}
    with _cache_lock:
        if len(cache) >= 128 and key not in cache:
            cache.pop(next(iter(cache)))
        cache[key] = (time.monotonic(), data)
    return data


def matches(tag, acc, cpu):
    arch = tag.get('accArch')
    return ((not acc or arch in (None, '', 'agnostic', acc)
             or (acc == 'jetson' and isinstance(arch, str) and arch.startswith('jetson')))
            and (not cpu or tag.get('cpuArch') in (None, '', 'agnostic', cpu)))


def tag_order(tag):
    try:
        dt = datetime.fromisoformat(tag['publishedAt'])
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        dt = datetime.min.replace(tzinfo=timezone.utc)
    return dt, tag['source'] == 'modelforge'


@app.get('/api/images')
def images(channel: str = 'ga', acc_arch: str = '', cpu_arch: str = ''):
    config = settings()
    if channel not in VISIBLE:
        channel = 'ga'
    visible = VISIBLE[channel]
    params = {'channel': channel, 'acc_arch': acc_arch, 'cpu_arch': cpu_arch}
    official = upstream(config['upstream_url'], '/api/images', params) if config['overlay_mode'] else {}
    groups = {}
    for item in official.get('data', []):
        if not isinstance(item, dict) or not isinstance(item.get('tags'), list):
            continue
        key = (item.get('category'), item.get('registryImage'))
        if not all(isinstance(k, str) and k for k in key):
            continue
        tags = groups.setdefault(key, {**item, 'tags': {}})['tags']
        for tag in item['tags']:
            if (isinstance(tag, dict) and isinstance(tag.get('imageRef'), str)
                    and tag.get('channel', 'ga') in visible):
                tags[tag['imageRef']] = {**tag, 'source': 'official'}

    with database() as db:
        for row in db.execute("SELECT * FROM releases WHERE channel!='unlisted' ORDER BY published_at, id"):
            if row['channel'] not in visible:
                continue
            r = record(row)
            key = (r['category'], r['registryImage'])
            group = groups.setdefault(key, {'category': key[0], 'registryImage': key[1], 'tags': {}})
            tag = {
                'tag': r['tag'], 'imageRef': r['imageRef'], 'channel': r['channel'],
                'publishedAt': r['published_at'], 'source': 'modelforge',
                'accArch': r['acc_arch'], 'cpuArch': r['cpu_arch'],
            }
            group['tags'][r['imageRef']] = tag
            if matches(tag, acc_arch, cpu_arch):
                for field in ('name', 'description', 'port', 'hardware_provider', 'hardware_model', 'cards'):
                    if r[field] not in (None, '', []):
                        group[field] = r[field]

    # The official API may already have removed incompatible tags before returning.
    reported = official.get('filter')
    counts = {k: reported[k] if isinstance(reported, dict) and type(reported.get(k)) is int else 0
              for k in ('hidden_tags', 'hidden_images')}
    data = []
    for group in groups.values():
        tags = group['tags'].values()
        kept = [tag for tag in tags if matches(tag, acc_arch, cpu_arch)]
        counts['hidden_tags'] += len(tags) - len(kept)
        if kept:
            group['tags'] = sorted(kept, key=tag_order, reverse=True)
            data.append(group)
        elif tags:
            counts['hidden_images'] += 1
    return {'ok': True, 'source': 'modelforge', 'overlay': config['overlay_mode'], 'data': data,
            'filter': {'acc_arch': acc_arch, 'cpu_arch': cpu_arch, **counts}, 'generatedAt': now()}


@app.get('/install.sh')
@app.get('/run-pr-image.sh')
def script(request: Request):
    config = settings()
    base = public_base(request, config)
    path = request.scope['route'].path
    text = upstream(config['upstream_url'], path)
    if path == '/install.sh':
        text = text.replace(f'SITE_BASE="{OFFICIAL}"', f'SITE_BASE="{base}"')
    else:
        text = text.replace(f'SCRIPT_URL="{OFFICIAL}{path}"', f'SCRIPT_URL="{base}{path}"')
    return Response(text, media_type='text/x-shellscript')


@app.get('/api/skills/{path:path}')
def skills(path: str, request: Request):
    if '..' in path.split('/') or '\\' in path:
        raise HTTPException(400, 'Invalid skill path')
    url = settings()['upstream_url'] + '/api/skills/' + quote(path)
    if request.url.query:
        url += '?' + request.url.query
    try:
        response = httpx.get(url, timeout=15)
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        raise HTTPException(502, 'Upstream skills service unavailable') from None
    return Response(response.content, status_code=response.status_code,
                    media_type=response.headers.get('content-type'))

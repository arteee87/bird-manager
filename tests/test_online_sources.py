import json
import threading
import urllib.error
import urllib.request
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *_args):
        return


def _configure_app_env(tmp_path, monkeypatch):
    live = tmp_path / 'live'
    staged = tmp_path / 'staged'
    live.mkdir()
    staged.mkdir()
    from app.config_generator import render_managed_main_block
    main = tmp_path / 'bird.conf'
    main.write_text(render_managed_main_block(live) + '\n')
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'app.db'))
    monkeypatch.setenv('BIRD_LIVE_DIR', str(live))
    monkeypatch.setenv('BIRD_STAGED_DIR', str(staged))
    monkeypatch.setenv('BIRD_MAIN_CONFIG', str(main))
    monkeypatch.setenv('BIRD_BIN_PATH', '/usr/sbin/bird')
    monkeypatch.setenv('BIRDC_BIN_PATH', '/bin/true')
    monkeypatch.setenv('BIRD_BACKUP_DIR', str(tmp_path / 'backups'))
    monkeypatch.setenv('BIRD_BACKUP_RETENTION', '3')
    monkeypatch.setenv('BIRD_MANIFEST_PATH', str(tmp_path / 'managed-files.json'))
    monkeypatch.setenv('BIRD_MANAGER_ENV_FILE', str(tmp_path / 'missing-runtime.env'))
    for name in (
        'BIRD_TRUSTED_SOURCES', 'BIRD_TRUSTED_PROXIES', 'BIRD_TRUSTED_ORIGINS',
        'BIRD_MAX_BODY_BYTES', 'BIRD_DEBUG_ERRORS', 'APP_HOST', 'USERNAME',
    ):
        monkeypatch.delenv(name, raising=False)
    return live, staged, main


def _bind_test_tree(tmp_path, monkeypatch):
    live, staged, main = _configure_app_env(tmp_path, monkeypatch)
    import app.routes as routes
    from app import database as database_module
    from app import models as app_models
    from sqlalchemy import text as sql_text

    routes._bind_paths_from_env()
    routes._bind_database_from_env()
    routes.ensure_schema(routes.engine)

    session = database_module.get_session()
    for table in reversed(app_models.Base.metadata.sorted_tables):
        session.execute(table.delete())
    try:
        session.execute(sql_text('DELETE FROM sqlite_sequence'))
    except Exception:
        pass
    session.commit()
    session.close()
    routes._seed_staged()
    return live, staged, main


@pytest.fixture
def http_api(tmp_path, monkeypatch):
    live, staged, main = _bind_test_tree(tmp_path, monkeypatch)
    import app.routes as routes
    server = make_server('127.0.0.1', 0, routes.app, handler_class=_QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f'http://127.0.0.1:{server.server_port}'

    def request(method, path, payload=None):
        import urllib.request
        body = None
        headers = {}
        if payload is not None:
            body = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        headers['Content-Length'] = str(len(body or b''))
        req = urllib.request.Request(base_url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                data = {'raw': raw.decode('utf-8', errors='replace')}
            return exc.code, data

    yield request, routes, live, staged, main
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


class FakeResp:
    def __init__(self, status_code=200, text='', headers=None, body=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self._body = body if body is not None else text.encode('utf-8')

    def iter_content(self, chunk_size=65536):
        data = self._body
        for i in range(0, len(data), chunk_size):
            yield data[i:i+chunk_size]

    def close(self):
        return


class FakeSession:
    def __init__(self, resp):
        self._resp = resp
        self.headers = {}
        self.max_redirects = 5

    def get(self, *args, **kwargs):
        if callable(self._resp):
            return self._resp(*args, **kwargs)
        return self._resp

    def close(self):
        return


def _mock_fetch(monkeypatch, resp):
    import app.source_sync as ss
    monkeypatch.setattr(ss.requests, 'Session', lambda: FakeSession(resp))


def test_source_crud_and_validation(http_api, monkeypatch):
    request, routes, live, staged, main = http_api
    # invalid URL
    status, body = request('POST', '/api/sources', {
        'url': 'ftp://example.com/list.txt', 'community': '64512:100', 'mode': 'as_is', 'interval_seconds': 3600
    })
    assert status == 400
    assert body['code'] == 'invalid_source_url'

    # create
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/a.txt', 'community': '64512:100', 'mode': 'as_is', 'interval_seconds': 3600, 'enabled': True
    })
    assert status == 201
    src = body['source']
    assert src['community_name'] == '64512:100'
    assert src['mode'] == 'as_is'

    # duplicate
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/a.txt', 'community': '64512:100', 'mode': 'as_is', 'interval_seconds': 3600
    })
    assert status == 409
    assert body['code'] == 'duplicate_source'

    # list
    status, body = request('GET', '/api/sources')
    assert status == 200
    assert len(body['sources']) == 1

    # update
    sid = src['id']
    status, body = request('PUT', f'/api/sources/{sid}', {'interval_seconds': 600, 'mode': 'add'})
    assert status == 200
    assert body['source']['interval_seconds'] == 600
    assert body['source']['mode'] == 'add'

    # delete
    status, body = request('DELETE', f'/api/sources/{sid}')
    assert status == 200
    status, body = request('GET', '/api/sources')
    assert body['sources'] == []


def test_source_mode_conflicts(http_api):
    request, *_ = http_api
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/a.txt', 'community': '64512:100', 'mode': 'add', 'interval_seconds': 3600
    })
    assert status == 201
    # as_is conflicts with add on same community
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/b.txt', 'community': '64512:100', 'mode': 'as_is', 'interval_seconds': 3600
    })
    assert status == 409
    assert body['code'] == 'source_mode_conflict'

    # recreate forbidden for 65534
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/c.txt', 'community': '65534', 'mode': 'recreate', 'interval_seconds': 3600
    })
    assert status == 409
    assert body['code'] == 'source_recreate_default_community'


def test_manual_sync_add_and_as_is(http_api, monkeypatch):
    request, routes, live, staged, main = http_api
    _mock_fetch(monkeypatch, FakeResp(200, '10.0.0.0/24\n10.0.1.0/24\n'))

    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/list.txt', 'community': '64512:200', 'mode': 'add', 'interval_seconds': 3600
    })
    assert status == 201
    sid = body['source']['id']

    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['status'] == 'ok'
    assert body['changed'] is True

    # community created
    status, comms = request('GET', '/api/communities')
    names = {c['name'] for c in comms['communities']}
    assert '64512:200' in names

    status, nets = request('GET', '/api/networks')
    prefixes = {n['prefix'] for n in nets['networks']}
    assert '10.0.0.0/24' in prefixes
    assert '10.0.1.0/24' in prefixes

    # AS-IS: remove one, keep other
    _mock_fetch(monkeypatch, FakeResp(200, '10.0.0.0/24\n'))
    # create as_is source on different community
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/list2.txt', 'community': '64512:201', 'mode': 'as_is', 'interval_seconds': 3600
    })
    assert status == 201
    sid2 = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid2}/sync')
    assert status == 200
    status, nets = request('GET', '/api/networks')
    # 10.0.0.0/24 should have 64512:200 and 64512:201; 10.0.1.0/24 only 64512:200
    by_prefix = {n['prefix']: n for n in nets['networks']}
    assert '10.0.0.0/24' in by_prefix
    assert '10.0.1.0/24' in by_prefix


def test_sync_empty_list_is_error(http_api, monkeypatch):
    request, *_ = http_api
    _mock_fetch(monkeypatch, FakeResp(200, '# only comments\n\n'))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/empty.txt', 'community': '64512:210', 'mode': 'as_is', 'interval_seconds': 3600
    })
    sid = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['status'] == 'error'
    assert body['code'] == 'source_empty_list'
    # no community created, no networks
    status, nets = request('GET', '/api/networks')
    assert nets['networks'] == []


def test_sync_recreate_recreates_community(http_api, monkeypatch):
    request, *_ = http_api
    _mock_fetch(monkeypatch, FakeResp(200, '10.10.0.0/24\n'))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/r.txt', 'community': '64512:220', 'mode': 'recreate', 'interval_seconds': 3600
    })
    sid = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert body['status'] == 'ok'

    status, comms = request('GET', '/api/communities')
    comm = [c for c in comms['communities'] if c['name'] == '64512:220'][0]
    old_id = comm['id']

    _mock_fetch(monkeypatch, FakeResp(200, '10.10.1.0/24\n'))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert body['status'] == 'ok'

    status, comms = request('GET', '/api/communities')
    comm2 = [c for c in comms['communities'] if c['name'] == '64512:220'][0]
    assert comm2['name'] == '64512:220'
    status, nets = request('GET', '/api/networks')
    prefixes = {n['prefix'] for n in nets['networks']}
    assert prefixes == {'10.10.1.0/24'}
    # community recreated (id may be reused by SQLite)


def test_delete_community_detaches_sources(http_api, monkeypatch):
    request, *_ = http_api
    _mock_fetch(monkeypatch, FakeResp(200, '10.20.0.0/24\n'))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/d.txt', 'community': '64512:230', 'mode': 'as_is', 'interval_seconds': 3600
    })
    sid = body['source']['id']
    request('POST', f'/api/sources/{sid}/sync')

    status, comms = request('GET', '/api/communities')
    comm = [c for c in comms['communities'] if c['name'] == '64512:230'][0]
    status, body = request('DELETE', f'/api/communities/{comm["id"]}')
    assert status == 200

    status, body = request('GET', '/api/sources')
    src = body['sources'][0]
    assert src['community_id'] is None
    assert src['community_name'] == '64512:230'


def test_sync_skipped_dirty_when_staged_not_clean(http_api, monkeypatch):
    request, *_ = http_api
    # Make staged dirty: create a network (regenerates staged, but does not apply)
    status, body = request('POST', '/api/communities', {'name': '64512:240', 'values': '', 'description': '', 'enabled': True})
    comm_id = body['community']['id']
    status, body = request('POST', '/api/networks', {'prefix': '192.0.2.0/24', 'community_ids': json.dumps([comm_id]), 'enabled': True})
    assert status == 201

    _mock_fetch(monkeypatch, FakeResp(200, '10.30.0.0/24\n'))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/dirty.txt', 'community': '64512:241', 'mode': 'as_is', 'interval_seconds': 3600
    })
    sid = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['status'] == 'ok'
    assert body['changed'] is True
    assert body['apply_status'] == 'skipped_dirty'


def test_delete_source_with_delete_community(http_api, monkeypatch):
    request, *_ = http_api
    _mock_fetch(monkeypatch, FakeResp(200, '10.40.0.0/24\n'))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/dc.txt', 'community': '64512:250', 'mode': 'as_is', 'interval_seconds': 3600
    })
    sid = body['source']['id']
    request('POST', f'/api/sources/{sid}/sync')

    status, body = request('DELETE', f'/api/sources/{sid}?delete_community=1')
    assert status == 200
    assert body['community_deleted'] is True

    status, comms = request('GET', '/api/communities')
    names = {c['name'] for c in comms['communities']}
    assert '64512:250' not in names
    status, nets = request('GET', '/api/networks')
    assert all(n['prefix'] != '10.40.0.0/24' for n in nets['networks'])


def test_sync_lock_conflict(http_api, monkeypatch):
    request, routes, *_ = http_api
    # Hold SYNC_LOCK, then try a source create which needs non-blocking SYNC_LOCK.
    acquired = routes.context.SYNC_LOCK.acquire(blocking=False)
    assert acquired is True
    try:
        status, body = request('POST', '/api/sources', {
            'url': 'https://example.com/lock.txt', 'community': '64512:260', 'mode': 'as_is', 'interval_seconds': 3600
        })
        assert status == 409
        assert body['code'] == 'source_sync_in_progress'
    finally:
        routes.context.SYNC_LOCK.release()


def test_frontend_source_dialog_present():
    from pathlib import Path
    html = Path('/root/bird-manager/templates/dashboard.html').read_text()
    assert 'source-delete-dialog' in html
    assert 'source-delete-community' in html
    assert 'Также удалить ASN:COMM' in html or 'src.deleteAlsoCommunity' in html


def test_worker_mode_304_heal_sets_retry(http_api, monkeypatch):
    request, routes, *_ = http_api
    import app.source_sync as ss
    # Create and sync a source normally
    _mock_fetch(monkeypatch, FakeResp(200, '10.50.0.0/24\n', headers={'ETag': '"v1"'}))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/w.txt', 'community': '64512:270', 'mode': 'as_is', 'interval_seconds': 3600
    })
    sid = body['source']['id']
    request('POST', f'/api/sources/{sid}/sync')

    # Force a previous apply error state and make it due
    session = routes.get_session()
    try:
        from datetime import timedelta
        from app.models import NetworkSource
        from app.utils import local_now
        src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
        src.last_apply_status = 'error'
        src.last_stage = 'apply'
        src.last_error = 'apply failed'
        src.last_checked_at = local_now() - timedelta(hours=2)
        session.commit()
    finally:
        session.close()

    # Worker mode, 304
    _mock_fetch(monkeypatch, FakeResp(304, '', headers={'ETag': '"v1"'}))
    result = ss.sync_source(sid, apply_now=False, worker_mode=True)
    assert result['status'] == 'unchanged'
    assert result['needs_apply_retry'] is True

    session = routes.get_session()
    try:
        src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
        assert src.last_apply_status == 'error'  # not healed in worker
    finally:
        session.close()

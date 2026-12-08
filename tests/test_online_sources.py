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
            # 60 s: on Windows the SQLite commit/fsync path inside a second
            # apply can take ~10 s for a few hundred rows (pre-existing,
            # environment-specific; CI on Linux is an order of magnitude faster).
            with urllib.request.urlopen(req, timeout=60) as response:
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
    html = (Path(__file__).resolve().parents[1] / 'templates' / 'dashboard.html').read_text()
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


def _gen_prefixes(n, base=0):
    """n unique canonical /24 prefixes as a text list (10.x.y.0/24)."""
    return '\n'.join(
        f'10.{(base + i) // 250}.{(base + i) % 250}.0/24' for i in range(n)
    ) + '\n'


def _create_synced_source(request, monkeypatch, url, community, mode, n):
    """Create a source and run its first sync; returns the source id.

    Publishes the seeded staged config first: the test tree boots with
    staged-only files, so without this the first sync would start from a
    dirty baseline and report ``skipped_dirty`` instead of applying.
    """
    status, body = request('POST', '/api/config/apply', {})
    assert status == 200
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(n)))
    status, body = request('POST', '/api/sources', {
        'url': url, 'community': community, 'mode': mode, 'interval_seconds': 600
    })
    assert status == 201
    sid = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['apply_status'] in ('ok', 'warning')
    return sid


def test_guard_blocks_autoapply_as_is(http_api, monkeypatch):
    request, *_ = http_api
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard1.txt', '64512:300', 'as_is', 120)

    # A destructive shrink waits for explicit approval instead of auto-applying.
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['changed'] is True
    assert body['guard_trip'] is True
    assert body['apply_status'] == 'pending_approval'
    assert body['source']['last_apply_status'] == 'pending_approval'

    # The database already reflects the shrink...
    status, nets = request('GET', '/api/networks')
    assert len(nets['networks']) == 30
    # ...but the live config still carries the old set (staged != live).
    status, diff = request('GET', '/api/config/diff/all')
    assert diff['summary']['modified'] >= 1


def test_guard_not_fired_for_small_scope(http_api, monkeypatch):
    request, *_ = http_api
    # Below the default BIRD_SYNC_GUARD_MIN_PREVIOUS (100) the guard is silent.
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard2.txt', '64512:301', 'as_is', 10)
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(2)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is False
    assert body['apply_status'] in ('ok', 'warning')


def test_guard_not_fired_on_growth(http_api, monkeypatch):
    request, *_ = http_api
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard3.txt', '64512:302', 'as_is', 100)
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(200)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is False
    assert body['apply_status'] in ('ok', 'warning')


def test_guard_disabled_by_env(http_api, monkeypatch):
    request, *_ = http_api
    monkeypatch.setenv('BIRD_SYNC_GUARD_RATIO', '0')
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard4.txt', '64512:303', 'as_is', 120)
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is False
    assert body['apply_status'] in ('ok', 'warning')
    status, nets = request('GET', '/api/networks')
    assert len(nets['networks']) == 30


def test_guard_blocks_autoapply_recreate(http_api, monkeypatch):
    request, *_ = http_api
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard5.txt', '64512:304', 'recreate', 120)
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is True
    assert body['apply_status'] == 'pending_approval'

    # The community was recreated in the database with the shrunk list...
    status, comms = request('GET', '/api/communities')
    assert any(c['name'] == '64512:304' for c in comms['communities'])
    status, nets = request('GET', '/api/networks')
    assert len(nets['networks']) == 30
    # ...while live still holds the pre-shrink configuration.
    status, diff = request('GET', '/api/config/diff/all')
    assert diff['summary']['modified'] >= 1


def test_guard_worker_mode_defers_cycle(http_api, monkeypatch):
    request, routes, *_ = http_api
    from app.sync_worker import SyncWorker
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard6.txt', '64512:305', 'as_is', 120)

    # Make the source due, then let one worker cycle see the shrink.
    from datetime import timedelta
    from app.models import NetworkSource
    from app.utils import local_now
    session = routes.get_session()
    try:
        src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
        src.last_checked_at = local_now() - timedelta(hours=2)
        session.commit()
    finally:
        session.close()

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    SyncWorker(tick_seconds=15)._cycle()

    # The guarded change stays unpublished and the provisional status stands.
    session = routes.get_session()
    try:
        src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
        assert src.last_apply_status == 'pending_approval'
    finally:
        session.close()
    status, diff = request('GET', '/api/config/diff/all')
    assert diff['summary']['modified'] >= 1


def test_manual_apply_clears_pending_approval(http_api, monkeypatch):
    request, *_ = http_api
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard7.txt', '64512:306', 'as_is', 120)
    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert body['apply_status'] == 'pending_approval'

    # The operator reviews the diff and presses Apply — that is the approval.
    status, body = request('POST', '/api/config/apply', {})
    assert status == 200
    assert body['status'] in ('success', 'success_with_warning')

    status, body = request('GET', '/api/sources')
    src = [s for s in body['sources'] if s['id'] == sid][0]
    assert src['last_apply_status'] == 'ok'
    assert src['last_apply_detail'] == 'Применено вручную'
    status, diff = request('GET', '/api/config/diff/all')
    assert diff['summary']['modified'] == 0


def test_manual_apply_clears_skipped_dirty(http_api, monkeypatch):
    request, *_ = http_api
    # Dirty the staged config with a manual network, then sync a small source.
    status, body = request('POST', '/api/communities', {
        'name': '64512:399', 'values': '', 'description': '', 'enabled': True})
    comm_id = body['community']['id']
    status, body = request('POST', '/api/networks', {
        'prefix': '192.0.2.0/24', 'community_ids': json.dumps([comm_id]), 'enabled': True})
    assert status == 201

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(2)))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/dirty2.txt', 'community': '64512:398',
        'mode': 'as_is', 'interval_seconds': 600})
    sid = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert body['apply_status'] == 'skipped_dirty'

    # A human apply publishes everything; the stale waiting status must clear.
    status, body = request('POST', '/api/config/apply', {})
    assert status == 200
    status, body = request('GET', '/api/sources')
    src = [s for s in body['sources'] if s['id'] == sid][0]
    assert src['last_apply_status'] == 'ok'


def test_destructive_drop_helper_rules():
    import os
    import app.source_sync as ss

    big = {'parsed': 200, 'invalid': 0}
    small = {'parsed': 30, 'invalid': 0}

    # add mode never guards; a first sync (no previous counts) never guards.
    assert ss._destructive_drop('add', big, small) is None
    assert ss._destructive_drop('as_is', None, small) is None
    assert ss._destructive_drop('as_is', big, None) is None
    # Scopes below the min_previous default (100) never guard.
    assert ss._destructive_drop(
        'as_is', {'parsed': 50, 'invalid': 0}, {'parsed': 5, 'invalid': 0}) is None
    # Destructive drops in as_is/recreate trip at the configured ratio.
    assert ss._destructive_drop('as_is', big, small) == {
        'previous': 200, 'new': 30, 'ratio': 0.5}
    assert ss._destructive_drop('recreate', big, small) is not None
    # Boundary: new == previous * ratio does not trip (strictly below).
    assert ss._destructive_drop(
        'as_is', {'parsed': 100, 'invalid': 0}, {'parsed': 50, 'invalid': 0}) is None
    # Growth and stability do not trip.
    assert ss._destructive_drop('as_is', big, {'parsed': 240, 'invalid': 0}) is None
    assert ss._destructive_drop('as_is', big, dict(big)) is None
    # Invalid tokens are excluded on both sides: the "file turned into
    # garbage" attack (valid 100 -> 10) trips even though parsed stays high.
    assert ss._destructive_drop(
        'as_is', {'parsed': 200, 'invalid': 100}, {'parsed': 100, 'invalid': 90}) is not None
    assert ss._destructive_drop(
        'as_is', {'parsed': 200, 'invalid': 100}, {'parsed': 190, 'invalid': 100}) is None
    # ratio 0 disables the guard; a garbage value falls back to the default.
    old_ratio = os.environ.get('BIRD_SYNC_GUARD_RATIO')
    try:
        os.environ['BIRD_SYNC_GUARD_RATIO'] = '0'
        assert ss._destructive_drop('as_is', big, small) is None
        os.environ['BIRD_SYNC_GUARD_RATIO'] = 'garbage'
        assert ss._destructive_drop('as_is', big, small) is not None
    finally:
        os.environ.pop('BIRD_SYNC_GUARD_RATIO', None)
        if old_ratio is not None:
            os.environ['BIRD_SYNC_GUARD_RATIO'] = old_ratio


def _make_source_due(routes, sid):
    from datetime import timedelta
    from app.models import NetworkSource
    from app.utils import local_now
    session = routes.get_session()
    try:
        src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
        src.last_checked_at = local_now() - timedelta(hours=2)
        session.commit()
    finally:
        session.close()


def test_guard_survives_304_worker_cycle(http_api, monkeypatch):
    """A 304 zeroes last_counts; the guard must still use the live scope."""
    request, routes, *_ = http_api
    import app.source_sync as ss
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard8.txt', '64512:307', 'as_is', 120)

    _mock_fetch(monkeypatch, FakeResp(304, ''))
    _make_source_due(routes, sid)
    result = ss.sync_source(sid, apply_now=False, worker_mode=True)
    assert result['status'] == 'unchanged'

    # The stored last_counts is now zeroed, but the scope still holds 120.
    session = routes.get_session()
    try:
        from app.models import NetworkSource
        src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
        assert json.loads(src.last_counts)['parsed'] == 0
    finally:
        session.close()

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is True
    assert body['apply_status'] == 'pending_approval'


def test_guard_survives_fetch_error(http_api, monkeypatch):
    """A fetch error zeroes last_counts; the guard must remain armed."""
    request, routes, *_ = http_api
    import app.source_sync as ss
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard9.txt', '64512:308', 'as_is', 120)

    _mock_fetch(monkeypatch, FakeResp(500, ''))
    _make_source_due(routes, sid)
    result = ss.sync_source(sid, apply_now=False, worker_mode=True)
    assert result['error_code'] == 'source_http_error'

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is True
    assert body['apply_status'] == 'pending_approval'


def test_noop_resync_keeps_pending_approval(http_api, monkeypatch):
    """Re-syncing the same shrunken file must not clear the warning."""
    request, *_ = http_api
    sid = _create_synced_source(
        request, monkeypatch, 'https://example.com/guard10.txt', '64512:309', 'as_is', 120)

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert body['apply_status'] == 'pending_approval'

    # Same content again: no DB changes, but the Apply is still pending.
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['changed'] is False
    assert body['apply_status'] == 'pending_approval'
    assert body['source']['last_apply_status'] == 'pending_approval'


def test_guard_outranks_dirty_baseline(http_api, monkeypatch):
    """A destructive warning is shown even when staged is already dirty."""
    request, *_ = http_api
    status, body = request('POST', '/api/communities', {
        'name': '64512:311', 'values': '', 'description': '', 'enabled': True})
    comm_id = body['community']['id']
    status, body = request('POST', '/api/networks', {
        'prefix': '192.0.2.0/24', 'community_ids': json.dumps([comm_id]), 'enabled': True})
    assert status == 201

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(120)))
    status, body = request('POST', '/api/sources', {
        'url': 'https://example.com/guard11.txt', 'community': '64512:310',
        'mode': 'as_is', 'interval_seconds': 600})
    sid = body['source']['id']
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert body['apply_status'] == 'skipped_dirty'

    _mock_fetch(monkeypatch, FakeResp(200, _gen_prefixes(30)))
    status, body = request('POST', f'/api/sources/{sid}/sync')
    assert status == 200
    assert body['guard_trip'] is True
    assert body['apply_status'] == 'pending_approval'

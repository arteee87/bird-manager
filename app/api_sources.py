"""Online network-source CRUD and manual sync API handlers."""

import json

try:
    from . import context as ctx
    from .models import AuditLog, Community, Network, NetworkSource
    from .source_sync import (
        DEFAULT_INTERVAL, MAX_INTERVAL, MIN_INTERVAL, VALID_MODES,
        canonical_community_name, sanitize_url_for_log, source_to_dict,
        sync_source, validate_source_url,
    )
    from .sync_worker import wake_worker
    from .utils import local_now
    from .validators import derive_community_values, validate_community_name
except ImportError:  # pragma: no cover
    import context as ctx
    from models import AuditLog, Community, Network, NetworkSource
    from source_sync import (
        DEFAULT_INTERVAL, MAX_INTERVAL, MIN_INTERVAL, VALID_MODES,
        canonical_community_name, sanitize_url_for_log, source_to_dict,
        sync_source, validate_source_url,
    )
    from sync_worker import wake_worker
    from utils import local_now
    from validators import derive_community_values, validate_community_name


def _bad(msg, code, status=400):
    return {'error': msg, 'code': code}, status


def _parse_interval(value):
    try:
        interval = int(value)
    except Exception:
        return None
    if interval < MIN_INTERVAL or interval > MAX_INTERVAL:
        return None
    return interval


def _normalize_mode(value):
    mode = str(value or '').strip().lower()
    if mode not in VALID_MODES:
        return None
    return mode


def _source_name_from_payload(data):
    raw = data.get('community')
    if raw is None:
        raw = data.get('community_name')
    name, _derived, error, _code = validate_community_name(raw)
    if error:
        return None, ( {'error': error, 'code': 'invalid_community_name'}, 400 )
    return name, None


@ctx.route('/api/sources', method='GET')
def list_sources(request):
    try:
        session = ctx.get_session()
        sources = session.query(NetworkSource).order_by(NetworkSource.id).all()
        return {'sources': [source_to_dict(s, session=session) for s in sources]}, 200
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500


@ctx.route('/api/sources', method='POST')
def create_source(request):
    if not ctx.SYNC_LOCK.acquire(blocking=False):
        return dict(ctx.SYNC_IN_PROGRESS_ERROR), 409
    session = None
    try:
        data = request.body_data if request.body_data else {}
        url, url_err = validate_source_url(data.get('url'))
        if url_err:
            return _bad('Некорректный URL источника', url_err, 400)
        community_name, err = _source_name_from_payload(data)
        if err:
            return err
        mode = _normalize_mode(data.get('mode', 'as_is'))
        if mode is None:
            return _bad('Некорректный режим источника', 'invalid_source_mode', 400)
        interval = _parse_interval(data.get('interval_seconds', DEFAULT_INTERVAL))
        if interval is None:
            return _bad('Некорректный интервал синхронизации', 'invalid_source_interval', 400)
        enabled = data.get('enabled', True)
        if not isinstance(enabled, bool):
            enabled = bool(enabled)

        if mode == 'recreate' and community_name == '65534':
            return _bad('RECREATE запрещён для 65534', 'source_recreate_default_community', 409)

        session = ctx.get_session()

        # duplicate
        dup = session.query(NetworkSource).filter(
            NetworkSource.url == url,
            NetworkSource.community_name == community_name,
        ).first()
        if dup is not None:
            return _bad('Источник с таким URL и ASN:COMM уже существует', 'duplicate_source', 409)

        # mode conflict
        conflict = ctx.crud.check_source_mode_conflict(session, community_name, new_mode=mode)
        if conflict:
            return _bad('Несовместимые режимы источников для одного ASN:COMM', conflict, 409)

        # resolve existing community for immediate binding
        community = None
        if community_name == '65534':
            community = ctx.crud.ensure_default_community(session)
            session.refresh(community)
        else:
            community = session.query(Community).filter(Community.name == community_name).first()

        src = NetworkSource(
            url=url,
            community_name=community_name,
            community_id=community.id if community else None,
            community_values=community.values if community else (derive_community_values(community_name) or ''),
            community_description=community.description if community else '',
            community_enabled=bool(community.enabled) if community else True,
            mode=mode,
            interval_seconds=interval,
            enabled=enabled,
            last_status='pending',
            last_stage=None,
            last_error=None,
        )
        session.add(src)
        try:
            session.commit()
        except Exception as exc:
            session.rollback()
            # catch unique race
            msg = str(exc).lower()
            if 'unique' in msg or 'uq_network_sources_url_name' in msg:
                return _bad('Источник с таким URL и ASN:COMM уже существует', 'duplicate_source', 409)
            raise

        session.refresh(src)
        result = {'source': source_to_dict(src, session=session)}, 201
        try:
            wake_worker()
        except Exception:
            pass
        return result
    except Exception as e:
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500
    finally:
        ctx.SYNC_LOCK.release()


@ctx.route('/api/sources/<int:source_id>', method='PUT')
def update_source(request):
    if not ctx.SYNC_LOCK.acquire(blocking=False):
        return dict(ctx.SYNC_IN_PROGRESS_ERROR), 409
    session = None
    try:
        source_id = int(request.path.split('/')[-1])
        data = request.body_data if request.body_data else {}
        session = ctx.get_session()
        src = session.query(NetworkSource).filter(NetworkSource.id == source_id).first()
        if src is None:
            return _bad('Источник не найден', 'source_not_found', 404)

        new_url = src.url
        if 'url' in data:
            url, url_err = validate_source_url(data.get('url'))
            if url_err:
                return _bad('Некорректный URL источника', url_err, 400)
            new_url = url

        new_name = src.community_name
        if 'community' in data or 'community_name' in data:
            community_name, err = _source_name_from_payload(data)
            if err:
                return err
            new_name = community_name

        new_mode = src.mode
        if 'mode' in data:
            mode = _normalize_mode(data.get('mode'))
            if mode is None:
                return _bad('Некорректный режим источника', 'invalid_source_mode', 400)
            new_mode = mode

        new_interval = src.interval_seconds
        if 'interval_seconds' in data:
            interval = _parse_interval(data.get('interval_seconds'))
            if interval is None:
                return _bad('Некорректный интервал синхронизации', 'invalid_source_interval', 400)
            new_interval = interval

        new_enabled = bool(src.enabled)
        if 'enabled' in data:
            if not isinstance(data['enabled'], bool):
                return _bad('enabled must be a boolean', 'enabled_not_boolean', 400)
            new_enabled = data['enabled']

        if new_mode == 'recreate' and new_name == '65534':
            return _bad('RECREATE запрещён для 65534', 'source_recreate_default_community', 409)

        # duplicate
        dup = session.query(NetworkSource).filter(
            NetworkSource.url == new_url,
            NetworkSource.community_name == new_name,
            NetworkSource.id != src.id,
        ).first()
        if dup is not None:
            return _bad('Источник с таким URL и ASN:COMM уже существует', 'duplicate_source', 409)

        # mode conflict - check on target name, excluding this source
        conflict = ctx.crud.check_source_mode_conflict(
            session, new_name, exclude_ids={src.id}, new_mode=new_mode
        )
        if conflict:
            return _bad('Несовместимые режимы источников для одного ASN:COMM', conflict, 409)

        key_changed = (
            new_url != src.url
            or new_name != str(src.community_name or '').strip()
            or new_mode != str(src.mode or '').strip().lower()
        )

        src.url = new_url
        src.community_name = new_name
        src.mode = new_mode
        src.interval_seconds = new_interval
        src.enabled = new_enabled

        # resolve community binding/snapshot
        if str(new_name).strip() == '65534':
            community = ctx.crud.ensure_default_community(session)
            session.refresh(community)
        else:
            community = session.query(Community).filter(Community.name == new_name).first()
        if community is not None:
            src.community_id = community.id
            src.community_values = community.values
            src.community_description = community.description
            src.community_enabled = bool(community.enabled)
        else:
            src.community_id = None
            src.community_values = derive_community_values(new_name) or ''
            src.community_description = ''
            src.community_enabled = True

        if key_changed:
            src.etag = None
            src.last_modified = None
            src.content_hash = None
            src.last_checked_at = None
            src.last_status = 'pending'
            src.last_stage = None
            src.last_error = None
            src.http_status = None
            src.last_duration_ms = None
            src.last_counts = None
            src.last_apply_status = None
            src.last_apply_detail = None

        try:
            session.commit()
        except Exception as exc:
            session.rollback()
            msg = str(exc).lower()
            if 'unique' in msg or 'uq_network_sources_url_name' in msg:
                return _bad('Источник с таким URL и ASN:COMM уже существует', 'duplicate_source', 409)
            raise

        session.refresh(src)
        result = {'source': source_to_dict(src, session=session)}, 200
        try:
            wake_worker()
        except Exception:
            pass
        return result
    except Exception as e:
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500
    finally:
        ctx.SYNC_LOCK.release()


@ctx.route('/api/sources/<int:source_id>', method='DELETE')
def delete_source(request):
    if not ctx.SYNC_LOCK.acquire(blocking=False):
        return dict(ctx.SYNC_IN_PROGRESS_ERROR), 409
    session = None
    try:
        source_id = int(request.path.split('/')[-1])
        delete_community_flag = str((request.args.get('delete_community') or ['0'])[0]).lower() in ('1', 'true', 'yes', 'on')
        session = ctx.get_session()
        src = session.query(NetworkSource).filter(NetworkSource.id == source_id).first()
        if src is None:
            return _bad('Источник не найден', 'source_not_found', 404)

        community_deleted = False
        deleted_networks = 0
        detached_sources = 0

        if delete_community_flag:
            # resolve target community
            target = None
            if src.community_id:
                target = session.query(Community).filter(Community.id == src.community_id).first()
            if target is None:
                target = session.query(Community).filter(Community.name == src.community_name).first()
            target_name = str(target.name or src.community_name or '').strip()
            if target_name == '65534':
                return _bad('Нельзя удалить ASN:COMM 65534', 'source_delete_default_community', 409)

            # count other sources that will be detached (remain)
            if target is not None:
                others = session.query(NetworkSource).filter(
                    NetworkSource.id != src.id,
                    (
                        (NetworkSource.community_id == target.id)
                        | (NetworkSource.community_name == str(target.name or '').strip())
                    )
                ).all()
                detached_sources = len({o.id for o in others})
            else:
                # Community already missing. Other sources with same name remain.
                others = session.query(NetworkSource).filter(
                    NetworkSource.id != src.id,
                    NetworkSource.community_name == str(src.community_name or '').strip(),
                ).all()
                detached_sources = len({o.id for o in others})

            # Delete the source itself first? Plan says "в одной транзакции удаляются: сам источник..."
            # We need to delete source and delete community rows atomically.
            session.delete(src)
            session.flush()

            if target is not None:
                # Snapshot before delete (delete_community_rows also snapshots, but be explicit/safe)
                result = ctx.crud.delete_community_rows(session, target.id)
                if result is not None:
                    community_deleted = True
                    deleted_networks = result['deleted_networks']
                    # detached_sources should be "остальные источники..." not counting deleted one.
                    # delete_community_rows counts all detached including none? It detached sources with community_id == target.id.
                    # But we already deleted src; flush done. So src is gone. Good.
                    # Recompute detached as remaining sources with same name (they now have community_id NULL).
                    remaining = session.query(NetworkSource).filter(
                        NetworkSource.community_name == str(target.name or '').strip()
                    ).count()
                    detached_sources = remaining
            else:
                community_deleted = False
                deleted_networks = 0

            session.commit()

            # audit
            try:
                session.add(AuditLog(
                    action='DELETE_SOURCE',
                    user_id='system',
                    diff_summary=(
                        f'Deleted source {source_id} {sanitize_url_for_log(src.url)} '
                        f'community={src.community_name} delete_community=1 '
                        f'community_deleted={community_deleted} deleted_networks={deleted_networks} '
                        f'detached_sources={detached_sources}'
                    ),
                ))
                session.commit()
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass
            if community_deleted:
                try:
                    session.add(AuditLog(
                        action='DELETE_COMMUNITY',
                        user_id='system',
                        diff_summary=(
                            f'Deleted community via source {source_id}: {src.community_name}; '
                            f'networks={deleted_networks}; detached_sources={detached_sources}'
                        ),
                    ))
                    session.commit()
                except Exception:
                    try:
                        session.rollback()
                    except Exception:
                        pass

            # No auto-apply. Regenerate staged so DB/staged stay consistent.
            ctx._regenerate_staged(session)
            return {
                'message': 'Источник удалён',
                'community_deleted': community_deleted,
                'deleted_networks': deleted_networks,
                'detached_sources': detached_sources,
            }, 200

        # delete without community
        session.delete(src)
        session.commit()
        try:
            session.add(AuditLog(
                action='DELETE_SOURCE',
                user_id='system',
                diff_summary=(
                    f'Deleted source {source_id} {sanitize_url_for_log(src.url)} '
                    f'community={src.community_name} delete_community=0'
                ),
            ))
            session.commit()
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
        return {
            'message': 'Источник удалён',
            'community_deleted': False,
            'deleted_networks': 0,
            'detached_sources': 0,
        }, 200
    except Exception as e:
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500
    finally:
        ctx.SYNC_LOCK.release()


@ctx.route('/api/sources/<int:source_id>/log', method='GET')
def get_source_log(request):
    try:
        source_id = int(request.path.rstrip('/').split('/')[-2])
        session = ctx.get_session()
        try:
            src = session.query(NetworkSource).filter(NetworkSource.id == source_id).first()
            if src is None:
                return _bad('Источник не найден', 'source_not_found', 404)
            d = source_to_dict(src, session=session)
            return {
                'id': d['id'],
                'url': d['url'],
                'community_name': d['community_name'],
                'last_checked_at': d['last_checked_at'],
                'last_status': d['last_status'],
                'last_error_kind': d.get('last_error_kind'),
                'http_status': d['http_status'],
                'last_message': d.get('last_message'),
                'last_error': d.get('last_error'),
                'last_attempt_log': getattr(src, 'last_attempt_log', None),
            }, 200
        finally:
            try:
                session.close()
            except Exception:
                pass
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500


@ctx.route('/api/sources/<int:source_id>/sync', method='POST')
def sync_source_now(request):
    try:
        source_id = int(request.path.rstrip('/').split('/')[-2])
        result = sync_source(source_id, apply_now=True, worker_mode=False)
        if result.get('status') == 'busy' or result.get('error_code') == 'source_sync_in_progress':
            return dict(ctx.SYNC_IN_PROGRESS_ERROR), 409
        if result.get('status') == 'not_found' or result.get('error_code') == 'source_not_found':
            return _bad('Источник не найден', 'source_not_found', 404)

        # Build response
        session = ctx.get_session()
        try:
            src = session.query(NetworkSource).filter(NetworkSource.id == source_id).first()
            body = {
                'status': 'ok' if result.get('ok') else 'error',
                'source': source_to_dict(src, session=session) if src else None,
                'changed': bool(result.get('changed')),
                'guard_trip': bool(result.get('guard_trip')),
                'apply_status': result.get('apply_status'),
                'counts': result.get('counts') or (json.loads(src.last_counts) if src and src.last_counts else None),
            }
            if result.get('error_code'):
                body['code'] = result['error_code']
                body['error'] = (src.last_error if src else None) or result.get('error_code')
            # Operational fetch/parse/apply errors return 200 with status=error
            return body, 200
        finally:
            try:
                session.close()
            except Exception:
                pass
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500

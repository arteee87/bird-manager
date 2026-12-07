"""BGP community CRUD API handlers.

Registered on import via ctx.route. Shared runtime state is read through
context at call time so rebinding (tests, restore) stays visible.
"""

# Conditional imports — work both as package and as script entry point
try:
    from . import context as ctx
    from .models import Community, NetworkSource, AuditLog
    from .validators import (
        derive_community_values,
        validate_community_name,
        validate_community_ref,
    )
except ImportError:
    import context as ctx
    from models import Community, NetworkSource, AuditLog
    from validators import (
        derive_community_values,
        validate_community_name,
        validate_community_ref,
    )


@ctx.route('/api/communities', method='GET')
def get_communities(request):
    """Get all communities from the database."""
    try:
        session = ctx.get_session()
        communities = ctx.crud.get_communities(session)
        community_list = [{
            'id': comm.id, 'name': comm.name, 'values': comm.values, 'description': comm.description,
            'enabled': comm.enabled,
        } for comm in communities]
        return {'communities': community_list, 'count': len(community_list)}, 200
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500


@ctx.route('/api/communities/count', method='GET')
def get_community_count(request):
    """Get the number of community records without returning their data.

    Used by the dashboard to show collapsed lists: only the count is
    loaded on startup, list contents are fetched lazily on expand.
    """
    try:
        session = ctx.get_session()
        count = ctx.crud.count_communities(session)
        return {'count': count}, 200
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500


@ctx.route('/api/communities', method='POST')
def create_community(request):
    """Create a new community record.

    The name is the source of truth for the community values: it is validated
    as ``ASN:VALUE`` or a bare ``ASN``, and when the caller supplies no
    ``values`` the name's own value is stored so later renames cannot silently
    change what a prefix is tagged with.
    """
    try:
        data = request.body_data if request.body_data else {}
        if not data or 'name' not in data:
            return {'error': 'Missing required field: name', 'code': 'missing_name'}, 400
        if 'enabled' in data and not isinstance(data['enabled'], bool):
            return {'error': 'enabled must be a boolean', 'code': 'enabled_not_boolean'}, 400

        name, derived, error, code = validate_community_name(data['name'])
        if error:
            return {'error': error, 'code': code}, 400

        raw_values = data.get('values')
        if raw_values is not None and str(raw_values).strip():
            values, error, code = validate_community_ref(raw_values)
            if error:
                return {'error': error, 'code': code}, 400
        else:
            values = derived

        session = ctx.get_session()
        if name == '65534':
            community = ctx.crud.ensure_default_community(session)
            ctx._regenerate_staged(session)
            return {'community': {
                'id': community.id, 'name': community.name, 'values': community.values, 'description': community.description,
                'enabled': community.enabled,
            }}, 200
        existing = session.query(Community).filter(Community.name == name).first()
        if existing is not None:
            ctx._regenerate_staged(session)
            return {'community': {
                'id': existing.id, 'name': existing.name, 'values': existing.values, 'description': existing.description,
                'enabled': existing.enabled,
            }}, 200
        community = ctx.crud.create_community(
            session=session,
            name=name,
            values=values,
            description=data.get('description', ''),
            enabled=data.get('enabled', True),
        )
        ctx._regenerate_staged(session)
        return {'community': {
            'id': community.id, 'name': community.name, 'values': community.values, 'description': community.description,
            'enabled': community.enabled,
        }}, 201
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500


@ctx.route('/api/communities/<int:community_id>', method='PUT')
def update_community(request):
    """Update an existing community record.

    A renamed community keeps its values only when they were derived from the
    old name: then they are re-derived from the new one, because they carry no
    information of their own. A value the operator set explicitly, or a list of
    them, is left alone.
    """
    if not ctx.SYNC_LOCK.acquire(blocking=False):
        return dict(ctx.SYNC_IN_PROGRESS_ERROR), 409
    session = None
    try:
        data = request.body_data if request.body_data else {}
        if 'enabled' in data and not isinstance(data['enabled'], bool):
            return {'error': 'enabled must be a boolean', 'code': 'enabled_not_boolean'}, 400
        community_id = int(request.path.split('/')[-1])

        session = ctx.get_session()
        existing = ctx.crud.get_community_by_id(session, community_id)
        if not existing:
            return {'error': 'Community not found', 'code': 'community_not_found'}, 404

        updates = dict(data)

        if 'values' in data and str(data.get('values') or '').strip():
            values, error, code = validate_community_ref(data['values'])
            if error:
                return {'error': error, 'code': code}, 400
            updates['values'] = values
        else:
            updates.pop('values', None)

        old_name = str(existing.name or '').strip()
        new_name = old_name
        if 'name' in data:
            name, derived, error, code = validate_community_name(data['name'])
            if error:
                return {'error': error, 'code': code}, 400
            updates['name'] = name
            new_name = name
            # Auto-managed means "equals what the old name implies". Anything
            # else was chosen on purpose and survives the rename.
            if (existing.values or '').strip() == (derive_community_values(existing.name) or ''):
                updates['values'] = derived

        if 'name' in updates and updates['name'] != old_name:
            duplicate = session.query(Community).filter(
                Community.name == updates['name'],
                Community.id != community_id,
            ).first()
            if duplicate is not None:
                return {'error': 'Community name already exists', 'code': 'duplicate_community_name'}, 409

        # Preflight source conflicts for rename (before commit).
        attached_sources = session.query(NetworkSource).filter(
            NetworkSource.community_id == community_id
        ).all()
        if new_name != old_name and attached_sources:
            # Duplicate (url, community_name) against sources already at new_name.
            for src in attached_sources:
                conflict = session.query(NetworkSource).filter(
                    NetworkSource.url == src.url,
                    NetworkSource.community_name == new_name,
                    NetworkSource.id != src.id,
                ).first()
                if conflict is not None:
                    return {'error': 'Источник с таким URL и ASN:COMM уже существует', 'code': 'duplicate_source'}, 409
            # Mode compatibility: moved sources + sources already at new_name.
            existing_at_new = session.query(NetworkSource).filter(
                NetworkSource.community_name == new_name,
                NetworkSource.community_id != community_id,
            ).all()
            modes = [str(s.mode or '').strip().lower() for s in attached_sources]
            modes += [str(s.mode or '').strip().lower() for s in existing_at_new]
            authoritative = {'as_is', 'recreate'}
            has_auth = any(m in authoritative for m in modes)
            has_add = any(m == 'add' for m in modes)
            if has_auth and (len(modes) > 1 or has_add):
                return {'error': 'Несовместимые режимы источников для одного ASN:COMM', 'code': 'source_mode_conflict'}, 409

        # Apply community updates.
        for key, value in updates.items():
            if hasattr(existing, key):
                setattr(existing, key, value)

        # Update attached sources: follow rename and refresh snapshot.
        for src in attached_sources:
            src.community_name = new_name
            src.community_values = existing.values
            src.community_description = existing.description
            src.community_enabled = bool(existing.enabled)

        # Update detached sources with same (new) name snapshot as well.
        detached_same_name = session.query(NetworkSource).filter(
            NetworkSource.community_name == new_name,
            NetworkSource.community_id.is_(None),
        ).all()
        for src in detached_same_name:
            if any(src.id == a.id for a in attached_sources):
                continue
            src.community_values = existing.values
            src.community_description = existing.description
            src.community_enabled = bool(existing.enabled)

        session.commit()

        audit = AuditLog(
            action='UPDATE_COMMUNITY',
            user_id='system',
            diff_summary=f'Updated community {community_id}: {updates}',
        )
        session.add(audit)
        session.commit()

        ctx._regenerate_staged(session)
        return {'community': {
            'id': existing.id, 'name': existing.name, 'values': existing.values, 'description': existing.description,
            'enabled': existing.enabled,
        }}, 200
    except Exception as e:
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500
    finally:
        ctx.SYNC_LOCK.release()


@ctx.route('/api/communities/<int:community_id>', method='DELETE')
def delete_community(request):
    """Delete a community record."""
    if not ctx.SYNC_LOCK.acquire(blocking=False):
        return dict(ctx.SYNC_IN_PROGRESS_ERROR), 409
    try:
        community_id = int(request.path.split('/')[-1])

        session = ctx.get_session()
        existing = ctx.crud.get_community_by_id(session, community_id)
        if not existing:
            return {'error': 'Community not found', 'code': 'community_not_found'}, 404

        community = ctx.crud.delete_community(
            session=session, community_id=community_id
        )
        if community:
            ctx._regenerate_staged(session)
            return {
                'message': 'Community deleted',
                'community': {'id': community.id, 'name': community.name},
            }, 200
        return {'error': 'Community not found', 'code': 'community_not_found'}, 404
    except Exception as e:
        return {'error': ctx._error_message(e), 'code': 'server_error'}, 500
    finally:
        ctx.SYNC_LOCK.release()

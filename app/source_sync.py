"""Online network-source fetch, parse, mode application, and sync pipeline."""

import hashlib
import json
import os
import re
import time
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

import requests
from sqlalchemy.exc import IntegrityError

try:
    from . import context as ctx
    from .config_generator import _as_community_ids
    from .log import log
    from .models import AuditLog, Community, Network, NetworkSource
    from .parsing_engine import ParsingEngine, network_sort_key
    from .utils import local_now
    from .validators import derive_community_values, validate_community_name
except ImportError:  # pragma: no cover - direct script execution
    import context as ctx
    from config_generator import _as_community_ids
    from log import log
    from models import AuditLog, Community, Network, NetworkSource
    from parsing_engine import ParsingEngine, network_sort_key
    from utils import local_now
    from validators import derive_community_values, validate_community_name


PARSER = ParsingEngine()

MODE_ADD = 'add'
MODE_AS_IS = 'as_is'
MODE_RECREATE = 'recreate'
VALID_MODES = {MODE_ADD, MODE_AS_IS, MODE_RECREATE}

MIN_INTERVAL = 600
MAX_INTERVAL = 15552000  # 6 months
DEFAULT_INTERVAL = 3600
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_REDIRECTS = 5
FETCH_TIMEOUT = (5, 20)

APPLY_OK = {'ok', 'not_needed'}
APPLY_RETRY_STATUSES = {'error', 'warning'}
STAGE_GENERATE = 'generate'
STAGE_FETCH = 'fetch'
STAGE_PARSE = 'parse'
STAGE_STORE = 'store'
STAGE_APPLY = 'apply'
MAX_ATTEMPT_LOG_CHARS = 32768

#: Destructive-sync guard (audit finding A2): an as-is/recreate sync that
#: shrinks the stored prefix count below this ratio of the previous
#: successful sync waits for explicit operator approval instead of
#: auto-applying. BIRD_SYNC_GUARD_RATIO=0 disables the guard.
GUARD_DEFAULT_RATIO = 0.5
#: The guard only applies to scopes that previously held at least this many
#: valid prefixes, so small lists do not trip it on routine fluctuation.
GUARD_DEFAULT_MIN_PREVIOUS = 100


class SourceSyncError(Exception):
    def __init__(self, code, message=None, *, http_status=None, stage=None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.http_status = http_status
        self.stage = stage


def _strip_query(url):
    try:
        parts = urlsplit(str(url or ''))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, '', parts.fragment))
    except Exception:
        return str(url or '').split('?', 1)[0]


def sanitize_url_for_log(url):
    """URL without query string for journald/last_error."""
    clean = _strip_query(url)
    # Do not leak userinfo in logs/errors either.
    try:
        parts = urlsplit(clean)
        if parts.username or parts.password:
            netloc = parts.hostname or ''
            if parts.port:
                netloc = f'{netloc}:{parts.port}'
            clean = urlunsplit((parts.scheme, netloc, parts.path, '', parts.fragment))
    except Exception:
        pass
    return clean


_PATH_RE = re.compile(r'(/[^/\s\'"<>]+)+/[^/\s\'"<>]+\.py[oc]?')
_FILELINE_RE = re.compile(r'File "[^"]+", line \d+(?:, in [^\s]+)?')
_HEXADDR_RE = re.compile(r'0x[0-9a-fA-F]+')
_WS_RE = re.compile(r'[\r\n\t]+')
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def sanitize_error_detail(detail, limit=300):
    """Sanitize error detail: strip URLs/queries, paths, tracebacks, addresses."""
    text = str(detail or '')
    if not text:
        return ''
    text = _URL_RE.sub(lambda m: sanitize_url_for_log(m.group(0)), text)
    text = _FILELINE_RE.sub('', text)
    text = _PATH_RE.sub('<path>', text)
    text = _HEXADDR_RE.sub('<hex>', text)
    text = _WS_RE.sub(' ', text)
    text = re.sub(r'\s{2,}', ' ', text).strip(' ;,')
    if len(text) > limit:
        text = text[:limit - 3].rstrip() + '...'
    return text


def _iter_exception_chain(exc, limit=5):
    seen = set()
    cur = exc
    for _ in range(limit):
        if cur is None or id(cur) in seen:
            break
        yield cur
        seen.add(id(cur))
        nxt = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
        cur = nxt


def _safe_reason_from_chain(exc):
    """Extract a short, safe reason from an exception chain."""
    reasons = []
    for e in _iter_exception_chain(exc):
        name = e.__class__.__name__
        msg = sanitize_error_detail(str(e), limit=200)
        low = f'{name} {msg}'.lower()
        if 'nameresolutionerror' in low or 'temporary failure in name resolution' in low \
           or 'name or service not known' in low or 'nodename nor servname provided' in low \
           or 'nxdomain' in low or 'failed to resolve' in low:
            return 'DNS resolution failed (name not resolved)'
        if isinstance(e, requests.exceptions.ConnectTimeout) or 'connect timeout' in low:
            return 'Connect timeout'
        if isinstance(e, requests.exceptions.ReadTimeout) or 'read timed out' in low or 'read timeout' in low:
            return 'Read timeout'
        if isinstance(e, requests.exceptions.SSLError) or 'ssl' in low or 'certificate' in low or 'tls' in low:
            if 'certificate has expired' in low:
                return 'TLS certificate verify failed (certificate has expired)'
            if 'hostname mismatch' in low or 'doesn\'t match' in low:
                return 'TLS certificate verify failed (hostname mismatch)'
            if 'self signed' in low or 'self-signed' in low:
                return 'TLS certificate verify failed (self-signed certificate)'
            if 'verify failed' in low:
                return 'TLS certificate verify failed'
            return 'TLS/SSL error'
        if 'connection refused' in low or 'errno 111' in low:
            return 'Connection refused'
        if 'connection reset' in low or 'errno 104' in low:
            return 'Connection reset by peer'
        if 'network is unreachable' in low or 'errno 101' in low:
            return 'Network unreachable'
        if 'no route to host' in low or 'errno 113' in low:
            return 'No route to host'
        if isinstance(e, requests.exceptions.TooManyRedirects):
            return 'Too many redirects'
        if 'timed out' in low or 'timeout' in low:
            reasons.append('Request timed out')
    if reasons:
        return reasons[0]
    return exc.__class__.__name__


def classify_fetch_exception(exc):
    """Map requests/transport exceptions to a safe, stable error kind and detail."""
    for e in _iter_exception_chain(exc):
        name = e.__class__.__name__
        msg = sanitize_error_detail(str(e), limit=200)
        low = f'{name} {msg}'.lower()
        if 'nameresolutionerror' in low or 'temporary failure in name resolution' in low \
           or 'name or service not known' in low or 'nodename nor servname provided' in low \
           or 'nxdomain' in low or 'failed to resolve' in low:
            return 'dns_error', _safe_reason_from_chain(exc)
        if isinstance(e, requests.exceptions.ConnectTimeout) or ('connect timeout' in low and 'read' not in low):
            return 'timeout_connect', _safe_reason_from_chain(exc)
        if isinstance(e, requests.exceptions.ReadTimeout) or 'read timed out' in low or 'read timeout' in low:
            return 'timeout_read', _safe_reason_from_chain(exc)
        if isinstance(e, requests.exceptions.SSLError) or 'certificate verify failed' in low or 'sslerror' in low:
            return 'tls_error', _safe_reason_from_chain(exc)
        if isinstance(e, requests.exceptions.TooManyRedirects):
            return 'too_many_redirects', 'Too many redirects'
        if 'connection refused' in low or 'errno 111' in low:
            return 'connection_refused', 'Connection refused'
        if 'connection reset' in low or 'errno 104' in low:
            return 'connection_reset', 'Connection reset by peer'
        if 'network is unreachable' in low or 'errno 101' in low:
            return 'network_unreachable', 'Network unreachable'
        if 'no route to host' in low or 'errno 113' in low:
            return 'host_unreachable', 'No route to host'

    if isinstance(exc, requests.exceptions.ConnectionError):
        return 'unreachable', _safe_reason_from_chain(exc)
    if isinstance(exc, requests.exceptions.RequestException):
        return 'fetch_error', _safe_reason_from_chain(exc)
    return 'fetch_error', exc.__class__.__name__


def validate_source_url(url):
    raw = str(url or '').strip()
    if not raw:
        return None, 'invalid_source_url'
    if len(raw) > 2048:
        return None, 'invalid_source_url'
    try:
        parts = urlsplit(raw)
    except Exception:
        return None, 'invalid_source_url'
    scheme = (parts.scheme or '').lower()
    if scheme not in ('http', 'https'):
        return None, 'invalid_source_url'
    if not parts.hostname:
        return None, 'invalid_source_url'
    if parts.username or parts.password:
        return None, 'invalid_source_url'
    # Normalize: keep as provided (including query) for fetch, but it's valid.
    return raw, None


def canonical_community_name(name):
    canonical, _derived, error, _code = validate_community_name(name)
    if error:
        return None
    return canonical


def ensure_default_community(session):
    return ctx.crud.ensure_default_community(session)


def _app_version():
    try:
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        v = (root / 'VERSION').read_text(encoding='utf-8').strip()
        return v or '0'
    except Exception:
        return '0'


def fetch_source(url, etag=None, last_modified=None, conditional=True):
    """Fetch a source URL with limits and optional conditional headers."""
    started = time.monotonic()
    safe_url = sanitize_url_for_log(url)
    validated, err = validate_source_url(url)
    if err:
        return {
            'status': 'error', 'code': err,
            'error_kind': 'invalid_url',
            'error_class': 'ValidationError',
            'safe_error': f'Invalid URL: {safe_url}',
            'error': f'Некорректный URL: {safe_url}',
            'http_status': None, 'text': None,
            'etag': None, 'last_modified': None,
            'duration_ms': int((time.monotonic() - started) * 1000),
        }

    headers = {
        'User-Agent': f'bird-manager/{_app_version()}',
        'Accept': '*/*',
    }
    if conditional:
        if etag:
            headers['If-None-Match'] = etag
        if last_modified:
            headers['If-Modified-Since'] = last_modified

    session = requests.Session()
    session.max_redirects = MAX_REDIRECTS
    try:
        resp = session.get(
            validated,
            stream=True,
            timeout=FETCH_TIMEOUT,
            allow_redirects=True,
            headers=headers,
            verify=True,
        )
    except Exception as exc:
        error_kind, safe_detail = classify_fetch_exception(exc)
        error_class = exc.__class__.__name__
        safe_error = f'{safe_detail}: {safe_url}'
        # Keep legacy code mapping for compatibility.
        code = 'source_fetch_failed'
        return {
            'status': 'error', 'code': code,
            'error_kind': error_kind,
            'error_class': error_class,
            'safe_error': safe_error,
            'error': f'Ошибка загрузки {safe_url}: {safe_detail}',
            'http_status': None, 'text': None,
            'etag': None, 'last_modified': None,
            'duration_ms': int((time.monotonic() - started) * 1000),
        }

    try:
        status_code = int(resp.status_code)
        resp_etag = resp.headers.get('ETag')
        resp_lm = resp.headers.get('Last-Modified')
        if status_code == 304 and conditional:
            return {
                'status': 'not_modified', 'code': None, 'error': None,
                'error_kind': None, 'error_class': None, 'safe_error': None,
                'http_status': 304, 'text': None,
                'etag': resp_etag or etag,
                'last_modified': resp_lm or last_modified,
                'duration_ms': int((time.monotonic() - started) * 1000),
            }
        if status_code < 200 or status_code >= 300:
            safe_error = f'HTTP {status_code} while fetching {safe_url}'
            return {
                'status': 'error', 'code': 'source_http_error',
                'error_kind': 'http_error',
                'error_class': f'HTTP{status_code}',
                'safe_error': safe_error,
                'error': f'HTTP {status_code} при загрузке {safe_url}',
                'http_status': status_code, 'text': None,
                'etag': resp_etag, 'last_modified': resp_lm,
                'duration_ms': int((time.monotonic() - started) * 1000),
            }

        content_length = resp.headers.get('Content-Length')
        if content_length:
            try:
                if int(content_length) > MAX_BODY_BYTES:
                    safe_error = f'Response too large (> {MAX_BODY_BYTES} bytes): {safe_url}'
                    return {
                        'status': 'error', 'code': 'source_too_large',
                        'error_kind': 'too_large',
                        'error_class': 'ResponseTooLarge',
                        'safe_error': safe_error,
                        'error': f'Ответ слишком большой (> {MAX_BODY_BYTES} байт): {safe_url}',
                        'http_status': status_code, 'text': None,
                        'etag': resp_etag, 'last_modified': resp_lm,
                        'duration_ms': int((time.monotonic() - started) * 1000),
                    }
            except ValueError:
                pass

        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                safe_error = f'Response too large (> {MAX_BODY_BYTES} bytes): {safe_url}'
                return {
                    'status': 'error', 'code': 'source_too_large',
                    'error_kind': 'too_large',
                    'error_class': 'ResponseTooLarge',
                    'safe_error': safe_error,
                    'error': f'Ответ слишком большой (> {MAX_BODY_BYTES} байт): {safe_url}',
                    'http_status': status_code, 'text': None,
                    'etag': resp_etag, 'last_modified': resp_lm,
                    'duration_ms': int((time.monotonic() - started) * 1000),
                }
            chunks.append(chunk)
        body = b''.join(chunks)
        text = body.decode('utf-8', errors='replace')
        content_hash = hashlib.sha256(body).hexdigest()
        return {
            'status': 'ok', 'code': None, 'error': None,
            'error_kind': None, 'error_class': None, 'safe_error': None,
            'http_status': status_code, 'text': text,
            'etag': resp_etag, 'last_modified': resp_lm,
            'content_hash': content_hash,
            'duration_ms': int((time.monotonic() - started) * 1000),
        }
    finally:
        try:
            resp.close()
        except Exception:
            pass
        try:
            session.close()
        except Exception:
            pass

def _source_community_snapshot(source):
    return {
        'values': source.community_values,
        'description': source.community_description,
        'enabled': True if source.community_enabled is None else bool(source.community_enabled),
    }


def _snapshot_from_community(community):
    return {
        'values': community.values,
        'description': community.description,
        'enabled': True if community.enabled is None else bool(community.enabled),
    }


def _ensure_default_community_nocommit(session):
    comm = session.query(Community).filter(Community.name == '65534').order_by(Community.id).first()
    if comm is None:
        comm = Community(
            name='65534',
            values='65534:0',
            description='default',
            enabled=True,
        )
        session.add(comm)
        session.flush()
    else:
        if not (comm.description or '').strip():
            comm.description = 'default'
        if not (comm.values or '').strip():
            comm.values = '65534:0'
        session.flush()
    return comm


def _create_community_from_source(session, source):
    name = str(source.community_name or '').strip()
    if name == '65534':
        comm = _ensure_default_community_nocommit(session)
    else:
        snap = _source_community_snapshot(source)
        values = snap['values']
        if not str(values or '').strip():
            values = derive_community_values(name) or ''
        comm = Community(
            name=name,
            values=values,
            description=snap['description'] or '',
            enabled=snap['enabled'],
        )
        session.add(comm)
        session.flush()
    # Bind all detached sources with same name.
    same_name = session.query(NetworkSource).filter(
        NetworkSource.community_name == name,
        NetworkSource.community_id.is_(None),
    ).all()
    for src in same_name:
        src.community_id = comm.id
    source.community_id = comm.id
    return comm, True


def resolve_target_community(session, source, allow_create=False):
    """Resolve source target community. Returns (community, created)."""
    name = str(source.community_name or '').strip()
    comm = None
    if source.community_id:
        comm = session.query(Community).filter(Community.id == source.community_id).first()
        if comm is not None:
            # Sync name to actual community name (renamed outside API protection?)
            actual_name = str(comm.name or '').strip()
            if actual_name and actual_name != name:
                source.community_name = actual_name
                name = actual_name
    if comm is None:
        comm = session.query(Community).filter(Community.name == name).order_by(Community.id).first()
    if comm is None:
        if not allow_create:
            return None, False
        return _create_community_from_source(session, source)

    # Bind this and other detached same-name sources.
    source.community_id = comm.id
    same_name = session.query(NetworkSource).filter(
        NetworkSource.community_name == name,
        NetworkSource.community_id.is_(None),
    ).all()
    for src in same_name:
        src.community_id = comm.id

    # Update snapshot from resolved community.
    snap = _snapshot_from_community(comm)
    source.community_values = snap['values']
    source.community_description = snap['description']
    source.community_enabled = snap['enabled']
    # Also refresh snapshot for other same-name sources? Plan says "При каждом успешном резолве обновляем снимок настроек цели..."
    # For the resolved source definitely; for others with same name it's also reasonable and cheap.
    for src in session.query(NetworkSource).filter(NetworkSource.community_name == name).all():
        src.community_values = snap['values']
        src.community_description = snap['description']
        src.community_enabled = snap['enabled']
        src.community_id = comm.id
    return comm, False


def _load_networks_by_prefix(session):
    networks = session.query(Network).all()
    by_prefix = {}
    for net in networks:
        by_prefix[str(net.prefix)] = net
    return networks, by_prefix


def _community_snapshot_for_recreate(session, community, source):
    # Prefer live community values; fall back to source snapshot.
    if community is not None:
        return _snapshot_from_community(community)
    snap = _source_community_snapshot(source)
    if not str(snap['values'] or '').strip():
        snap['values'] = derive_community_values(str(source.community_name or '').strip()) or ''
    if snap['description'] is None:
        snap['description'] = ''
    return snap


def _set_network_communities(network, ids):
    unique = []
    seen = set()
    for cid in ids:
        try:
            cid = int(cid)
        except Exception:
            continue
        if cid in seen:
            continue
        seen.add(cid)
        unique.append(cid)
    network.community_ids = json.dumps(unique)


def _network_has_community(network, community_id):
    return int(community_id) in set(_as_community_ids(network.community_ids))


def _add_community_to_network(network, community_id):
    ids = _as_community_ids(network.community_ids)
    cid = int(community_id)
    if cid in ids:
        return False
    ids.append(cid)
    _set_network_communities(network, ids)
    return True


def _remove_community_from_network(network, community_id):
    cid = int(community_id)
    ids = _as_community_ids(network.community_ids)
    if cid not in ids:
        return False, ids
    remaining = [i for i in ids if i != cid]
    _set_network_communities(network, remaining)
    return True, remaining


def _create_network_row(session, prefix, community_id):
    net = Network(
        prefix=prefix,
        description='',
        status='pending',
        community_ids=json.dumps([int(community_id)]),
        enabled=True,
    )
    session.add(net)
    return net


def apply_mode_add(session, community, prefixes, by_prefix):
    counts = {'added': 0, 'attached': 0, 'detached': 0, 'deleted': 0, 'unchanged': 0}
    cid = int(community.id)
    for prefix in prefixes:
        net = by_prefix.get(prefix)
        if net is None:
            net = _create_network_row(session, prefix, cid)
            by_prefix[prefix] = net
            counts['added'] += 1
            continue
        if _network_has_community(net, cid):
            counts['unchanged'] += 1
            continue
        _add_community_to_network(net, cid)
        counts['attached'] += 1
    return counts


def apply_mode_as_is(session, community, prefixes, by_prefix):
    counts = {'added': 0, 'attached': 0, 'detached': 0, 'deleted': 0, 'unchanged': 0}
    cid = int(community.id)
    target_set = set(prefixes)
    for prefix in prefixes:
        net = by_prefix.get(prefix)
        if net is None:
            net = _create_network_row(session, prefix, cid)
            by_prefix[prefix] = net
            counts['added'] += 1
            continue
        if _network_has_community(net, cid):
            counts['unchanged'] += 1
            continue
        _add_community_to_network(net, cid)
        counts['attached'] += 1

    # Remove membership for networks in D but not in S.
    # Iterate over a copy because we may delete.
    for net in list(by_prefix.values()):
        ids = _as_community_ids(net.community_ids)
        if cid not in ids:
            continue
        if str(net.prefix) in target_set:
            continue
        removed, remaining = _remove_community_from_network(net, cid)
        if not removed:
            continue
        if remaining:
            counts['detached'] += 1
        else:
            session.delete(net)
            by_prefix.pop(str(net.prefix), None)
            counts['deleted'] += 1
    return counts


def apply_mode_recreate(session, source, community, prefixes, by_prefix):
    counts = {
        'added': 0, 'attached': 0, 'detached': 0, 'deleted': 0, 'unchanged': 0,
        'community_created': 0, 'community_recreated': 0,
    }
    name = str(source.community_name or '').strip()
    old_comm = community
    snap = _community_snapshot_for_recreate(session, old_comm, source)

    if old_comm is not None:
        old_id = int(old_comm.id)
        # Snapshot sources before deletion (same transaction).
        ctx.crud.snapshot_community_sources(session, old_comm, names=[name])

        # Delete/detach networks that belong to old community.
        # by_prefix already contains all DB networks for this transaction.
        for net in list(by_prefix.values()):
            ids = _as_community_ids(net.community_ids)
            if old_id not in ids:
                continue
            remaining = [i for i in ids if i != old_id]
            if remaining:
                _set_network_communities(net, remaining)
                counts['detached'] += 1
            else:
                session.delete(net)
                by_prefix.pop(str(net.prefix), None)
                counts['deleted'] += 1

        # Delete old community and redirect affected sources.
        affected_sources = session.query(NetworkSource).filter(
            (NetworkSource.community_id == old_id)
            | ((NetworkSource.community_id.is_(None)) & (NetworkSource.community_name == name))
        ).all()
        session.delete(old_comm)
        session.flush()

        new_comm = Community(
            name=name,
            values=snap['values'] or derive_community_values(name) or '',
            description=snap['description'] or '',
            enabled=snap['enabled'],
        )
        session.add(new_comm)
        session.flush()

        for src in affected_sources:
            src.community_id = new_comm.id
            src.community_name = name
            src.community_values = new_comm.values
            src.community_description = new_comm.description
            src.community_enabled = bool(new_comm.enabled)
        source.community_id = new_comm.id

        counts['community_recreated'] = 1
        target_comm = new_comm
    else:
        # Community missing - skip deletion, create from snapshot.
        if name == '65534':
            target_comm = _ensure_default_community_nocommit(session)
        else:
            target_comm = Community(
                name=name,
                values=snap['values'] or derive_community_values(name) or '',
                description=snap['description'] or '',
                enabled=snap['enabled'],
            )
            session.add(target_comm)
            session.flush()
        for src in session.query(NetworkSource).filter(
            NetworkSource.community_name == name
        ).all():
            src.community_id = target_comm.id
            src.community_values = target_comm.values
            src.community_description = target_comm.description
            src.community_enabled = bool(target_comm.enabled)
        source.community_id = target_comm.id
        counts['community_created'] = 1

    cid = int(target_comm.id)

    # Add new prefixes from scratch view. by_prefix is authoritative in this
    # transaction: no per-prefix DB lookup needed.
    for prefix in prefixes:
        net = by_prefix.get(prefix)
        if net is None:
            net = _create_network_row(session, prefix, cid)
            by_prefix[prefix] = net
            counts['added'] += 1
            continue
        if _network_has_community(net, cid):
            counts['unchanged'] += 1
        else:
            _add_community_to_network(net, cid)
            counts['attached'] += 1

    # Update snapshots on all same-name sources to the new community.
    for src in session.query(NetworkSource).filter(NetworkSource.community_name == name).all():
        src.community_id = cid
        src.community_values = target_comm.values
        src.community_description = target_comm.description
        src.community_enabled = bool(target_comm.enabled)

    return counts, target_comm


def _counts_dict(**kwargs):
    base = {
        'parsed': 0, 'invalid': 0,
        'community_created': 0, 'community_recreated': 0,
        'added': 0, 'attached': 0, 'detached': 0, 'deleted': 0, 'unchanged': 0,
        'duration_ms': 0, 'apply_status': None,
    }
    base.update({k: v for k, v in kwargs.items() if k in base})
    return base


def _set_source_counts(source, counts):
    source.last_counts = json.dumps(counts, ensure_ascii=False)


def _mark_error(source, *, stage, code, error, http_status=None, duration_ms=None,
                apply_status=None, apply_detail=None, checked_at=None, error_kind=None):
    source.last_status = 'error'
    source.last_stage = stage
    source.last_error = sanitize_error_detail(error, limit=500) if error else code
    if error_kind is not None:
        source.last_error_kind = error_kind
    if http_status is not None:
        source.http_status = http_status
    if duration_ms is not None:
        source.last_duration_ms = duration_ms
    if checked_at is not None:
        source.last_checked_at = checked_at
    if apply_status is not None:
        source.last_apply_status = apply_status
    if apply_detail is not None:
        source.last_apply_detail = apply_detail


def _audit_sync(session, source, *, action, summary):
    try:
        session.add(AuditLog(
            action=action,
            user_id='source-sync',
            diff_summary=(summary or '')[:4000],
        ))
        session.commit()
    except Exception:
        try:
            session.rollback()
        except Exception:
            pass


def _log_sync(level, msg):
    line = f'[SYNC] {msg}'
    if level == 'error':
        log.error(line)
    elif level == 'warning':
        log.warning(line)
    else:
        log.info(line)


def _alog(attempt_log, stage, status, **fields):
    """Append a sanitized attempt-log line (in-memory)."""
    if attempt_log is None:
        return
    ts = local_now().isoformat(sep=' ', timespec='seconds')
    parts = [ts, f'stage={stage}', f'status={status}']
    for k, v in fields.items():
        if v is None or v == '':
            continue
        val = sanitize_error_detail(v, limit=300) if isinstance(v, str) else str(v)
        val = val.replace('"', "'")
        if ' ' in val or '=' in val:
            parts.append(f'{k}="{val}"')
        else:
            parts.append(f'{k}={val}')
    attempt_log.append(' '.join(parts))


def _set_attempt_log(source, attempt_log):
    if source is None:
        return
    if not attempt_log:
        source.last_attempt_log = None
        return
    text = '\n'.join(attempt_log)
    if len(text) > MAX_ATTEMPT_LOG_CHARS:
        text = text[-MAX_ATTEMPT_LOG_CHARS:]
        # keep from first full line
        nl = text.find('\n')
        if nl >= 0:
            text = text[nl + 1:]
    source.last_attempt_log = text


def _parsed_count_from_counts(counts):
    if not isinstance(counts, dict):
        return None
    val = counts.get('parsed')
    try:
        return int(val)
    except Exception:
        return None


def _compute_change_delta(source, new_counts):
    prev = getattr(source, 'previous_parsed_count', None)
    cur = _parsed_count_from_counts(new_counts)
    if cur is None or prev is None:
        return None
    try:
        return int(cur) - int(prev)
    except Exception:
        return None


def _guard_settings():
    """Return ``(ratio, min_previous)`` for the destructive-sync guard.

    Read from the environment on every call so an operator can tune or
    disable the guard (``BIRD_SYNC_GUARD_RATIO=0``) without a code change.
    Invalid values fall back to the defaults.
    """
    try:
        ratio = float(os.environ.get('BIRD_SYNC_GUARD_RATIO', '') or GUARD_DEFAULT_RATIO)
    except ValueError:
        ratio = GUARD_DEFAULT_RATIO
    try:
        min_prev = int(os.environ.get('BIRD_SYNC_GUARD_MIN_PREVIOUS', '') or GUARD_DEFAULT_MIN_PREVIOUS)
    except ValueError:
        min_prev = GUARD_DEFAULT_MIN_PREVIOUS
    return min(max(ratio, 0.0), 1.0), max(0, min_prev)


def _valid_count_from_counts(counts):
    """Number of prefixes a sync stores: parsed tokens minus invalid ones.

    ``counts['parsed']`` includes unparseable/repairable tokens; the guard
    must compare what would actually be stored, otherwise an upstream file
    that turns into garbage (valid count drops, parsed count does not)
    would slip through.
    """
    if not isinstance(counts, dict):
        return None
    try:
        parsed = int(counts.get('parsed'))
        invalid = int(counts.get('invalid') or 0)
    except (TypeError, ValueError):
        return None
    return max(0, parsed - invalid)


#: Apply statuses that mean "changes are staged but not live yet". An
#: unchanged sync must not clear them: only a successful Apply may.
WAITING_APPLY_STATUSES = ('skipped_dirty', 'pending_approval')


def _apply_status_for_unchanged(source, counts, previous_status):
    """Keep waiting statuses on a no-op sync; otherwise mark not_needed."""
    status = str(previous_status or '')
    if status in WAITING_APPLY_STATUSES:
        counts['apply_status'] = status
        return
    source.last_apply_status = 'not_needed'
    source.last_apply_detail = None
    counts['apply_status'] = 'not_needed'


def _destructive_drop(mode, previous_valid, new_counts):
    """Detect a destructive sync result (audit finding A2).

    ``previous_valid`` is the number of prefixes that were stored in the
    target scope before this sync ran (an int), or a legacy counts dict.
    Using the live scope instead of ``last_counts`` keeps the guard armed
    after a 304 or a failed fetch zeroed the last-attempt counters.

    Returns ``{'previous': int, 'new': int, 'ratio': float}`` when an
    as-is/recreate sync shrank the stored prefix count below
    ``ratio`` of the previous count, and only for scopes that previously
    held at least ``min_previous`` valid prefixes. Returns ``None`` for
    add-mode syncs, first syncs (no previous counts), disabled guard,
    growth, and stable lists.
    """
    if mode not in (MODE_AS_IS, MODE_RECREATE):
        return None
    if isinstance(previous_valid, dict):
        previous_valid = _valid_count_from_counts(previous_valid)
    new_valid = _valid_count_from_counts(new_counts)
    if previous_valid is None or new_valid is None:
        return None
    old_valid = int(previous_valid)
    ratio, min_prev = _guard_settings()
    if ratio <= 0 or old_valid < min_prev:
        return None
    if new_valid >= old_valid * ratio:
        return None
    return {'previous': old_valid, 'new': new_valid, 'ratio': ratio}


def _maybe_set_previous_parsed(source, old_parsed, new_counts, already_set):
    """Set previous_parsed_count once per sync when a new parsed count is known."""
    if already_set:
        return True
    new_parsed = _parsed_count_from_counts(new_counts)
    if new_parsed is None:
        return False
    if old_parsed is not None:
        try:
            source.previous_parsed_count = int(old_parsed)
        except Exception:
            pass
    return True


def _last_message_for_source(source):
    status = str(getattr(source, 'last_status', '') or '')
    kind = str(getattr(source, 'last_error_kind', '') or '')
    http_status = getattr(source, 'http_status', None)
    if status == 'ok':
        return f'HTTP {http_status}' if http_status else 'OK'
    if status == 'unchanged':
        return f'HTTP {http_status}' if http_status else 'Unchanged'
    if kind == 'dns_error':
        return 'DNS error'
    if kind in ('timeout_connect', 'timeout_read'):
        return 'Timeout'
    if kind == 'tls_error':
        return 'TLS error'
    if kind == 'connection_refused':
        return 'Connection refused'
    if kind == 'connection_reset':
        return 'Connection reset'
    if kind in ('network_unreachable', 'host_unreachable', 'unreachable'):
        return 'Unreachable'
    if kind == 'too_many_redirects':
        return 'Too many redirects'
    if kind == 'too_large':
        return 'Too large'
    if kind == 'parse_error':
        return 'Parse error'
    if kind in ('store_error', 'generate_error'):
        return 'Sync error'
    if kind == 'http_error' and http_status:
        return f'HTTP {http_status}'
    if http_status:
        return f'HTTP {http_status}'
    if status == 'error':
        return 'Error'
    return 'Pending' 


def source_to_dict(source, session=None):
    counts = None
    raw_counts = getattr(source, 'last_counts', None)
    if raw_counts:
        try:
            counts = json.loads(raw_counts)
        except Exception:
            counts = None
    name = str(getattr(source, 'community_name', '') or '').strip()
    comm = None
    own_session = None
    db = session
    try:
        if db is None:
            db = ctx.get_session()
            own_session = db
        cid = getattr(source, 'community_id', None)
        if cid:
            comm = db.query(Community).filter(Community.id == cid).first()
        if comm is None and name:
            comm = db.query(Community).filter(Community.name == name).first()
    except Exception:
        comm = None
    finally:
        if own_session is not None:
            try:
                own_session.close()
            except Exception:
                pass
    last_message = _last_message_for_source(source)
    change_delta = _compute_change_delta(source, counts)
    return {
        'id': source.id,
        'url': source.url,
        'community_id': source.community_id,
        'community_name': name,
        'community_exists': bool(comm),
        'mode': source.mode,
        'interval_seconds': source.interval_seconds,
        'enabled': bool(source.enabled),
        'last_status': source.last_status,
        'last_stage': source.last_stage,
        'last_error': source.last_error,
        'last_error_kind': getattr(source, 'last_error_kind', None),
        'http_status': source.http_status,
        'last_checked_at': source.last_checked_at.isoformat() if source.last_checked_at else None,
        'last_success_at': source.last_success_at.isoformat() if source.last_success_at else None,
        'last_changed_at': source.last_changed_at.isoformat() if source.last_changed_at else None,
        'last_duration_ms': source.last_duration_ms,
        'last_counts': counts,
        'previous_parsed_count': getattr(source, 'previous_parsed_count', None),
        'change_delta': change_delta,
        'last_message': last_message,
        'has_attempt_log': bool(getattr(source, 'last_attempt_log', None)),
        'last_apply_status': source.last_apply_status,
        'last_apply_detail': source.last_apply_detail,
    }


def _is_staged_clean():
    diff = ctx.diff_engine.get_file_count_diff()
    return (
        int(diff.get('staged_only', 0) or 0) == 0
        and int(diff.get('live_only', 0) or 0) == 0
        and int(diff.get('modified', 0) or 0) == 0
    )


def _do_apply(user_id='source-sync'):
    result = ctx.config_manager.apply_config('networks.conf', user_id=user_id)
    status = str(result.get('status') or 'error')
    if status == 'success':
        return 'ok', None, result
    if status == 'success_with_warning':
        detail = result.get('reload_detail') or result.get('message') or 'warning'
        return 'warning', str(detail), result
    detail = result.get('reload_detail') or result.get('message') or status
    return 'error', str(detail), result


def finalize_manual_apply_statuses(session, apply_status='ok'):
    """Clear wait-for-apply statuses after a human-initiated apply.

    A successful manual Apply publishes everything staged, so sources that
    were waiting for approval (``pending_approval``) or batching
    (``skipped_dirty``) are no longer waiting; leaving the stale status
    misleads the UI (audit finding A7). Only those two statuses are
    touched — real errors are preserved. When the apply itself returned
    ``success_with_warning`` the sources get ``warning`` instead of ``ok``
    so the reload problem stays visible.
    """
    final_status = apply_status if apply_status in ('ok', 'warning') else 'ok'
    try:
        waiting = session.query(NetworkSource).filter(
            NetworkSource.last_apply_status.in_(('pending_approval', 'skipped_dirty'))
        ).all()
        for src in waiting:
            src.last_apply_status = final_status
            src.last_apply_detail = 'Применено вручную'
            src.last_stage = None
            if final_status == 'ok':
                src.last_error = None
        session.commit()
        return len(waiting)
    except Exception:
        try:
            session.rollback()
        except Exception:
            pass
        return 0


def _target_exists(session, source):
    name = str(source.community_name or '').strip()
    if source.community_id:
        comm = session.query(Community).filter(Community.id == source.community_id).first()
        if comm is not None:
            return True
    if name:
        comm = session.query(Community).filter(Community.name == name).first()
        if comm is not None:
            return True
    return False


def sync_source(source_id, *, apply_now=True, worker_mode=False):
    """Run sync pipeline for one source. Returns a result dict."""
    started = time.monotonic()
    session = None
    sync_lock_held = False
    apply_lock_held = False
    result = {
        'ok': False,
        'source_id': source_id,
        'changed': False,
        'guard_trip': False,
        'needs_apply_retry': False,
        'apply_status': None,
        'status': 'error',
        'error_code': None,
    }
    attempt_log = []
    try:
        # Step 1: acquire SYNC_LOCK
        if not ctx.SYNC_LOCK.acquire(blocking=False):
            result['error_code'] = 'source_sync_in_progress'
            result['status'] = 'busy'
            return result
        sync_lock_held = True

        session = ctx.get_session()
        source = session.query(NetworkSource).filter(NetworkSource.id == source_id).first()
        if source is None:
            result['error_code'] = 'source_not_found'
            result['status'] = 'not_found'
            return result

        # Worker revalidation after lock acquisition.
        if worker_mode:
            if not bool(source.enabled):
                result['ok'] = True
                result['status'] = 'skipped'
                return result
            now = local_now()
            if source.last_checked_at is not None:
                due_at = source.last_checked_at + timedelta(seconds=int(source.interval_seconds or DEFAULT_INTERVAL))
                if now < due_at:
                    result['ok'] = True
                    result['status'] = 'not_due'
                    return result

        source_name = str(source.community_name or '').strip()
        mode = str(source.mode or '').strip().lower()
        force_full = bool(apply_now) or (not worker_mode)
        if not force_full:
            # worker: also force full if target missing
            force_full = not _target_exists(session, source)
        else:
            # manual always full
            force_full = True

        old_counts = None
        if source.last_counts:
            try:
                old_counts = json.loads(source.last_counts)
            except Exception:
                old_counts = None
        old_parsed = _parsed_count_from_counts(old_counts)
        previous_parsed_set = False

        _alog(attempt_log, 'start', 'info', source=source.id, community=source_name, mode=mode, worker=worker_mode, url=sanitize_url_for_log(source.url))
        _log_sync('info', f'source={source.id} community={source_name} mode={mode} state=fetching url={sanitize_url_for_log(source.url)}')

        # Step 3: fetch
        fetch = fetch_source(
            source.url,
            etag=source.etag,
            last_modified=source.last_modified,
            conditional=not force_full,
        )
        duration_ms = int(fetch.get('duration_ms') or ((time.monotonic() - started) * 1000))
        checked_at = local_now()
        source.last_checked_at = checked_at
        source.last_duration_ms = duration_ms
        if fetch.get('http_status') is not None:
            source.http_status = fetch['http_status']

        if fetch['status'] == 'error':
            error_kind = fetch.get('error_kind') or 'fetch_error'
            error_class = fetch.get('error_class') or 'Exception'
            safe_error = fetch.get('safe_error') or sanitize_error_detail(fetch.get('error') or fetch['code'])
            source.last_error_kind = error_kind
            _mark_error(source, stage=STAGE_FETCH, code=fetch['code'],
                        error=safe_error,
                        http_status=fetch.get('http_status'),
                        duration_ms=duration_ms, checked_at=checked_at, error_kind=error_kind)
            counts = _counts_dict(duration_ms=duration_ms, apply_status=source.last_apply_status)
            _set_source_counts(source, counts)
            _alog(attempt_log, 'fetch', 'error', kind=error_kind, error_class=error_class, http=fetch.get('http_status'), duration_ms=duration_ms, detail=safe_error)
            _set_attempt_log(source, attempt_log)
            session.commit()
            _log_sync('error', (
                f'source={source.id} stage=fetch code={fetch["code"]} kind={error_kind} '
                f'class={error_class} http={fetch.get("http_status")} state=error '
                f'safe="{sanitize_error_detail(safe_error)}"'
            ))
            _audit_sync(session, source, action='SYNC_SOURCE_ERROR',
                        summary=f'source={source.id} {source_name} fetch error {fetch["code"]} kind={error_kind}')
            result['error_code'] = fetch['code']
            result['error_kind'] = error_kind
            result['apply_status'] = source.last_apply_status
            return result

        # Step 4: 304 / not_modified
        if fetch['status'] == 'not_modified':
            # Only treat as unchanged when target exists.
            if _target_exists(session, source):
                # healing logic
                needs_heal = (
                    str(source.last_apply_status or '') in APPLY_RETRY_STATUSES
                    or str(source.last_stage or '') == STAGE_GENERATE
                )
                if needs_heal:
                    if not apply_now:
                        # worker: set needs_apply_retry, no apply here
                        source.last_status = 'unchanged'
                        source.last_success_at = checked_at
                        source.last_error = None
                        source.last_error_kind = None
                        source.last_stage = None
                        source.last_duration_ms = duration_ms
                        source.http_status = fetch.get('http_status') or 304
                        # do not update etag/hash? unchanged 304, keep existing
                        counts = _counts_dict(duration_ms=duration_ms, apply_status=source.last_apply_status)
                        _set_source_counts(source, counts)
                        _set_attempt_log(source, attempt_log)
                        session.commit()
                        result['ok'] = True
                        result['status'] = 'unchanged'
                        result['changed'] = False
                        result['needs_apply_retry'] = True
                        result['apply_status'] = source.last_apply_status
                        _log_sync('info', f'source={source.id} http=304 state=unchanged needs_apply_retry=1')
                        return result
                    # manual apply: regenerate + one apply attempt under APPLY_LOCK
                    ctx.APPLY_LOCK.acquire()
                    apply_lock_held = True
                    try:
                        regen = ctx._regenerate_staged(session)
                        if regen is None:
                            source.last_status = 'unchanged'
                            source.last_stage = STAGE_GENERATE
                            source.last_apply_status = 'error'
                            source.last_apply_detail = 'staged regeneration failed'
                            source.last_success_at = checked_at
                            source.last_duration_ms = duration_ms
                            counts = _counts_dict(duration_ms=duration_ms, apply_status='error')
                            _set_source_counts(source, counts)
                            _set_attempt_log(source, attempt_log)
                            session.commit()
                            result['status'] = 'error'
                            result['error_code'] = 'source_generate_failed'
                            result['apply_status'] = 'error'
                            return result
                        ctx.bump_mutation_seq()
                        apply_status, apply_detail, _apply_res = _do_apply()
                        source.last_status = 'unchanged'
                        source.last_success_at = checked_at
                        source.last_error = None
                        source.last_error_kind = None
                        source.last_duration_ms = duration_ms
                        source.last_apply_status = apply_status
                        source.last_apply_detail = apply_detail
                        if apply_status == 'ok':
                            source.last_error = None
                            source.last_stage = None
                        else:
                            source.last_stage = STAGE_APPLY
                            source.last_error = apply_detail
                        counts = _counts_dict(duration_ms=duration_ms, apply_status=apply_status)
                        _set_source_counts(source, counts)
                        _set_attempt_log(source, attempt_log)
                        session.commit()
                        result['ok'] = apply_status in ('ok', 'warning')
                        result['status'] = 'unchanged'
                        result['apply_status'] = apply_status
                        if apply_status != 'ok':
                            result['error_code'] = 'source_apply_failed'
                        _log_sync('info', f'source={source.id} http=304 state=unchanged heal_apply={apply_status} attempt=1')
                        return result
                    finally:
                        ctx.APPLY_LOCK.release()
                        apply_lock_held = False
                else:
                    source.last_status = 'unchanged'
                    source.last_success_at = checked_at
                    source.last_error = None
                    source.last_stage = None
                    source.last_duration_ms = duration_ms
                    counts = _counts_dict(duration_ms=duration_ms)
                    _apply_status_for_unchanged(source, counts, source.last_apply_status)
                    _set_source_counts(source, counts)
                    _set_attempt_log(source, attempt_log)
                    session.commit()
                    result['ok'] = True
                    result['status'] = 'unchanged'
                    result['apply_status'] = counts['apply_status']
                    _log_sync('info', f'source={source.id} http=304 state=unchanged')
                    return result
            # 304 but target missing -> must do full GET, fall through by refetching
            fetch = fetch_source(source.url, conditional=False)
            duration_ms = int(fetch.get('duration_ms') or duration_ms)
            source.last_duration_ms = duration_ms
            if fetch.get('http_status') is not None:
                source.http_status = fetch['http_status']
            if fetch['status'] == 'error':
                _mark_error(source, stage=STAGE_FETCH, code=fetch['code'],
                            error=fetch.get('error') or fetch['code'],
                            http_status=fetch.get('http_status'),
                            duration_ms=duration_ms, checked_at=checked_at)
                counts = _counts_dict(duration_ms=duration_ms, apply_status=source.last_apply_status)
                _set_source_counts(source, counts)
                _set_attempt_log(source, attempt_log)
                session.commit()
                _audit_sync(session, source, action='SYNC_SOURCE_ERROR',
                            summary=f'source={source.id} {source_name} fetch error {fetch["code"]}')
                result['error_code'] = fetch['code']
                return result
            if fetch['status'] == 'not_modified':
                # Unusual: server still 304 on full? Treat as fetch error to be safe.
                _mark_error(source, stage=STAGE_FETCH, code='source_fetch_failed',
                            error=f'Unexpected 304 for full fetch: {sanitize_url_for_log(source.url)}',
                            http_status=304, duration_ms=duration_ms, checked_at=checked_at)
                _set_source_counts(source, _counts_dict(duration_ms=duration_ms, apply_status=source.last_apply_status))
                _set_attempt_log(source, attempt_log)
                session.commit()
                result['error_code'] = 'source_fetch_failed'
                return result

        # At this point fetch['status'] == 'ok'
        text = fetch.get('text') or ''
        content_hash = fetch.get('content_hash')
        # If hash same and target exists and not force_full - treat as unchanged.
        if (not force_full) and content_hash and source.content_hash == content_hash and _target_exists(session, source):
            needs_heal = (
                str(source.last_apply_status or '') in APPLY_RETRY_STATUSES
                or str(source.last_stage or '') == STAGE_GENERATE
            )
            if needs_heal and not apply_now:
                source.last_status = 'unchanged'
                source.last_success_at = checked_at
                source.last_error = None
                source.last_stage = None
                source.last_duration_ms = duration_ms
                counts = _counts_dict(duration_ms=duration_ms, apply_status=source.last_apply_status)
                _set_source_counts(source, counts)
                _set_attempt_log(source, attempt_log)
                session.commit()
                result['ok'] = True
                result['status'] = 'unchanged'
                result['needs_apply_retry'] = True
                result['apply_status'] = source.last_apply_status
                return result
            if needs_heal and apply_now:
                ctx.APPLY_LOCK.acquire()
                apply_lock_held = True
                try:
                    regen = ctx._regenerate_staged(session)
                    if regen is None:
                        source.last_status = 'unchanged'
                        source.last_stage = STAGE_GENERATE
                        source.last_apply_status = 'error'
                        source.last_apply_detail = 'staged regeneration failed'
                        counts = _counts_dict(duration_ms=duration_ms, apply_status='error')
                        _set_source_counts(source, counts)
                        _set_attempt_log(source, attempt_log)
                        session.commit()
                        result['error_code'] = 'source_generate_failed'
                        result['apply_status'] = 'error'
                        return result
                    ctx.bump_mutation_seq()
                    apply_status, apply_detail, _ = _do_apply()
                    source.last_status = 'unchanged'
                    source.last_success_at = checked_at
                    source.last_apply_status = apply_status
                    source.last_apply_detail = apply_detail
                    source.last_error = None if apply_status == 'ok' else apply_detail
                    source.last_stage = None if apply_status == 'ok' else STAGE_APPLY
                    counts = _counts_dict(duration_ms=duration_ms, apply_status=apply_status)
                    _set_source_counts(source, counts)
                    _set_attempt_log(source, attempt_log)
                    session.commit()
                    result['ok'] = apply_status in ('ok', 'warning')
                    result['status'] = 'unchanged'
                    result['apply_status'] = apply_status
                    if apply_status != 'ok':
                        result['error_code'] = 'source_apply_failed'
                    return result
                finally:
                    ctx.APPLY_LOCK.release()
                    apply_lock_held = False
            source.last_status = 'unchanged'
            source.last_success_at = checked_at
            source.last_error = None
            source.last_stage = None
            counts = _counts_dict(duration_ms=duration_ms)
            _apply_status_for_unchanged(source, counts, source.last_apply_status)
            _set_source_counts(source, counts)
            _set_attempt_log(source, attempt_log)
            session.commit()
            result['ok'] = True
            result['status'] = 'unchanged'
            result['apply_status'] = counts['apply_status']
            return result

        # Step 5: parse
        parsed = PARSER.parse_and_map(text)
        valid_networks = parsed.get('networks') or []
        invalid_items = parsed.get('invalid') or []
        prefixes = [n['prefix'] for n in valid_networks if n.get('prefix')]
        # Deduplicate while keeping order; then sort by network_sort_key.
        seen_p = set()
        deduped = []
        for p in prefixes:
            if p in seen_p:
                continue
            seen_p.add(p)
            deduped.append(p)
        deduped.sort(key=network_sort_key)
        prefixes = deduped

        if not prefixes:
            _mark_error(source, stage=STAGE_PARSE, code='source_empty_list',
                        error=f'Нет валидных префиксов в {sanitize_url_for_log(source.url)}',
                        http_status=fetch.get('http_status'),
                        duration_ms=duration_ms, checked_at=checked_at,
                        error_kind='parse_error')
            counts = _counts_dict(parsed=len(valid_networks) + len(invalid_items),
                                  invalid=len(invalid_items),
                                  duration_ms=duration_ms,
                                  apply_status=source.last_apply_status)
            previous_parsed_set = _maybe_set_previous_parsed(source, old_parsed, counts, previous_parsed_set)
            _set_source_counts(source, counts)
            _alog(attempt_log, 'parse', 'error', kind='parse_error', parsed=counts['parsed'], invalid=counts['invalid'], detail='No valid prefixes')
            _set_attempt_log(source, attempt_log)
            session.commit()
            _log_sync('warning', f'source={source.id} parsed={len(valid_networks)+len(invalid_items)} valid=0 invalid={len(invalid_items)} state=error code=source_empty_list')
            _audit_sync(session, source, action='SYNC_SOURCE_ERROR',
                        summary=f'source={source.id} {source_name} empty list')
            result['error_code'] = 'source_empty_list'
            result['apply_status'] = source.last_apply_status
            return result

        _log_sync('info', f'source={source.id} http={fetch.get("http_status")} bytes={len(text.encode("utf-8", errors="replace"))} duration={duration_ms/1000:.2f}s state=fetched')
        if invalid_items:
            sample = ', '.join(
                f'{i.get("input")}: {i.get("reason", "")}' for i in invalid_items[:5]
            )
            more = f' (+{len(invalid_items)-5} more)' if len(invalid_items) > 5 else ''
            _log_sync('warning', f'source={source.id} invalid={len(invalid_items)} sample=[{sample}]{more}')
        _log_sync('info', f'source={source.id} parsed={len(valid_networks)+len(invalid_items)} valid={len(prefixes)} invalid={len(invalid_items)} state=parsed')

        # Step 6-9: mutate + regenerate (+ apply if apply_now)
        ctx.APPLY_LOCK.acquire()
        apply_lock_held = True
        try:
            baseline_clean = _is_staged_clean() if apply_now else None
            if not apply_now:
                # worker: caller provides cycle baseline via external logic, but
                # we still need a value. If not clean now, it's dirty. We'll be
                # conservative; worker sets its own baseline. We just report changed.
                # Use current state as a hint; worker cycle will make final decision.
                baseline_clean = None

            # One transaction for mutation.
            try:
                community, created = resolve_target_community(session, source, allow_create=True)
                if created:
                    # resolve_target_community already created; mark in counts later
                    pass
                _networks_all, by_prefix = _load_networks_by_prefix(session)
                # Blast radius before mutation: members of the current target
                # community. This is the count the new list is compared with,
                # independent of the (possibly zeroed) last-attempt counts.
                old_scope_valid = None
                if mode in (MODE_AS_IS, MODE_RECREATE) and not created and community is not None:
                    _old_cid = int(community.id)
                    old_scope_valid = sum(
                        1 for net in by_prefix.values()
                        if _old_cid in set(_as_community_ids(net.community_ids))
                    )
                if mode == MODE_RECREATE:
                    counts, community = apply_mode_recreate(session, source, community, prefixes, by_prefix)
                elif mode == MODE_AS_IS:
                    counts = apply_mode_as_is(session, community, prefixes, by_prefix)
                    counts['community_created'] = 1 if created else 0
                    counts['community_recreated'] = 0
                else:  # ADD
                    counts = apply_mode_add(session, community, prefixes, by_prefix)
                    counts['community_created'] = 1 if created else 0
                    counts['community_recreated'] = 0
                session.flush()
                _set_attempt_log(source, attempt_log)
                session.commit()
            except Exception as exc:
                try:
                    session.rollback()
                except Exception:
                    pass
                _mark_error(source, stage=STAGE_STORE, code='source_store_failed',
                            error=f'Ошибка записи БД: {exc.__class__.__name__}',
                            http_status=fetch.get('http_status'),
                            duration_ms=duration_ms, checked_at=checked_at,
                            error_kind='store_error')
                _set_source_counts(source, _counts_dict(
                    parsed=len(valid_networks) + len(invalid_items),
                    invalid=len(invalid_items),
                    duration_ms=duration_ms,
                    apply_status=source.last_apply_status,
                ))
                try:
                    _set_attempt_log(source, attempt_log)
                    session.commit()
                except Exception:
                    try:
                        session.rollback()
                    except Exception:
                        pass
                _log_sync('error', f'source={source.id} stage=store state=error message={exc.__class__.__name__}')
                _audit_sync(session, source, action='SYNC_SOURCE_ERROR',
                            summary=f'source={source.id} {source_name} store error {exc.__class__.__name__}')
                result['error_code'] = 'source_store_failed'
                result['apply_status'] = source.last_apply_status
                return result

            # Counts enrichment
            counts['parsed'] = len(valid_networks) + len(invalid_items)
            counts['invalid'] = len(invalid_items)
            counts['duration_ms'] = int((time.monotonic() - started) * 1000)
            previous_parsed_set = _maybe_set_previous_parsed(source, old_parsed, counts, previous_parsed_set)

            changed = any(counts.get(k, 0) for k in (
                'community_created', 'community_recreated',
                'added', 'attached', 'detached', 'deleted'
            ))
            _alog(attempt_log, 'parse', 'ok', parsed=counts['parsed'], invalid=counts['invalid'], changed=changed)

            # Destructive-result guard (audit finding A2): an as-is/recreate
            # sync that shrinks the stored prefix count below the configured
            # ratio waits for explicit operator approval instead of
            # auto-applying. Only meaningful for changed syncs.
            guard = _destructive_drop(mode, old_scope_valid, counts) if changed else None
            if guard is not None:
                result['guard_trip'] = True
                _alog(attempt_log, 'guard', 'warning',
                      previous=guard['previous'], new=guard['new'], ratio=guard['ratio'])

            # Step 8: regenerate staged
            regen = ctx._regenerate_staged(session)
            if regen is None:
                source.last_status = 'error'
                source.last_stage = STAGE_GENERATE
                source.last_apply_status = 'error'
                source.last_apply_detail = 'staged regeneration failed'
                source.last_error = 'Ошибка генерации staged-конфига'
                source.last_success_at = checked_at
                source.last_changed_at = checked_at if changed else source.last_changed_at
                counts['apply_status'] = 'error'
                _set_source_counts(source, counts)
                _set_attempt_log(source, attempt_log)
                session.commit()
                _log_sync('error', f'source={source.id} stage=generate state=error')
                _audit_sync(session, source, action='SYNC_SOURCE_ERROR',
                            summary=f'source={source.id} {source_name} generate failed')
                result['error_code'] = 'source_generate_failed'
                result['changed'] = changed
                result['apply_status'] = 'error'
                return result
            ctx.bump_mutation_seq()

            # Step 9: apply
            prev_apply = str(source.last_apply_status or '')
            prev_stage = str(source.last_stage or '')
            needs_heal = prev_apply in APPLY_RETRY_STATUSES or prev_stage == STAGE_GENERATE

            if apply_now:
                do_apply_now = False
                if changed and baseline_clean:
                    # A destructive drop waits for explicit operator
                    # approval instead of being auto-applied (audit A2).
                    do_apply_now = guard is None
                elif (not changed) and needs_heal:
                    do_apply_now = True
                elif changed and not baseline_clean:
                    do_apply_now = False
                else:
                    do_apply_now = False

                if guard is not None and changed:
                    # The destructive warning outranks the generic "dirty"
                    # status: the operator must see why this Apply is risky.
                    source.last_apply_status = 'pending_approval'
                    source.last_apply_detail = (
                        f'Список сократился: {guard["previous"]} → {guard["new"]} '
                        f'(< {guard["ratio"]:.0%}); проверьте diff и подтвердите Apply'
                    )
                    counts['apply_status'] = 'pending_approval'
                elif changed and not baseline_clean:
                    source.last_apply_status = 'skipped_dirty'
                    source.last_apply_detail = 'Есть неприменённые изменения; нажмите Apply'
                    counts['apply_status'] = 'skipped_dirty'
                elif do_apply_now:
                    # one attempt
                    if (not changed) and needs_heal:
                        # may need regenerate already done; do apply
                        pass
                    apply_status, apply_detail, _apply_res = _do_apply()
                    source.last_apply_status = apply_status
                    source.last_apply_detail = apply_detail
                    counts['apply_status'] = apply_status
                    if apply_status == 'ok':
                        source.last_error = None
                        source.last_stage = None
                    else:
                        source.last_stage = STAGE_APPLY
                        source.last_error = apply_detail
                        result['error_code'] = 'source_apply_failed'
                    _log_sync('info' if apply_status == 'ok' else 'warning',
                              f'source={source.id} apply={apply_status} attempt=1 state={"done" if apply_status=="ok" else "apply_error"} total={counts["duration_ms"]/1000:.2f}s')
                else:
                    # no changes, no heal needed
                    _apply_status_for_unchanged(source, counts, prev_apply)
            else:
                # worker mode, no apply: set provisional apply status
                if changed:
                    if guard is not None:
                        # Provisional; the cycle must not auto-apply this
                        # source — it waits for explicit approval (audit A2).
                        source.last_apply_status = 'pending_approval'
                        source.last_apply_detail = (
                            f'Ожидает подтверждения: сокращение списка '
                            f'{guard["previous"]} → {guard["new"]}'
                        )
                        counts['apply_status'] = 'pending_approval'
                    else:
                        # Provisional; cycle applies and writes final status.
                        source.last_apply_status = 'skipped_dirty'
                        source.last_apply_detail = 'Ожидает применения цикла синхронизации'
                        counts['apply_status'] = 'skipped_dirty'
                elif needs_heal:
                    # no DB changes but needs heal - flag for cycle
                    source.last_apply_status = prev_apply or 'error'
                    counts['apply_status'] = source.last_apply_status
                    result['needs_apply_retry'] = True
                else:
                    _apply_status_for_unchanged(source, counts, prev_apply)
            # Step 10: record status
            source.last_status = 'ok'
            source.last_error_kind = None
            source.last_stage = None if source.last_apply_status in ('ok', 'not_needed', 'skipped_dirty', 'pending', 'pending_approval') else source.last_stage
            if source.last_apply_status in ('ok', 'not_needed', 'skipped_dirty', 'pending', 'pending_approval'):
                source.last_error = None
            source.last_success_at = checked_at
            if changed:
                source.last_changed_at = checked_at
            source.last_duration_ms = counts['duration_ms']
            source.http_status = fetch.get('http_status')
            _alog(attempt_log, 'done', 'ok', changed=changed, apply_status=source.last_apply_status, parsed=counts.get('parsed'), duration_ms=counts.get('duration_ms'))

            # Update cache fields only on success commit (step 10 means commit coming)
            source.etag = fetch.get('etag') or source.etag
            source.last_modified = fetch.get('last_modified') or source.last_modified
            if content_hash:
                source.content_hash = content_hash

            _set_source_counts(source, counts)
            _set_attempt_log(source, attempt_log)
            session.commit()

            if changed:
                summary = (
                    f'source={source.id} {source_name} mode={mode} '
                    f'added={counts["added"]} attached={counts["attached"]} '
                    f'detached={counts["detached"]} deleted={counts["deleted"]} '
                    f'unchanged={counts["unchanged"]} apply={source.last_apply_status}'
                )
                if guard is not None:
                    summary += f' guard={guard["previous"]}>{guard["new"]}'
                _audit_sync(session, source, action='SYNC_SOURCE', summary=summary)
                _log_sync('info', f'source={source.id} added={counts["added"]} attached={counts["attached"]} detached={counts["detached"]} deleted={counts["deleted"]} unchanged={counts["unchanged"]} state=stored')
            else:
                _log_sync('info', f'source={source.id} state=unchanged_no_changes')

            result['ok'] = True if source.last_apply_status != 'error' else False
            result['status'] = 'ok'
            result['changed'] = changed
            result['apply_status'] = source.last_apply_status
            result['counts'] = counts
            result['source'] = source_to_dict(source, session=session)
            return result
        finally:
            if apply_lock_held:
                try:
                    ctx.APPLY_LOCK.release()
                except Exception:
                    pass
    except Exception as exc:
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
        log.error(f'[SYNC] source={source_id} unexpected {exc.__class__.__name__}: {exc}')
        result['error_code'] = 'server_error'
        result['status'] = 'error'
        return result
    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass
        if sync_lock_held:
            try:
                ctx.SYNC_LOCK.release()
            except Exception:
                pass

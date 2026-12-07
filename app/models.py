from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    inspect,
    text,
)
from sqlalchemy.orm import declarative_base
from sqlalchemy.schema import CreateTable

try:
    from .utils import local_now
    from .log import log
except ImportError:  # pragma: no cover - direct script execution
    from utils import local_now
    from log import log

Base = declarative_base()

# Temporary table name used while rebuilding bgp_peers (see
# :func:`_ensure_bgp_peer_neighbor_unique`).
BGP_PEER_MIGRATION_TABLE = 'bgp_peers__migrated'


def _has_unique_index_on(connection, table_name, column_name):
    """True when *table_name* carries a UNIQUE index over *column_name*.

    Covers both forms SQLite uses: a table-level ``UNIQUE`` clause, which shows
    up as an implicit ``sqlite_autoindex_*`` entry, and a separately created
    unique index.
    """
    for row in connection.execute(text(f"PRAGMA index_list('{table_name}')")):
        if not row[2]:
            continue
        columns = [
            entry[2]
            for entry in connection.execute(text(f"PRAGMA index_info('{row[1]}')"))
        ]
        if columns == [column_name]:
            return True
    return False


def _ensure_bgp_peer_neighbor_unique(connection):
    """Add UNIQUE(bgp_peers.neighbor) to a database created by an older release.

    ``create_all`` only creates missing tables, so upgrading an existing
    install leaves the old table definition in place. The replacement table is
    generated from the model itself, which keeps the DDL from drifting away
    from :class:`BgpPeer`.

    Duplicates are never dropped: when any are found the rebuild is skipped and
    the offending addresses are reported, leaving the application-level
    validation in charge until an operator resolves them. Runs inside the
    caller's transaction, so a failure rolls the table back untouched.
    """
    if _has_unique_index_on(connection, 'bgp_peers', 'neighbor'):
        return

    duplicates = connection.execute(text(
        'SELECT neighbor, COUNT(*) FROM bgp_peers '
        'GROUP BY neighbor HAVING COUNT(*) > 1'
    )).fetchall()
    if duplicates:
        listed = ', '.join(f'{row[0]} (x{row[1]})' for row in duplicates)
        log.error(
            '[ERROR] bgp_peers: neighbor duplicates found, UNIQUE not added: '
            f'{listed}. Resolve them and restart to add the constraint.')
        return

    metadata = MetaData()
    migrated = BgpPeer.__table__.to_metadata(metadata, name=BGP_PEER_MIGRATION_TABLE)
    connection.execute(text(f'DROP TABLE IF EXISTS {BGP_PEER_MIGRATION_TABLE}'))
    connection.execute(CreateTable(migrated))
    column_list = ', '.join(column.name for column in BgpPeer.__table__.columns)
    connection.execute(text(
        f'INSERT INTO {BGP_PEER_MIGRATION_TABLE} ({column_list}) '
        f'SELECT {column_list} FROM bgp_peers'
    ))
    connection.execute(text('DROP TABLE bgp_peers'))
    connection.execute(text(
        f'ALTER TABLE {BGP_PEER_MIGRATION_TABLE} RENAME TO bgp_peers'
    ))
    log.info(
        '[INFO] bgp_peers: UNIQUE(neighbor) added to the existing table')


def _materialise_community_values(connection):
    """Store the community value each name implies, so behaviour stops
    depending on the name's shape.

    Two steps, both export-neutral because a pair is unchanged:

    * an empty ``values`` becomes what the name implies — ``65500:102``
      stays as it is, a bare ``65500`` becomes ``65500:0``;
    * the default community keeps ``'0'`` rewritten as ``'65534:0'``, the
      same ``(65534, 0)`` pair. Without this it would read as an explicit
      value and a rename would stop updating it.

    A bare name is deliberately not copied verbatim: ``65534`` parsed as a
    bare number means ``(65534, 65534)``, not the default community.
    """
    try:
        from .validators import derive_community_values, validate_community_ref
    except ImportError:  # pragma: no cover - direct script execution
        from validators import derive_community_values, validate_community_ref

    rows = connection.execute(text(
        'SELECT id, name, "values" FROM communities'
    )).fetchall()

    changed = 0
    for community_id, name, values in rows:
        current = (values or '').strip()
        name_text = (name or '').strip()

        if not current:
            derived = derive_community_values(name_text)
            if derived is None:
                continue                      # a label, needs an explicit value
            _, error, _ = validate_community_ref(derived)
            if error:
                continue
            connection.execute(
                text('UPDATE communities SET "values" = :values WHERE id = :id'),
                {'values': derived, 'id': community_id},
            )
            changed += 1
            log.info(f'[INFO] communities: id={community_id} '
                  f'values <- name ({derived})')
        elif name_text == '65534' and current == '0':
            # Same pair, spelled the way a rename can recognise.
            connection.execute(
                text('UPDATE communities SET "values" = :values WHERE id = :id'),
                {'values': '65534:0', 'id': community_id},
            )
            changed += 1
            log.info(f'[INFO] communities: id={community_id} '
                  f'values 0 -> 65534:0')

    return changed


def ensure_schema(engine):
    """Create missing tables and add the manager's enabled columns."""
    Base.metadata.create_all(bind=engine)
    with engine.begin() as connection:
        inspector = inspect(connection)
        for table in ('networks', 'communities'):
            columns = {column['name'] for column in inspector.get_columns(table)}
            if 'enabled' not in columns:
                connection.execute(text(
                    f'ALTER TABLE {table} ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT 1'
                ))
        # Per-peer export scope. Additive, so an ALTER is enough and the
        # existing rows keep exporting as before — which is the ASN-scoped
        # default.
        peer_columns = {column['name'] for column in inspector.get_columns('bgp_peers')}
        if 'export_all' not in peer_columns:
            connection.execute(text(
                'ALTER TABLE bgp_peers ADD COLUMN export_all BOOLEAN NOT NULL DEFAULT 0'
            ))
            log.info('[INFO] bgp_peers: export_all added')

        # Online source observability fields (additive).
        try:
            ns_columns = {column['name'] for column in inspector.get_columns('network_sources')}
        except Exception:
            ns_columns = set()
        if ns_columns:
            for col_name, col_sql in (
                ('previous_parsed_count', 'ALTER TABLE network_sources ADD COLUMN previous_parsed_count INTEGER'),
                ('last_attempt_log', 'ALTER TABLE network_sources ADD COLUMN last_attempt_log TEXT'),
                ('last_error_kind', 'ALTER TABLE network_sources ADD COLUMN last_error_kind VARCHAR(40)'),
            ):
                if col_name not in ns_columns:
                    connection.execute(text(col_sql))
                    log.info(f'[INFO] network_sources: {col_name} added')

        try:
            _ensure_bgp_peer_neighbor_unique(connection)
        except Exception as exc:
            log.error(
                f'[ERROR] bgp_peers UNIQUE(neighbor) migration failed: '
                f'{type(exc).__name__}: {exc}')
            raise
        # Indexes on hot columns (additive; idempotent).
        for stmt in (
            'CREATE INDEX IF NOT EXISTS ix_networks_prefix ON networks(prefix)',
            'CREATE INDEX IF NOT EXISTS ix_networks_status ON networks(status)',
            'CREATE INDEX IF NOT EXISTS ix_communities_name ON communities(name)',
            'CREATE INDEX IF NOT EXISTS ix_audit_log_timestamp ON audit_log(timestamp)',
        ):
            connection.execute(text(stmt))

        try:
            _materialise_community_values(connection)
        except Exception as exc:
            log.error(
                f'[ERROR] communities values migration failed: '
                f'{type(exc).__name__}: {exc}')
            raise


class Network(Base):
    __tablename__ = 'networks'

    id = Column(Integer, primary_key=True)
    prefix = Column(String(255), nullable=False, index=True)
    description = Column(Text)
    status = Column(String(50), index=True)
    community_ids = Column(Text)  # Stored as comma-separated string or JSON
    enabled = Column(Boolean, nullable=False, default=True, server_default=text('1'))


class Community(Base):
    __tablename__ = 'communities'

    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False, index=True)
    values = Column(Text)
    description = Column(Text)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text('1'))


class AuditLog(Base):
    __tablename__ = 'audit_log'

    id = Column(Integer, primary_key=True)
    action = Column(String(100))
    timestamp = Column(DateTime, default=local_now, index=True)
    user_id = Column(String(50))
    diff_summary = Column(Text)


class NetworkSource(Base):
    __tablename__ = 'network_sources'
    __table_args__ = (
        UniqueConstraint('url', 'community_name', name='uq_network_sources_url_name'),
        Index('ix_network_sources_due', 'enabled', 'last_checked_at'),
        Index('ix_network_sources_community', 'community_id'),
        Index('ix_network_sources_name', 'community_name'),
    )

    id = Column(Integer, primary_key=True)
    url = Column(Text, nullable=False)
    community_name = Column(String(64), nullable=False)
    community_id = Column(Integer, nullable=True)
    community_values = Column(Text)
    community_description = Column(Text)
    community_enabled = Column(Boolean, nullable=False, default=True, server_default=text('1'))
    mode = Column(String(20), nullable=False)
    interval_seconds = Column(Integer, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text('1'))
    last_status = Column(String(20))
    last_stage = Column(String(20))
    last_error = Column(Text)
    http_status = Column(Integer)
    last_checked_at = Column(DateTime)
    last_success_at = Column(DateTime)
    last_changed_at = Column(DateTime)
    last_duration_ms = Column(Integer)
    etag = Column(String(255))
    last_modified = Column(String(255))
    content_hash = Column(String(64))
    last_counts = Column(Text)
    previous_parsed_count = Column(Integer)
    last_attempt_log = Column(Text)
    last_error_kind = Column(String(40))
    last_apply_status = Column(String(20))
    last_apply_detail = Column(Text)


class BgpPeer(Base):
    __tablename__ = 'bgp_peers'

    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False, unique=True)  # BIRD protocol instance name
    local_as = Column(String(20), nullable=False, default='65500')
    # One peer per address: BIRD hands an incoming session to the first
    # matching protocol. Several sessions to one MikroTik are possible, but
    # each needs its own address there, so ``neighbor`` stays unique.
    neighbor = Column(String(45), nullable=False, unique=True)
    neighbor_as = Column(String(20), nullable=False)
    status = Column(String(50), default='active')
    # Opt out of ASN-scoped export. By default a peer is only sent the prefixes
    # whose community ASN equals its own local AS, so one MikroTik holding
    # several ASes gets a different prefix set over each session.
    export_all = Column(Boolean, nullable=False, default=False)

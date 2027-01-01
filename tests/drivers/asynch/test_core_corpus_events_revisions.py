from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import (
    Column,
    MetaData,
    and_,
    bindparam,
    case,
    cast,
    exc,
    func,
    literal,
    not_,
    or_,
    tuple_,
    union_all,
)

from clickhouse_sqlalchemy import (
    Lambda,
    Table,
    engines,
    external_table,
    in_external,
    interval,
    delete,
    insert,
    select,
    update,
    tuple_element,
    types as ch_types,
)
from tests.drivers.asynch._core_query_helpers import (
    _drop,
    _engine,
    _require_datediff_millisecond,
    _table_name,
    _uuid,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


async def _has_setting(conn, name: str) -> bool:
    settings_tbl = Table(
        'settings',
        MetaData(),
        Column('name', ch_types.String),
        schema='system',
    )
    stmt = (
        select(func.count())
        .select_from(settings_tbl)
        .where(settings_tbl.c.name == name)
    )
    return (await conn.execute(stmt)).scalar() > 0


async def _has_function(conn, name: str) -> bool:
    functions_tbl = Table(
        'functions',
        MetaData(),
        Column('name', ch_types.String),
        schema='system',
    )
    stmt = (
        select(func.count())
        .select_from(functions_tbl)
        .where(func.lower(functions_tbl.c.name) == name.lower())
    )
    return (await conn.execute(stmt)).scalar() > 0


def _make_revisions_table(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('table_id', ch_types.UInt64),
        Column('app_id', ch_types.String),
        Column('instance_id', ch_types.UUID),
        Column('manifest', ch_types.String),
        Column('manifest_hash', ch_types.String),
        Column('spec_hash', ch_types.Nullable(ch_types.String)),
        Column('init_script_hash', ch_types.Nullable(ch_types.String)),
        Column('encrypted_env', ch_types.Nullable(ch_types.String)),
        Column('user_config', ch_types.Nullable(ch_types.String)),
        Column('created_at', ch_types.DateTime),
        Column('trace_id', ch_types.Nullable(ch_types.String)),
        Column('operation_type', ch_types.String),
        Column('triggered_by', ch_types.Nullable(ch_types.Int32)),
        Column('service_account_id', ch_types.Nullable(ch_types.Int32)),
        Column('source_repo', ch_types.Nullable(ch_types.String)),
        Column('source_commit', ch_types.Nullable(ch_types.String)),
        Column('source_ref', ch_types.Nullable(ch_types.String)),
        Column('source_actor', ch_types.Nullable(ch_types.String)),
        Column('source_workflow', ch_types.Nullable(ch_types.String)),
        Column('source_run_id', ch_types.Nullable(ch_types.String)),
        Column('source_event', ch_types.Nullable(ch_types.String)),
        engines.MergeTree(order_by=('app_id', 'created_at', 'snowflake_id')),
    )


def _make_events_table(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('message_id', ch_types.String),
        Column('event_type', ch_types.String),
        Column('instance_id', ch_types.String),
        Column('timestamp', ch_types.DateTime64(precision=3)),
        Column('project_id', ch_types.UInt64),
        Column('team_id', ch_types.UInt64),
        Column('user_id', ch_types.Nullable(ch_types.UInt64)),
        Column('instance_name', ch_types.String),
        Column('state', ch_types.String),
        Column('instance_type', ch_types.String),
        Column('old_instance_type', ch_types.String),
        Column('new_instance_type', ch_types.String),
        Column(
            'tags',
            ch_types.Nested(
                Column('key', ch_types.String),
                Column('value', ch_types.String),
            ),
        ),
        Column('launch_time', ch_types.DateTime64(precision=3)),
        Column('placement', ch_types.String),
        Column('priority', ch_types.UInt8),
        Column('correlation_id', ch_types.String),
        Column('operation_type', ch_types.String),
        Column('target_state', ch_types.String),
        Column('operation_payload', ch_types.String),
        Column('triggered_by', ch_types.UInt64),
        Column('manifest_hash', ch_types.String),
        Column('duration_seconds', ch_types.Nullable(ch_types.Int64)),
        engines.MergeTree(order_by=('timestamp', 'instance_id', 'message_id')),
    )


def _event_row(
    *,
    snowflake_id: int,
    message_id: str,
    event_type: str,
    instance_id: str,
    timestamp: datetime,
    team_id: int = 10,
    project_id: int = 20,
    user_id: int | None = 1,
    instance_name: str = 'node-a',
    state: str = 'running',
    instance_type: str = 'small',
    old_instance_type: str = '',
    new_instance_type: str = '',
    tags_key: list[str] | None = None,
    tags_value: list[str] | None = None,
    correlation_id: str = 'corr-1',
    operation_type: str = 'update',
    target_state: str = 'running',
    operation_payload: str = '{}',
    triggered_by: int = 1,
    manifest_hash: str = 'hash-1',
    duration_seconds: int | None = 0,
) -> dict:
    return {
        'snowflake_id': snowflake_id,
        'message_id': message_id,
        'event_type': event_type,
        'instance_id': instance_id,
        'timestamp': timestamp,
        'project_id': project_id,
        'team_id': team_id,
        'user_id': user_id,
        'instance_name': instance_name,
        'state': state,
        'instance_type': instance_type,
        'old_instance_type': old_instance_type,
        'new_instance_type': new_instance_type,
        'tags': {
            'key': tags_key if tags_key is not None else [],
            'value': tags_value if tags_value is not None else [],
        },
        'launch_time': timestamp,
        'placement': 'zone-a',
        'priority': 1,
        'correlation_id': correlation_id,
        'operation_type': operation_type,
        'target_state': target_state,
        'operation_payload': operation_payload,
        'triggered_by': triggered_by,
        'manifest_hash': manifest_hash,
        'duration_seconds': duration_seconds,
    }


def _revision_row(
    *,
    snowflake_id: int,
    table_id: int,
    app_id: str,
    instance_id: str,
    manifest: str,
    manifest_hash: str,
    created_at: datetime,
    spec_hash: str | None = None,
    init_script_hash: str | None = None,
    encrypted_env: str | None = None,
    operation_type: str = 'create',
    trace_id: str | None = 'trace-1',
    triggered_by: int | None = 1,
) -> dict:
    return {
        'snowflake_id': snowflake_id,
        'table_id': table_id,
        'app_id': app_id,
        'instance_id': instance_id,
        'manifest': manifest,
        'manifest_hash': manifest_hash,
        'spec_hash': spec_hash,
        'init_script_hash': init_script_hash,
        'encrypted_env': encrypted_env,
        'user_config': '{}',
        'created_at': created_at,
        'trace_id': trace_id,
        'operation_type': operation_type,
        'triggered_by': triggered_by,
        'service_account_id': None,
        'source_repo': 'org/repo',
        'source_commit': 'deadbeef',
        'source_ref': 'refs/heads/main',
        'source_actor': 'bot',
        'source_workflow': 'deploy.yml',
        'source_run_id': '12345',
        'source_event': 'push',
    }


@pytest.mark.asyncio
async def test_corpus_revisions_content_search_and_backfill():
    """Covers admin content search, workspace handlers, and backfill."""
    tname = _table_name('rev_search')
    meta = MetaData()
    rev = _make_revisions_table(tname, meta)
    now = _utc_now()
    uid1, uid2 = _uuid(1), _uuid(2)
    zero_uuid = '00000000-0000-0000-0000-000000000000'
    manifest_1 = (
        '{"compose_spec":"services: web","init_script":"echo hi\\n"}'
    )
    manifest_2 = '{"compose_spec":"services: db","init_script":""}'

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(rev),
                [
                    _revision_row(
                        snowflake_id=1,
                        table_id=101,
                        app_id='app-1',
                        instance_id=uid1,
                        manifest=manifest_1,
                        manifest_hash='h1',
                        created_at=now - timedelta(minutes=10),
                    ),
                    _revision_row(
                        snowflake_id=2,
                        table_id=101,
                        app_id='app-1',
                        instance_id=uid1,
                        manifest=manifest_1,
                        manifest_hash='h2',
                        created_at=now - timedelta(minutes=5),
                    ),
                    _revision_row(
                        snowflake_id=3,
                        table_id=102,
                        app_id='app-2',
                        instance_id=uid2,
                        manifest=manifest_2,
                        manifest_hash='h3',
                        created_at=now - timedelta(minutes=2),
                        spec_hash='preset-hash',
                    ),
                    _revision_row(
                        snowflake_id=4,
                        table_id=103,
                        app_id='app-0',
                        instance_id=zero_uuid,
                        manifest=manifest_1,
                        manifest_hash='h0',
                        created_at=now,
                    ),
                ],
            )

        async with engine.connect() as conn:
            # admin content search with JSONExtractString ILIKE groups
            compose_match = func.JSONExtractString(
                rev.c.manifest, 'compose_spec'
            ).ilike(bindparam('c0'))
            init_match = func.JSONExtractString(
                rev.c.manifest, 'init_script'
            ).ilike(bindparam('p0'))
            search_stmt = (
                select(func.toString(rev.c.instance_id))
                .distinct()
                .where(
                    rev.c.instance_id != func.toUUID(zero_uuid),
                    and_(compose_match, init_match),
                )
            )
            found = (
                await conn.execute(
                    search_stmt, {'c0': '%web%', 'p0': '%echo%'}
                )
            ).scalars().all()
            assert found == [uid1]

            # workspace handlers: latest created_at per instance_id
            latest_stmt = (
                select(
                    rev.c.instance_id,
                    func.max(rev.c.created_at).label('latest'),
                )
                .where(in_external(rev.c.instance_id, [uid1, uid2]))
                .group_by(rev.c.instance_id)
            )
            latest_rows = {
                str(r[0]): r[1]
                for r in (await conn.execute(latest_stmt)).all()
            }
            assert latest_rows[uid1] == now - timedelta(minutes=5)
            assert latest_rows[uid2] == now - timedelta(minutes=2)

            # backfill_pg lookup
            one_manifest = (
                await conn.execute(
                    select(rev.c.manifest)
                    .where(
                        rev.c.app_id == bindparam('app_id'),
                        rev.c.manifest_hash == bindparam('manifest_hash'),
                    )
                    .order_by(rev.c.created_at.desc())
                    .limit(1),
                    {'app_id': 'app-1', 'manifest_hash': 'h2'},
                )
            ).scalar()
            assert one_manifest == manifest_1

            # backfill_ch ALTER TABLE UPDATE with SHA256 expressions
            spec_str = func.JSONExtractString(rev.c.manifest, 'compose_spec')
            init_str = func.JSONExtractString(rev.c.manifest, 'init_script')
            mut_stmt = (
                update(rev)
                .where(rev.c.spec_hash.is_(None))
                .values(
                    spec_hash=func.if_(
                        spec_str != '',
                        func.lower(func.hex(func.SHA256(spec_str))),
                        None,
                    ),
                    init_script_hash=func.if_(
                        init_str != '',
                        func.lower(func.hex(func.SHA256(init_str))),
                        None,
                    ),
                )
            )
            await conn.execute(
                mut_stmt,
                execution_options={'settings': {'mutations_sync': 1}},
            )
            updated = (
                await conn.execute(
                    select(rev.c.spec_hash, rev.c.init_script_hash)
                    .where(rev.c.snowflake_id == 1)
                )
            ).one()
            assert updated[0] is not None and len(updated[0]) == 64
            assert updated[1] is not None and len(updated[1]) == 64
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_revisions_repository_full():
    """Covers all 16 query methods in revision_repository.py."""
    import hashlib

    rev_name = _table_name('rev_repo')
    ev_name = _table_name('rev_events')
    meta = MetaData()
    rev = _make_revisions_table(rev_name, meta)
    ev = _make_events_table(ev_name, meta)
    now = _utc_now()
    uid1, uid2 = _uuid(11), _uuid(12)
    tx_hex = 'ab' * 32
    script_no_nl = 'echo hello'
    script_canonical_hash = hashlib.sha256(
        (script_no_nl + '\n').encode()
    ).hexdigest()
    spec_hash_val = hashlib.sha256(b'compose-body').hexdigest()
    manifest_fs = (
        '{"storage_fs":"ext4","init_script":"echo hello"}'
    )
    manifest_plain = '{"storage_fs":"zfs"}'

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(rev),
                [
                    _revision_row(
                        snowflake_id=10,
                        table_id=1,
                        app_id='app-a',
                        instance_id=uid1,
                        manifest=manifest_fs,
                        manifest_hash='0xAABB',
                        spec_hash=spec_hash_val,
                        init_script_hash='non-canonical',
                        encrypted_env='deadbeef',
                        created_at=now - timedelta(minutes=20),
                        operation_type='create',
                        trace_id='trace-mig',
                    ),
                    _revision_row(
                        snowflake_id=11,
                        table_id=1,
                        app_id='app-a',
                        instance_id=uid1,
                        manifest=manifest_plain,
                        manifest_hash='aabb',
                        encrypted_env='',
                        created_at=now - timedelta(minutes=10),
                        operation_type='migration_maintenance',
                        trace_id='trace-mig',
                    ),
                    _revision_row(
                        snowflake_id=12,
                        table_id=2,
                        app_id='app-a',
                        instance_id=uid2,
                        manifest=manifest_plain,
                        manifest_hash='ccdd',
                        encrypted_env='cafe01',
                        created_at=now - timedelta(minutes=5),
                        operation_type='update',
                        trace_id='trace-upd',
                    ),
                ],
            )
            await conn.execute(
                insert(ev),
                [
                    _event_row(
                        snowflake_id=1,
                        message_id='reg-1',
                        event_type='manifest.registered',
                        instance_id=uid1,
                        timestamp=now - timedelta(minutes=8),
                        operation_payload=(
                            '{"app_id":"app-a",'
                            '"manifest_hash":"0xAABB",'
                            f'"transaction_hash":"0x{tx_hex}",'
                            '"chain_id":1}'
                        ),
                    ),
                    _event_row(
                        snowflake_id=2,
                        message_id='env-1',
                        event_type='instance.env_update.applied',
                        instance_id=uid1,
                        timestamp=now - timedelta(minutes=4),
                        operation_payload='{"env_sha256":"abc123"}',
                    ),
                ],
            )

        async with engine.connect() as conn:
            # has_app_revision
            exists = (
                await conn.execute(
                    select(literal(1))
                    .select_from(rev)
                    .where(
                        rev.c.app_id == 'app-a',
                        rev.c.manifest_hash == 'aabb',
                    )
                    .limit(1)
                )
            ).first()
            assert exists is not None

            # get_configured_storage_filesystems (multi-col in_external)
            fs_stmt = (
                select(
                    rev.c.app_id,
                    rev.c.manifest_hash,
                    func.argMax(
                        func.if_(
                            func.isValidJSON(rev.c.manifest),
                            func.JSONExtractString(
                                rev.c.manifest, 'storage_fs'
                            ),
                            '',
                        ),
                        tuple_(rev.c.created_at, rev.c.snowflake_id),
                    ).label('storage_fs'),
                )
                .where(
                    in_external(
                        tuple_(rev.c.app_id, rev.c.manifest_hash),
                        [('app-a', 'aabb'), ('app-a', 'ccdd')],
                    )
                )
                .group_by(rev.c.app_id, rev.c.manifest_hash)
            )
            fs_map = {
                (r[0], r[1]): r[2] for r in (await conn.execute(fs_stmt)).all()
            }
            assert fs_map == {
                ('app-a', 'aabb'): 'zfs',
                ('app-a', 'ccdd'): 'zfs',
            }

            # get_revisions (count + paginated)
            total = (
                await conn.execute(
                    select(func.count())
                    .select_from(rev)
                    .where(rev.c.app_id == 'app-a')
                )
            ).scalar()
            assert total == 3
            page_rows = (
                await conn.execute(
                    select(
                        rev.c.snowflake_id,
                        rev.c.app_id,
                        rev.c.instance_id,
                        rev.c.manifest_hash,
                        rev.c.created_at,
                        rev.c.trace_id,
                        rev.c.operation_type,
                        rev.c.triggered_by,
                        rev.c.source_repo,
                        rev.c.source_commit,
                        rev.c.source_ref,
                        rev.c.source_actor,
                        rev.c.source_workflow,
                        rev.c.source_run_id,
                        rev.c.source_event,
                        rev.c.service_account_id,
                    )
                    .where(rev.c.app_id == 'app-a')
                    .order_by(rev.c.created_at.desc())
                    .limit(2)
                    .offset(0)
                )
            ).all()
            assert [r[0] for r in page_rows] == [12, 11]

            # get_newest_revisions_by_compose_hash
            norm_hash = func.replaceRegexpOne(
                func.lowerUTF8(rev.c.manifest_hash), '^0x', ''
            ).label('normalized_hash')
            newest_rows = (
                await conn.execute(
                    select(
                        norm_hash,
                        func.argMax(
                            rev.c.snowflake_id,
                            tuple_(rev.c.created_at, rev.c.snowflake_id),
                        ),
                        func.argMax(
                            rev.c.operation_type,
                            tuple_(rev.c.created_at, rev.c.snowflake_id),
                        ),
                        func.max(rev.c.created_at),
                    )
                    .where(
                        rev.c.app_id == 'app-a',
                        in_external(
                            func.replaceRegexpOne(
                                func.lowerUTF8(rev.c.manifest_hash),
                                '^0x',
                                '',
                            ),
                            ['aabb'],
                        ),
                    )
                    .group_by(norm_hash)
                )
            ).all()
            assert len(newest_rows) == 1
            assert newest_rows[0][1] == 11

            # get_compose_hash_usage
            usage_rows = (
                await conn.execute(
                    select(
                        rev.c.table_id,
                        rev.c.manifest_hash,
                        rev.c.operation_type,
                    )
                    .where(
                        rev.c.app_id == 'app-a',
                        in_external(rev.c.table_id, [1, 2]),
                    )
                    .order_by(
                        rev.c.table_id,
                        rev.c.created_at.desc(),
                        rev.c.snowflake_id.desc(),
                    )
                )
            ).all()
            assert len(usage_rows) == 3

            # list_registration_events (LIMIT 1 BY)
            ev_hash = func.replaceRegexpOne(
                func.lower(
                    func.JSONExtractString(
                        ev.c.operation_payload, 'manifest_hash'
                    )
                ),
                '^0x',
                '',
            )
            ev_tx = func.replaceRegexpOne(
                func.lower(
                    func.JSONExtractString(
                        ev.c.operation_payload, 'transaction_hash'
                    )
                ),
                '^0x',
                '',
            )
            ev_chain = func.JSONExtractUInt(
                ev.c.operation_payload, 'chain_id'
            )
            first_rec = func.min(ev.c.timestamp).label('first_recorded_at')
            reg_rows = (
                await conn.execute(
                    select(
                        ev_hash.label('evidence_hash'),
                        ev_tx.label('evidence_tx'),
                        ev_chain.label('evidence_chain_id'),
                        first_rec,
                    )
                    .where(
                        ev.c.event_type == 'manifest.registered',
                        ev.c.team_id == 10,
                        in_external(ev.c.instance_id, [uid1, uid2]),
                        func.JSONExtractString(
                            ev.c.operation_payload, 'app_id'
                        )
                        == 'app-a',
                        ev_hash != '',
                    )
                    .group_by(
                        ev_hash.label('evidence_hash'),
                        ev_tx.label('evidence_tx'),
                        ev_chain.label('evidence_chain_id'),
                    )
                    .order_by(ev_hash, first_rec.desc())
                    .limit_by([ev_hash], 1)
                )
            ).all()
            assert len(reg_rows) == 1
            assert reg_rows[0][0] == 'aabb'
            assert reg_rows[0][1] == tx_hex
            assert reg_rows[0][2] == 1

            # list_registration_transactions (match regex)
            tx_rows = (
                await conn.execute(
                    select(ev_tx.label('tx_hash'))
                    .where(
                        ev.c.event_type == 'manifest.registered',
                        ev.c.team_id == 10,
                        in_external(ev.c.instance_id, [uid1]),
                        func.JSONExtractString(
                            ev.c.operation_payload, 'app_id'
                        )
                        == 'app-a',
                        ev_chain == 1,
                        ev_hash == 'aabb',
                        func.match(ev_tx, '^[0-9a-f]{64}$'),
                    )
                    .group_by(ev_tx.label('tx_hash'))
                    .order_by(
                        func.max(ev.c.timestamp).desc(),
                        func.max(ev.c.snowflake_id).desc(),
                    )
                    .limit(5)
                )
            ).scalars().all()
            assert tx_rows == [tx_hex]

            # get_compose_hash_history
            hist = (
                await conn.execute(
                    select(rev.c.manifest_hash, rev.c.created_at)
                    .where(rev.c.app_id == 'app-a')
                    .order_by(
                        rev.c.created_at.asc(), rev.c.snowflake_id.asc()
                    )
                    .limit(10)
                    .offset(0)
                )
            ).all()
            assert [r[0] for r in hist] == ['0xAABB', 'aabb', 'ccdd']

            # get_latest_raw_compose
            latest_raw = (
                await conn.execute(
                    select(rev.c.manifest)
                    .where(rev.c.instance_id == uid1)
                    .order_by(
                        rev.c.created_at.desc(), rev.c.snowflake_id.desc()
                    )
                    .limit(1)
                )
            ).scalar()
            assert latest_raw == manifest_plain

            # get_migration_revision
            mig = (
                await conn.execute(
                    select(
                        rev.c.app_id,
                        rev.c.instance_id,
                        rev.c.manifest_hash,
                        rev.c.manifest,
                    )
                    .where(
                        rev.c.table_id == 1,
                        rev.c.trace_id == 'trace-mig',
                        rev.c.operation_type == 'migration_maintenance',
                    )
                    .order_by(
                        rev.c.created_at.desc(), rev.c.snowflake_id.desc()
                    )
                    .limit(1)
                )
            ).one()
            assert mig[2] == 'aabb'

            # get_current_revision_compose
            cur = (
                await conn.execute(
                    select(
                        rev.c.app_id,
                        rev.c.instance_id,
                        rev.c.manifest_hash,
                        rev.c.manifest,
                    )
                    .where(
                        rev.c.app_id == 'app-a',
                        rev.c.instance_id == uid1,
                        rev.c.manifest_hash == 'aabb',
                    )
                    .order_by(
                        rev.c.created_at.desc(), rev.c.snowflake_id.desc()
                    )
                    .limit(1)
                )
            ).one()
            assert cur[3] == manifest_plain

            # get_current_revision_files (3-col in_external)
            files = (
                await conn.execute(
                    select(
                        rev.c.app_id,
                        rev.c.instance_id,
                        rev.c.manifest_hash,
                        func.argMax(
                            rev.c.manifest,
                            tuple_(rev.c.created_at, rev.c.snowflake_id),
                        ),
                    )
                    .where(
                        in_external(
                            tuple_(
                                rev.c.app_id,
                                rev.c.instance_id,
                                rev.c.manifest_hash,
                            ),
                            [
                                ('app-a', uid1, 'aabb'),
                                ('app-a', uid2, 'ccdd'),
                            ],
                        )
                    )
                    .group_by(
                        rev.c.app_id,
                        rev.c.instance_id,
                        rev.c.manifest_hash,
                    )
                )
            ).all()
            assert len(files) == 2

            # get_revision_compose_file + get_revision_detail fallback env
            fallback_env = (
                await conn.execute(
                    select(rev.c.encrypted_env)
                    .where(
                        rev.c.app_id == 'app-a',
                        rev.c.instance_id == uid1,
                        rev.c.manifest_hash == '0xAABB',
                        rev.c.encrypted_env.isnot(None),
                        rev.c.encrypted_env != '',
                    )
                    .order_by(
                        rev.c.created_at.desc(), rev.c.snowflake_id.desc()
                    )
                    .limit(1)
                )
            ).scalar()
            assert fallback_env == 'deadbeef'

            # get_revisions_by_content_hash fast path
            fast_rows = (
                await conn.execute(
                    select(
                        rev.c.snowflake_id,
                        (rev.c.manifest_hash == spec_hash_val).label(
                            'match_manifest'
                        ),
                        (rev.c.spec_hash == spec_hash_val).label(
                            'match_spec'
                        ),
                        (rev.c.init_script_hash == spec_hash_val).label(
                            'match_init'
                        ),
                    )
                    .where(
                        or_(
                            rev.c.manifest_hash == spec_hash_val,
                            rev.c.spec_hash == spec_hash_val,
                            rev.c.init_script_hash == spec_hash_val,
                        )
                    )
                    .order_by(rev.c.created_at.desc())
                    .limit(20)
                )
            ).all()
            assert len(fast_rows) == 1
            assert fast_rows[0][0] == 10
            assert fast_rows[0][2] == 1

            # get_revisions_by_content_hash fallback canonical SHA256
            inner_sub = (
                select(
                    rev.c.snowflake_id,
                    rev.c.created_at,
                    func.JSONExtractString(
                        rev.c.manifest, 'init_script'
                    ).label('init_script'),
                )
                .where(
                    rev.c.init_script_hash != script_canonical_hash,
                    func.position(rev.c.manifest, 'init_script') > 0,
                )
                .subquery('inner_rev')
            )
            canonical_expr = func.lower(
                func.hex(
                    func.SHA256(
                        func.if_(
                            func.endsWith(inner_sub.c.init_script, '\n'),
                            inner_sub.c.init_script,
                            func.concat(inner_sub.c.init_script, '\n'),
                        )
                    )
                )
            )
            fb_rows = (
                await conn.execute(
                    select(inner_sub.c.snowflake_id)
                    .where(
                        func.length(inner_sub.c.init_script) > 0,
                        canonical_expr == script_canonical_hash,
                    )
                    .order_by(inner_sub.c.created_at.desc())
                    .limit(20)
                )
            ).scalars().all()
            assert fb_rows == [10]

            # get_revision_detail_by_id + prev_query
            row11 = (
                await conn.execute(
                    select(rev.c.snowflake_id, rev.c.created_at,
                           rev.c.instance_id)
                    .where(
                        rev.c.app_id == 'app-a',
                        rev.c.snowflake_id == 11,
                    )
                    .order_by(rev.c.created_at.desc())
                    .limit(1)
                )
            ).one()
            prev_id = (
                await conn.execute(
                    select(rev.c.snowflake_id)
                    .where(
                        rev.c.app_id == 'app-a',
                        or_(
                            rev.c.created_at < row11[1],
                            and_(
                                rev.c.created_at == row11[1],
                                rev.c.snowflake_id < row11[0],
                            ),
                        ),
                    )
                    .order_by(
                        (rev.c.instance_id == str(row11[2])).desc(),
                        rev.c.created_at.desc(),
                        rev.c.snowflake_id.desc(),
                    )
                    .limit(1)
                )
            ).scalar()
            assert prev_id == 10

            # get_latest_applied_env_allowed_keys receipt lookup
            receipts = (
                await conn.execute(
                    select(ev.c.correlation_id, ev.c.operation_payload)
                    .where(
                        ev.c.instance_id == uid1,
                        ev.c.event_type == 'instance.env_update.applied',
                        ev.c.correlation_id != '',
                        ev.c.operation_payload != '',
                    )
                )
            ).all()
            assert len(receipts) == 1

            # get_latest_applied_env_sha256
            env_sha = (
                await conn.execute(
                    select(
                        func.JSONExtractString(
                            ev.c.operation_payload, 'env_sha256'
                        )
                    )
                    .where(
                        ev.c.instance_id == uid1,
                        ev.c.event_type == 'instance.env_update.applied',
                    )
                    .order_by(ev.c.timestamp.desc(), ev.c.snowflake_id.desc())
                    .limit(1)
                )
            ).scalar()
            assert env_sha == 'abc123'

            # get_latest_encrypted_env
            latest_env = (
                await conn.execute(
                    select(rev.c.encrypted_env)
                    .where(
                        rev.c.app_id == 'app-a',
                        rev.c.encrypted_env.isnot(None),
                        rev.c.encrypted_env != '',
                    )
                    .order_by(
                        rev.c.created_at.desc(), rev.c.snowflake_id.desc()
                    )
                    .limit(1)
                )
            ).scalar()
            assert latest_env == 'cafe01'
    finally:
        await _drop(engine, rev_name)
        await _drop(engine, ev_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_revisions_insert_with_snowflake():
    """Covers app_revisions.py single-row INSERT with generateSnowflakeID."""
    tname = _table_name('rev_ins')
    meta = MetaData()
    rev = _make_revisions_table(tname, meta)
    now = _utc_now()
    uid1 = _uuid(21)

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            if not await _has_function(conn, 'generateSnowflakeID'):
                pytest.skip('generateSnowflakeID() unavailable on server')

            row = _revision_row(
                snowflake_id=0,
                table_id=501,
                app_id='app-ins',
                instance_id=uid1,
                manifest='{"k":"v"}',
                manifest_hash='hash-ins',
                created_at=now,
            )
            row['snowflake_id'] = func.generateSnowflakeID()
            await conn.execute(insert(rev).values(**row))

        async with engine.connect() as conn:
            sid = (
                await conn.execute(
                    select(rev.c.snowflake_id).where(rev.c.app_id == 'app-ins')
                )
            ).scalar()
            assert isinstance(sid, int) and sid > 0
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_lifecycle_pairing_ctes_and_prewhere():
    """Covers admin/instance_events.py and resource/instance_events.py."""
    tname = _table_name('ev_pair')
    meta = MetaData()
    ev = _make_events_table(tname, meta)
    now = _utc_now()

    engine = _engine()
    try:
        await _require_datediff_millisecond(engine)
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(ev),
                [
                    _event_row(
                        snowflake_id=1,
                        message_id='m1',
                        event_type='instance.resize.start',
                        instance_id='inst-1',
                        timestamp=now - timedelta(seconds=10),
                        state='starting',
                        old_instance_type='small',
                        new_instance_type='large',
                        operation_payload='{"reason":"scale_up"}',
                    ),
                    _event_row(
                        snowflake_id=2,
                        message_id='m2',
                        event_type='instance.resize.end',
                        instance_id='inst-1',
                        timestamp=now - timedelta(seconds=7),
                        state='running',
                        old_instance_type='small',
                        new_instance_type='large',
                    ),
                    _event_row(
                        snowflake_id=3,
                        message_id='m3',
                        event_type='instance.boot.progress',
                        instance_id='inst-1',
                        timestamp=now - timedelta(seconds=2),
                        operation_type='guest_boot',
                        operation_payload='{"body":"booting"}',
                        correlation_id='boot-1',
                    ),
                ],
            )

        async with engine.connect() as conn:
            # Admin pairing CTEs with external_table event_type scope
            scope_ext = external_table(
                'ev_type_scope',
                Column('event_type', ch_types.String),
                data=['instance.resize.start', 'instance.resize.end'],
            )
            filtered = (
                select(
                    ev.c.timestamp,
                    ev.c.message_id,
                    ev.c.instance_id,
                    ev.c.event_type,
                    ev.c.state,
                    ev.c.instance_type,
                    ev.c.old_instance_type,
                    ev.c.new_instance_type,
                    ev.c.triggered_by,
                    func.toDateTime64(ev.c.timestamp, 3).label('ts_ms'),
                    (
                        func.REGEXP_REPLACE
                        if await _has_function(conn, 'REGEXP_REPLACE')
                        else func.replaceRegexpOne
                    )(
                        ev.c.event_type, r'\.(start|end|error)$', ''
                    ).label('base_event_type'),
                )
                .where(ev.c.event_type.in_(select(scope_ext.c.event_type)))
                .cte('filtered_events')
            )
            starts = (
                select(
                    filtered,
                    func.row_number()
                    .over(
                        partition_by=[
                            filtered.c.instance_id,
                            filtered.c.base_event_type,
                        ],
                        order_by=filtered.c.ts_ms.asc(),
                    )
                    .label('rn'),
                )
                .where(filtered.c.event_type.like('%.start'))
                .cte('starts')
            )
            terminals = (
                select(
                    filtered,
                    func.row_number()
                    .over(
                        partition_by=[
                            filtered.c.instance_id,
                            filtered.c.base_event_type,
                        ],
                        order_by=filtered.c.ts_ms.asc(),
                    )
                    .label('rn'),
                )
                .where(
                    or_(
                        filtered.c.event_type.like('%.end'),
                        filtered.c.event_type.like('%.error'),
                    )
                )
                .cte('terminals')
            )
            join_cond = and_(
                starts.c.instance_id == terminals.c.instance_id,
                starts.c.base_event_type == terminals.c.base_event_type,
                starts.c.rn == terminals.c.rn,
            )
            paired = (
                select(
                    starts.c.timestamp.label('start_timestamp'),
                    starts.c.message_id.label('start_message_id'),
                    starts.c.instance_id,
                    starts.c.base_event_type.label('event_type'),
                    case(
                        (terminals.c.ts_ms.isnot(None), terminals.c.state),
                        else_=starts.c.state,
                    ).label('state'),
                    case(
                        (
                            terminals.c.event_type.like('%.error'),
                            literal('failed'),
                        ),
                        (terminals.c.ts_ms.isnot(None), literal('completed')),
                        else_=literal('pending'),
                    ).label('status'),
                    case(
                        (
                            terminals.c.ts_ms.isnot(None),
                            func.dateDiff(
                                'millisecond',
                                starts.c.ts_ms,
                                terminals.c.ts_ms,
                            ),
                        ),
                        else_=None,
                    ).label('duration'),
                    func.greatest(
                        starts.c.ts_ms,
                        func.if_(
                            terminals.c.ts_ms.isnot(None),
                            terminals.c.ts_ms,
                            starts.c.ts_ms,
                        ),
                    ).label('event_ts'),
                )
                .select_from(starts.outerjoin(terminals, join_cond))
                .cte('paired')
            )

            count_val = (
                await conn.execute(
                    select(func.count())
                    .select_from(paired)
                    .where(paired.c.status == 'completed')
                )
            ).scalar()
            assert count_val == 1

            raw_events = (
                await conn.execute(
                    select(
                        paired.c.instance_id,
                        paired.c.event_type,
                        paired.c.status,
                        paired.c.duration,
                        paired.c.event_ts,
                        paired.c.start_timestamp,
                        paired.c.start_message_id,
                    )
                    .where(
                        paired.c.status == 'completed',
                        paired.c.event_ts < now,
                    )
                    .order_by(paired.c.event_ts.desc())
                    .limit(10)
                )
            ).all()
            assert len(raw_events) == 1
            assert raw_events[0].event_type == 'instance.resize'
            assert raw_events[0].duration == 3000

            # PREWHERE multi-column in_external reason fetch
            reason_rows = (
                await conn.execute(
                    select(
                        ev.c.timestamp,
                        ev.c.instance_id,
                        ev.c.message_id,
                        func.nullIf(
                            func.JSONExtractString(
                                ev.c.operation_payload, 'reason'
                            ),
                            '',
                        ).label('reason'),
                    ).prewhere(
                        in_external(
                            tuple_(
                                ev.c.timestamp,
                                ev.c.instance_id,
                                ev.c.message_id,
                            ),
                            [
                                (
                                    r.start_timestamp,
                                    r.instance_id,
                                    r.start_message_id,
                                )
                                for r in raw_events
                            ],
                            name='reason_scope',
                        )
                    )
                )
            ).all()
            assert reason_rows[0].reason == 'scale_up'

            # Resource instance_events boot history query
            boot_rows = (
                await conn.execute(
                    select(
                        ev.c.snowflake_id,
                        ev.c.event_type.label('event'),
                        func.JSONExtractString(
                            ev.c.operation_payload, 'body'
                        ).label('body'),
                        ev.c.timestamp,
                        ev.c.correlation_id,
                    )
                    .where(
                        ev.c.instance_id == 'inst-1',
                        ev.c.operation_type == 'guest_boot',
                    )
                    .order_by(ev.c.timestamp, ev.c.snowflake_id)
                )
            ).all()
            assert len(boot_rows) == 1
            assert boot_rows[0].body == 'booting'
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_lifecycle_operations_and_repo_analytics():
    """Covers exceptions/events.py and repository analytics queries."""
    tname = _table_name('ev_ops')
    meta = MetaData()
    ev = _make_events_table(tname, meta)
    now = _utc_now()

    engine = _engine()
    try:
        await _require_datediff_millisecond(engine)
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(ev),
                [
                    _event_row(
                        snowflake_id=1,
                        message_id='o1',
                        event_type='instance.resize.start',
                        instance_id='inst-9',
                        timestamp=now - timedelta(minutes=30),
                        correlation_id='op-1',
                        operation_type='resize',
                        operation_payload='{"reason":"more_cpu"}',
                    ),
                    _event_row(
                        snowflake_id=2,
                        message_id='o2',
                        event_type='instance.resize.end',
                        instance_id='inst-9',
                        timestamp=now - timedelta(minutes=25),
                        correlation_id='op-1',
                        operation_type='resize',
                    ),
                    _event_row(
                        snowflake_id=3,
                        message_id='o3',
                        event_type='instance.power_on.error',
                        instance_id='inst-9',
                        timestamp=now - timedelta(minutes=10),
                        correlation_id='op-2',
                        operation_type='start',
                        tags_key=['Error'],
                        tags_value=['boot failed'],
                        operation_payload=(
                            '{"failure_evidence":'
                            '{"boot_error":"serial timeout"},'
                            '"after_failed_start":false,'
                            '"failure_reason":"boot_failed",'
                            '"structured_error":{"code":"E_BOOT"}}'
                        ),
                    ),
                    _event_row(
                        snowflake_id=4,
                        message_id='o4',
                        event_type='instance.update.start',
                        instance_id='inst-10',
                        timestamp=now - timedelta(minutes=15),
                        correlation_id='op-img',
                        operation_type='update',
                        operation_payload='{"image":"v2"}',
                    ),
                    _event_row(
                        snowflake_id=5,
                        message_id='o5',
                        event_type='instance.update.error',
                        instance_id='inst-10',
                        timestamp=now - timedelta(minutes=14),
                        correlation_id='op-img',
                        operation_type='update',
                        tags_key=['Error'],
                        tags_value=['pull failed'],
                    ),
                ],
            )

        async with engine.connect() as conn:
            has_skip_setting = await _has_setting(
                conn, 'use_skip_indexes_on_data_read'
            )
            skip_opts = (
                {'use_skip_indexes_on_data_read': 0}
                if has_skip_setting
                else {}
            )

            # get_operations CTEs + nested Lambda + scalar subquery
            inner_min = (
                select(func.min(ev.c.timestamp).label('min_ts'))
                .where(
                    ev.c.instance_id == 'inst-9',
                    ev.c.correlation_id != '',
                )
                .group_by(ev.c.correlation_id)
                .subquery('op_mins')
            )
            latest_op = (
                select(func.max(inner_min.c.min_ts).label('latest_started_at'))
                .select_from(inner_min)
                .cte('latest_op')
            )
            tags_key = ev.c.tags.key_
            tags_val = ev.c.tags.value
            err_msg_expr = func.argMinIf(
                func.arrayElement(tags_val, func.indexOf(tags_key, 'Error')),
                tuple_(
                    func.if_(
                        ev.c.event_type == 'instance.update.error', 0, 1
                    ),
                    ev.c.timestamp,
                    ev.c.event_type,
                    func.arrayElement(
                        tags_val, func.indexOf(tags_key, 'Error')
                    ),
                ),
                ev.c.event_type.like('%.error'),
            )
            op_groups = (
                select(
                    ev.c.correlation_id,
                    func.argMin(ev.c.operation_type, ev.c.timestamp).label(
                        'main_operation_type'
                    ),
                    func.min(ev.c.timestamp).label('execution_started_at'),
                    func.max(ev.c.timestamp).label('completed_at'),
                    func.dateDiff(
                        'millisecond',
                        func.min(ev.c.timestamp),
                        func.max(ev.c.timestamp),
                    ).label('duration_ms'),
                    (func.countIf(ev.c.event_type.like('%.error')) > 0).label(
                        'has_error'
                    ),
                    func.countIf(ev.c.event_type.like('%.end')).label(
                        'end_count'
                    ),
                    err_msg_expr.label('error_message'),
                    func.anyIf(
                        func.JSONExtractRaw(
                            ev.c.operation_payload, 'structured_error'
                        ),
                        and_(
                            ev.c.event_type.like('%.error'),
                            func.JSONHas(
                                ev.c.operation_payload, 'structured_error'
                            ),
                        ),
                    ).label('structured_error_json'),
                    func.arrayDistinct(
                        func.arrayMap(
                            Lambda(lambda x: tuple_element(x, 2)),
                            func.arraySort(
                                func.groupArray(
                                    tuple_(ev.c.timestamp, ev.c.operation_type)
                                )
                            ),
                        )
                    ).label('sub_operations'),
                    func.arraySort(
                        func.groupArray(
                            tuple_(ev.c.timestamp, ev.c.event_type, ev.c.state)
                        )
                    ).label('events_data'),
                    func.groupArrayIf(
                        ev.c.operation_payload,
                        or_(
                            func.JSONHas(ev.c.operation_payload, 'warnings'),
                            func.JSONHas(
                                ev.c.operation_payload, 'failure_evidence'
                            ),
                        ),
                    ).label('evidence_payloads'),
                )
                .where(
                    ev.c.instance_id == 'inst-9',
                    ev.c.correlation_id != '',
                )
                .group_by(ev.c.correlation_id)
                .cte('operation_groups')
            )
            latest_scalar = select(
                latest_op.c.latest_started_at
            ).scalar_subquery()
            events_col = op_groups.c.events_data
            root_end_match = func.arrayExists(
                Lambda(
                    lambda root_end: and_(
                        tuple_element(root_end, 2)
                        == func.replaceRegexpOne(
                            tuple_element(
                                func.arrayFirst(
                                    Lambda(
                                        lambda e: func.endsWith(
                                            tuple_element(e, 2), '.start'
                                        )
                                    ),
                                    events_col,
                                ),
                                2,
                            ),
                            r'\.start$',
                            '.end',
                        ),
                        tuple_element(root_end, 1)
                        >= tuple_element(
                            func.arrayFirst(
                                Lambda(
                                    lambda e: func.endsWith(
                                        tuple_element(e, 2), '.start'
                                    )
                                ),
                                events_col,
                            ),
                            1,
                        ),
                    )
                ),
                events_col,
            )
            status_expr = case(
                (op_groups.c.has_error == 1, literal('failed')),
                (root_end_match == 1, literal('completed')),
                (
                    op_groups.c.end_count == 0,
                    case(
                        (
                            op_groups.c.execution_started_at < latest_scalar,
                            literal('cancelled'),
                        ),
                        else_=literal('in_progress'),
                    ),
                ),
                else_=literal('completed'),
            )
            ops_stmt = (
                select(
                    op_groups.c.correlation_id,
                    op_groups.c.main_operation_type,
                    op_groups.c.duration_ms,
                    status_expr.label('status'),
                    op_groups.c.error_message,
                    op_groups.c.structured_error_json,
                    op_groups.c.sub_operations,
                    op_groups.c.evidence_payloads,
                )
                .order_by(op_groups.c.execution_started_at.desc())
                .limit(10)
            )
            if skip_opts:
                ops_stmt = ops_stmt.settings(**skip_opts)
            ops_rows = (await conn.execute(ops_stmt)).all()
            assert [r.correlation_id for r in ops_rows] == ['op-2', 'op-1']
            assert ops_rows[0].status == 'failed'
            assert ops_rows[1].status == 'completed'
            assert ops_rows[1].duration_ms == 300000

            # get_boot_stalled_vm_uuids
            stalled_stmt = (
                select(
                    ev.c.instance_id,
                    func.argMax(ev.c.event_type, ev.c.timestamp),
                    func.max(ev.c.timestamp),
                    func.argMax(
                        func.JSONExtractString(
                            ev.c.operation_payload,
                            'failure_evidence',
                            'boot_error',
                        ),
                        ev.c.timestamp,
                    ),
                )
                .where(
                    in_external(ev.c.instance_id, ['inst-9']),
                    ev.c.event_type.in_(
                        [
                            'instance.power_on.start',
                            'instance.power_on.end',
                            'instance.power_on.error',
                        ]
                    ),
                    ev.c.operation_type == 'start',
                    not_(
                        func.JSONExtractBool(
                            ev.c.operation_payload, 'after_failed_start'
                        )
                    ),
                )
                .group_by(ev.c.instance_id)
            )
            if skip_opts:
                stalled_stmt = stalled_stmt.settings(**skip_opts)
            stalled = (await conn.execute(stalled_stmt)).all()
            assert len(stalled) == 1
            assert 'timeout' in stalled[0][3]

            # list_failed_image_changes (LIMIT 1 BY in subquery)
            img_inner = (
                select(
                    ev.c.instance_id,
                    ev.c.correlation_id,
                    func.argMin(ev.c.operation_type, ev.c.timestamp).label(
                        'main_operation_type'
                    ),
                    func.argMin(
                        func.JSONExtractString(
                            ev.c.operation_payload, 'image'
                        ),
                        ev.c.timestamp,
                    ).label('image'),
                    func.min(ev.c.timestamp).label('started_at'),
                    func.max(ev.c.timestamp).label('ended_at'),
                    (func.countIf(ev.c.event_type.like('%.error')) > 0).label(
                        'has_error'
                    ),
                )
                .where(
                    in_external(ev.c.instance_id, ['inst-10']),
                    ev.c.correlation_id != '',
                    ev.c.timestamp >= now - timedelta(hours=1),
                )
                .group_by(ev.c.instance_id, ev.c.correlation_id)
                .order_by(func.min(ev.c.timestamp).desc())
                .limit_by([ev.c.instance_id], 1)
                .subquery('img_ops')
            )
            img_stmt = select(
                img_inner.c.instance_id, img_inner.c.ended_at
            ).where(
                img_inner.c.main_operation_type == 'update',
                img_inner.c.image != '',
                img_inner.c.has_error == 1,
            )
            if skip_opts:
                img_stmt = img_stmt.settings(**skip_opts)
            assert len((await conn.execute(img_stmt)).all()) == 1

            # get_latest_finality_failure (2 CTEs + splitByChar + SETTINGS)
            parts = func.splitByChar('.', ev.c.event_type)
            split_sub = (
                select(
                    ev.c.correlation_id,
                    ev.c.timestamp,
                    ev.c.snowflake_id,
                    ev.c.event_type,
                    ev.c.operation_payload,
                    func.arrayElement(parts, 2).label('lifecycle'),
                    func.arrayElement(parts, 3).label('lifecycle_stage'),
                )
                .where(
                    ev.c.team_id == 10,
                    ev.c.instance_id == 'inst-9',
                    ev.c.timestamp
                    >= func.now64(3, 'UTC') - func.toIntervalDay(30),
                    ev.c.correlation_id != '',
                )
                .subquery('split_ev')
            )
            first_order = func.min(
                tuple_(split_sub.c.timestamp, split_sub.c.snowflake_id)
            )
            attempt_order = tuple_(
                func.coalesce(
                    func.min(
                        func.parseDateTime64BestEffortOrNull(
                            func.JSONExtractString(
                                split_sub.c.operation_payload,
                                'accepted_at',
                            ),
                            3,
                            'UTC',
                        )
                    ),
                    tuple_element(first_order, 1),
                ),
                tuple_element(first_order, 2),
            )
            outcome_agg = func.argMaxIf(
                tuple_(
                    split_sub.c.event_type,
                    func.JSONExtractString(
                        split_sub.c.operation_payload, 'failure_reason'
                    ),
                    split_sub.c.timestamp,
                ),
                tuple_(split_sub.c.timestamp, split_sub.c.snowflake_id),
                split_sub.c.lifecycle_stage.in_(['end', 'error']),
            )
            lifecycles = (
                select(
                    split_sub.c.correlation_id,
                    first_order.label('first_event_order'),
                    func.argMin(
                        split_sub.c.event_type,
                        tuple_(
                            split_sub.c.timestamp, split_sub.c.snowflake_id
                        ),
                    ).label('first_event_type'),
                    attempt_order.label('attempt_order'),
                    outcome_agg.label('outcome'),
                )
                .where(
                    split_sub.c.lifecycle_stage.in_(
                        ['start', 'end', 'error', 'awaiting_finality']
                    )
                )
                .group_by(split_sub.c.correlation_id, split_sub.c.lifecycle)
                .cte('lifecycles')
            )
            operations = (
                select(
                    lifecycles.c.correlation_id,
                    lifecycles.c.first_event_type,
                    lifecycles.c.attempt_order,
                    lifecycles.c.outcome,
                )
                .order_by(lifecycles.c.first_event_order)
                .limit_by([lifecycles.c.correlation_id], 1)
                .cte('operations')
            )
            fin_stmt = (
                select(
                    operations.c.correlation_id,
                    tuple_element(operations.c.outcome, 1).label('event_type'),
                    tuple_element(operations.c.outcome, 2).label(
                        'failure_reason'
                    ),
                    tuple_element(operations.c.outcome, 3).label('failed_at'),
                )
                .where(
                    or_(
                        operations.c.first_event_type.in_(
                            ['instance.power_on.error']
                        ),
                        tuple_element(operations.c.outcome, 1).in_(
                            ['instance.power_on.error']
                        ),
                        func.endsWith(
                            tuple_element(operations.c.outcome, 1), '.end'
                        ),
                    )
                )
                .order_by(operations.c.attempt_order.desc())
                .limit(1)
                .settings(
                    max_threads=2,
                    max_execution_time=2,
                    timeout_before_checking_execution_speed=0,
                    timeout_overflow_mode='throw',
                    max_rows_to_read=250000,
                    max_bytes_to_read=67108864,
                    read_overflow_mode='throw',
                    max_rows_to_group_by=4096,
                    group_by_overflow_mode='throw',
                )
            )
            fin_row = (await conn.execute(fin_stmt)).one()
            assert fin_row.correlation_id == 'op-2'
            assert fin_row.failure_reason == 'boot_failed'
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_lifecycle_simple_and_finality_queries():
    """Covers app events, finality waits, evidence, and receipt queries."""
    tname = _table_name('ev_fin')
    meta = MetaData()
    ev = _make_events_table(tname, meta)
    now = _utc_now()

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(ev),
                [
                    _event_row(
                        snowflake_id=1,
                        message_id='f1',
                        event_type='instance.create.awaiting_finality',
                        instance_id='inst-f',
                        timestamp=now - timedelta(minutes=5),
                        correlation_id='corr-f',
                        operation_payload=(
                            '{"registration":"app",'
                            '"submitted_tx_hash":"0xtx1",'
                            '"binding":{"app_id":"app-f","registry_id":7,'
                            '"registry_address":"0xAbCd","chain_id":1},'
                            '"receipt":{"tx_hash":"0xtx1",'
                            '"block_number":100,"block_hash":"0xbh1"}}'
                        ),
                    ),
                    _event_row(
                        snowflake_id=2,
                        message_id='f2',
                        event_type='instance.create.error',
                        instance_id='inst-f',
                        timestamp=now - timedelta(minutes=3),
                        correlation_id='corr-f',
                        tags_key=['Error', 'Other'],
                        tags_value=['boom', 'skip'],
                        operation_payload=(
                            '{"failure_reason":"apply_failed",'
                            '"cancellation_origin":"user",'
                            '"recovery_failed":true}'
                        ),
                    ),
                ],
            )

        async with engine.connect() as conn:
            # workspace/apps/events.py
            app_evs = (
                await conn.execute(
                    select(
                        ev.c.message_id,
                        ev.c.correlation_id,
                        ev.c.event_type,
                        ev.c.operation_type,
                        ev.c.target_state,
                        ev.c.operation_payload,
                        ev.c.triggered_by,
                        ev.c.instance_id,
                        ev.c.timestamp,
                        ev.c.priority,
                        ev.c.instance_name,
                        ev.c.state,
                        ev.c.instance_type,
                        ev.c.project_id,
                        ev.c.team_id,
                        ev.c.user_id,
                    )
                    .where(ev.c.team_id == 10, ev.c.project_id == 20)
                    .order_by(ev.c.timestamp.desc())
                    .limit(10)
                )
            ).all()
            assert len(app_evs) == 2

            # apply_finality_create / apply_finality_update terminal event
            term = (
                await conn.execute(
                    select(
                        ev.c.event_type,
                        func.JSONExtractString(
                            ev.c.operation_payload, 'failure_reason'
                        ),
                        func.JSONExtractString(
                            ev.c.operation_payload, 'cancellation_origin'
                        ),
                    )
                    .where(
                        ev.c.team_id == 10,
                        ev.c.instance_id == 'inst-f',
                        ev.c.correlation_id == 'corr-f',
                        ev.c.event_type.in_(
                            ['instance.create.end', 'instance.create.error']
                        ),
                    )
                    .order_by(ev.c.timestamp.desc(), ev.c.snowflake_id.desc())
                    .limit(1)
                )
            ).one()
            assert term == ('instance.create.error', 'apply_failed', 'user')

            # load_create_finality_evidence (argMaxIf + 2-arg Lambda + HAVING)
            tags_val = ev.c.tags.value
            tags_key = ev.c.tags.key_
            accepted = 'instance.create.awaiting_finality'
            ev_row = (
                await conn.execute(
                    select(
                        ev.c.correlation_id,
                        func.argMaxIf(
                            tuple_(ev.c.triggered_by, ev.c.operation_payload),
                            tuple_(ev.c.timestamp, ev.c.snowflake_id),
                            ev.c.event_type == accepted,
                        ).label('acceptance'),
                        func.argMaxIf(
                            tuple_(
                                ev.c.event_type,
                                func.JSONExtractString(
                                    ev.c.operation_payload, 'failure_reason'
                                ),
                                func.arrayFirstOrNull(
                                    Lambda(
                                        lambda value, key: key == 'Error'
                                    ),
                                    tags_val,
                                    tags_key,
                                ),
                                func.JSONExtractBool(
                                    ev.c.operation_payload, 'recovery_failed'
                                ),
                            ),
                            tuple_(ev.c.timestamp, ev.c.snowflake_id),
                            ev.c.event_type != accepted,
                        ).label('terminal'),
                    )
                    .where(
                        ev.c.team_id == 10,
                        ev.c.instance_id == 'inst-f',
                        ev.c.event_type.in_(
                            [
                                accepted,
                                'instance.create.end',
                                'instance.create.error',
                            ]
                        ),
                    )
                    .group_by(ev.c.correlation_id)
                    .having(func.countIf(ev.c.event_type == accepted) > 0)
                    .order_by(
                        func.maxIf(
                            tuple_(ev.c.timestamp, ev.c.snowflake_id),
                            ev.c.event_type == accepted,
                        ).desc()
                    )
                    .limit(1)
                )
            ).one()
            assert ev_row.terminal == (
                'instance.create.error',
                'apply_failed',
                'boom',
                True,
            )

            # recover_finality_creates / onchain_finality_tracker SELECT 1
            seen = (
                await conn.execute(
                    select(literal(1))
                    .select_from(ev)
                    .where(
                        ev.c.team_id == 10,
                        ev.c.instance_id == 'inst-f',
                        ev.c.correlation_id == 'corr-f',
                        ev.c.event_type == 'instance.create.error',
                    )
                    .limit(1)
                )
            ).scalar()
            assert seen == 1

            # node_decommission_repository max(timestamp) per instance_id
            last_rows = (
                await conn.execute(
                    select(
                        ev.c.instance_id,
                        func.max(ev.c.timestamp).label('last_event_at'),
                    )
                    .where(in_external(ev.c.instance_id, ['inst-f']))
                    .group_by(ev.c.instance_id)
                )
            ).all()
            assert len(last_rows) == 1

            # app_registration_repository find_recent_receipt
            tx_h = func.JSONExtractString(
                ev.c.operation_payload, 'receipt', 'tx_hash'
            )
            bh = func.JSONExtractString(
                ev.c.operation_payload, 'receipt', 'block_hash'
            )
            receipt = (
                await conn.execute(
                    select(
                        tx_h.label('tx_hash'),
                        func.JSONExtractUInt(
                            ev.c.operation_payload, 'receipt', 'block_number'
                        ).label('block_number'),
                        bh.label('block_hash'),
                    )
                    .where(
                        ev.c.timestamp >= func.now() - interval(1, 'DAY'),
                        ev.c.event_type == accepted,
                        in_external(ev.c.instance_id, ['inst-f']),
                        func.JSONExtractString(
                            ev.c.operation_payload, 'registration'
                        )
                        == 'app',
                        func.JSONExtractString(
                            ev.c.operation_payload, 'binding', 'app_id'
                        )
                        == 'app-f',
                        func.JSONExtractUInt(
                            ev.c.operation_payload, 'binding', 'registry_id'
                        )
                        == 7,
                        func.lower(
                            func.JSONExtractString(
                                ev.c.operation_payload,
                                'binding',
                                'registry_address',
                            )
                        )
                        == '0xabcd',
                        func.JSONExtractUInt(
                            ev.c.operation_payload, 'binding', 'chain_id'
                        )
                        == 1,
                        tx_h != '',
                        bh != '',
                        tx_h
                        == func.JSONExtractString(
                            ev.c.operation_payload, 'submitted_tx_hash'
                        ),
                    )
                    .order_by(ev.c.timestamp.desc(), ev.c.snowflake_id.desc())
                    .limit(1)
                )
            ).one()
            assert receipt == ('0xtx1', 100, '0xbh1')
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_nested_events_and_rotation():
    """Covers rotation_event/summary repos and event_emitter_v2.py."""
    tname = _table_name('ev_nested')
    meta = MetaData()
    ev = _make_events_table(tname, meta)
    now = _utc_now()

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            # Dict-based Nested INSERT (rotation_event_repository & emitter)
            await conn.execute(
                ev.insert(),
                [
                    _event_row(
                        snowflake_id=100,
                        message_id='rot-1',
                        event_type='instance.rotate.start',
                        instance_id='order-1',
                        timestamp=now - timedelta(seconds=5),
                        correlation_id='rot-c1',
                        operation_type='rotate_order',
                        tags_key=['order_id', 'step'],
                        tags_value=['order-1', 'begin'],
                    ),
                    _event_row(
                        snowflake_id=101,
                        message_id='rot-2',
                        event_type='instance.rotate.end',
                        instance_id='order-1',
                        timestamp=now - timedelta(seconds=2),
                        correlation_id='rot-c1',
                        operation_type='rotate_order',
                        tags_key=['order_id', 'step'],
                        tags_value=['order-1', 'done'],
                    ),
                    _event_row(
                        snowflake_id=102,
                        message_id='boot-1',
                        event_type='boot.progress',
                        instance_id='inst-b',
                        timestamp=now - timedelta(seconds=1),
                        user_id=None,
                        correlation_id='boot-c1',
                        operation_type='guest_boot',
                        tags_key=['correlation_id', 'image_version'],
                        tags_value=['boot-c1', '1.0'],
                        operation_payload='{"timestamp_ms":1700000000123}',
                    ),
                ],
            )

        async with engine.connect() as conn:
            tags_key = ev.c.tags.key_
            tags_val = ev.c.tags.value
            # rotation_summary_repository: start + terminal
            start_row = (
                await conn.execute(
                    select(
                        ev.c.event_type,
                        ev.c.timestamp,
                        ev.c.correlation_id,
                        tags_key,
                        tags_val,
                    )
                    .where(
                        ev.c.instance_id == 'order-1',
                        ev.c.event_type == 'instance.rotate.start',
                    )
                    .order_by(ev.c.timestamp.desc(), ev.c.snowflake_id.desc())
                    .limit(1)
                )
            ).one()
            assert dict(zip(start_row[3], start_row[4]))['step'] == 'begin'

            term_row = (
                await conn.execute(
                    select(
                        ev.c.event_type,
                        ev.c.timestamp,
                        ev.c.correlation_id,
                        tags_key,
                        tags_val,
                    )
                    .where(
                        ev.c.instance_id == 'order-1',
                        ev.c.correlation_id == start_row[2],
                        ev.c.event_type.in_(
                            [
                                'instance.rotate.start',
                                'instance.rotate.end',
                                'instance.rotate.error',
                            ]
                        ),
                    )
                    .order_by(ev.c.timestamp.desc(), ev.c.snowflake_id.desc())
                    .limit(1)
                )
            ).one()
            assert dict(zip(term_row[3], term_row[4]))['step'] == 'done'

            # event_emitter_v2: guest boot dedup check (JSONExtractInt)
            boot_cnt = (
                await conn.execute(
                    select(func.count())
                    .select_from(ev)
                    .where(
                        ev.c.timestamp == now - timedelta(seconds=1),
                        ev.c.instance_id == 'inst-b',
                        ev.c.event_type == 'boot.progress',
                        ev.c.operation_type == 'guest_boot',
                        func.JSONExtractInt(
                            ev.c.operation_payload, 'timestamp_ms'
                        )
                        == 1700000000123,
                    )
                )
            ).scalar()
            assert boot_cnt == 1

            # event_emitter_v2: strict dedup check
            strict_seen = (
                await conn.execute(
                    select(literal(1))
                    .select_from(ev)
                    .where(
                        ev.c.instance_id == 'order-1',
                        ev.c.team_id == 10,
                        ev.c.event_type == 'instance.rotate.end',
                        ev.c.correlation_id == 'rot-c1',
                    )
                    .limit(1)
                )
            ).scalar()
            assert strict_seen == 1

            # .values() mixing inline expr + Nested dict expands cleanly.
            if await _has_function(conn, 'generateSnowflakeID'):
                inline_row = _event_row(
                    snowflake_id=0,
                    message_id='inline-nested-1',
                    event_type='boot.progress',
                    instance_id='inst-inline',
                    timestamp=now,
                    tags_key=['k'],
                    tags_value=['v'],
                )
                inline_row['snowflake_id'] = func.generateSnowflakeID()
                await conn.execute(ev.insert().values(**inline_row))
                saved = (
                    await conn.execute(
                        select(ev.c.snowflake_id, tags_key, tags_val).where(
                            ev.c.message_id == 'inline-nested-1'
                        )
                    )
                ).one()
                assert saved[0] > 0
                assert saved[1] == ['k']
                assert saved[2] == ['v']
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_sync_checks_monitoring_and_uptime():
    """Covers monitoring.py, uptime.py, and sync_log_repository.py."""
    tname = _table_name('sync_chk')
    meta = MetaData()
    sc = Table(
        tname,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('worker_id', ch_types.UInt64),
        Column('sync_time', ch_types.DateTime),
        Column('success', ch_types.UInt8),
        Column('error_message', ch_types.Nullable(ch_types.String)),
        Column('duration_ms', ch_types.UInt32),
        Column('worker_version', ch_types.String),
        engines.MergeTree(order_by=('worker_id', 'sync_time')),
    )
    now = _utc_now()

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            # Client-supplied ID batch insert with async_insert settings
            await conn.execute(
                insert(sc),
                [
                    {
                        'snowflake_id': 1,
                        'worker_id': 42,
                        'sync_time': now - timedelta(minutes=10),
                        'success': 1,
                        'error_message': None,
                        'duration_ms': 120,
                        'worker_version': '1.2.3',
                    },
                    {
                        'snowflake_id': 2,
                        'worker_id': 42,
                        'sync_time': now - timedelta(minutes=5),
                        'success': 0,
                        'error_message': 'timeout',
                        'duration_ms': 5000,
                        'worker_version': '1.2.3',
                    },
                ],
                execution_options={
                    'settings': {
                        'async_insert': 1,
                        'wait_for_async_insert': 1,
                    }
                },
            )
            if await _has_function(conn, 'generateSnowflakeID'):
                # Single-row inline expression INSERT succeeds.
                await conn.execute(
                    insert(sc)
                    .values(
                        snowflake_id=func.generateSnowflakeID(),
                        worker_id=42,
                        sync_time=now - timedelta(minutes=1),
                        success=1,
                        error_message=None,
                        duration_ms=80,
                        worker_version='1.2.3',
                    )
                    .settings(async_insert=1, wait_for_async_insert=1)
                )
                # Multi-row INSERT with inline SQL expressions via .values([...])
                # and chained .settings(...) succeeds on ClickHouse asynch.
                batch_stmt = (
                    insert(sc)
                    .values(
                        [
                            {
                                'snowflake_id': func.generateSnowflakeID(),
                                'worker_id': 42,
                                'sync_time': now + timedelta(seconds=1),
                                'success': 1,
                                'error_message': None,
                                'duration_ms': 50,
                                'worker_version': '1.2.3',
                            },
                            {
                                'snowflake_id': func.generateSnowflakeID(),
                                'worker_id': 42,
                                'sync_time': now + timedelta(seconds=2),
                                'success': 1,
                                'error_message': None,
                                'duration_ms': 60,
                                'worker_version': '1.2.3',
                            },
                        ]
                    )
                    .settings(async_insert=1, wait_for_async_insert=1)
                )
                await conn.execute(batch_stmt)
                batch_rows = (
                    await conn.execute(
                        select(sc.c.snowflake_id, sc.c.duration_ms)
                        .where(sc.c.sync_time > now)
                        .order_by(sc.c.duration_ms)
                    )
                ).fetchall()
                assert [r.duration_ms for r in batch_rows] == [50, 60]
                assert all(r.snowflake_id > 0 for r in batch_rows)

        async with engine.connect() as conn:
            window = sc.c.sync_time >= func.now() - interval(
                bindparam('days'), 'DAY'
            )

            # monitoring.py: toStartOfInterval + countIf
            bucket = func.toStartOfInterval(
                sc.c.sync_time, interval(5, 'MINUTE')
            ).label('check_time')
            outages = (
                await conn.execute(
                    select(
                        bucket,
                        func.countIf(sc.c.success == 1).label('success_count'),
                    )
                    .where(in_external(sc.c.worker_id, [42]), window)
                    .group_by(bucket)
                    .order_by(bucket),
                    {'days': 7},
                )
            ).all()
            assert len(outages) >= 1

            # uptime.py: summary
            total_c = func.count()
            ok_c = func.sumIf(1, sc.c.success == 1)
            summary = (
                await conn.execute(
                    select(
                        total_c.label('total_checks'),
                        ok_c.label('successful_checks'),
                        func.if_(
                            total_c > 0,
                            func.round(
                                cast(ok_c, ch_types.Float64) / total_c * 100,
                                2,
                            ),
                            0,
                        ).label('uptime_percent'),
                        func.round(func.avg(sc.c.duration_ms), 0).label(
                            'avg_duration_ms'
                        ),
                        func.maxIf(sc.c.sync_time, sc.c.success == 1).label(
                            'last_online_at'
                        ),
                        func.maxIf(sc.c.sync_time, sc.c.success == 0).label(
                            'last_offline_at'
                        ),
                    ).where(sc.c.worker_id == 42, window),
                    {'days': 7},
                )
            ).one()
            assert summary.total_checks >= 2
            assert summary.successful_checks >= 1

            # uptime.py: streak DESC & outages ASC
            desc_rows = (
                await conn.execute(
                    select(sc.c.sync_time, sc.c.success)
                    .where(sc.c.worker_id == 42, window)
                    .order_by(sc.c.sync_time.desc()),
                    {'days': 7},
                )
            ).all()
            asc_rows = (
                await conn.execute(
                    select(sc.c.sync_time, sc.c.success)
                    .where(sc.c.worker_id == 42, window)
                    .order_by(sc.c.sync_time),
                    {'days': 7},
                )
            ).all()
            assert len(desc_rows) == len(asc_rows)

            # uptime.py: daily
            day_col = func.toDate(sc.c.sync_time).label('date')
            daily = (
                await conn.execute(
                    select(
                        day_col,
                        total_c.label('total_checks'),
                        ok_c.label('successful_checks'),
                        func.round(func.avg(sc.c.duration_ms), 0).label(
                            'avg_duration_ms'
                        ),
                    )
                    .where(sc.c.worker_id == 42, window)
                    .group_by(day_col)
                    .order_by(day_col),
                    {'days': 30},
                )
            ).all()
            assert len(daily) >= 1

            # uptime.py: paginated logs count + rows
            logs_cnt = (
                await conn.execute(
                    select(func.count())
                    .select_from(sc)
                    .where(sc.c.worker_id == 42, window, sc.c.success == 0),
                    {'days': 7},
                )
            ).scalar()
            assert logs_cnt == 1
            logs_rows = (
                await conn.execute(
                    select(
                        sc.c.sync_time,
                        sc.c.success,
                        sc.c.error_message,
                        sc.c.duration_ms,
                        sc.c.worker_version,
                    )
                    .where(sc.c.worker_id == 42, window, sc.c.success == 0)
                    .order_by(sc.c.sync_time.desc())
                    .limit(50)
                    .offset(0),
                    {'days': 7},
                )
            ).all()
            assert logs_rows[0].error_message == 'timeout'
    finally:
        await _drop(engine, tname)
        await engine.dispose()


@pytest.mark.asyncio
async def test_corpus_chain_events_block_times_and_deployments():
    """Covers block_time_repository.py and policy_event_repository.py."""
    bt_name = _table_name('block_times')
    ce_name = _table_name('chain_events')
    dp_name = _table_name('deployments')
    meta = MetaData()
    bt = Table(
        bt_name,
        meta,
        Column('chain_id', ch_types.UInt64),
        Column('block_number', ch_types.UInt64),
        Column('block_timestamp', ch_types.DateTime),
        Column('indexed_at', ch_types.DateTime),
        engines.MergeTree(order_by=('chain_id', 'block_number')),
    )
    ce = Table(
        ce_name,
        meta,
        Column('chain_id', ch_types.UInt64),
        Column('contract_address', ch_types.String),
        Column('block_number', ch_types.UInt64),
        Column('log_index', ch_types.UInt32),
        Column('block_hash', ch_types.String),
        Column('tx_hash', ch_types.String),
        Column('event_name', ch_types.String),
        Column('decoded', ch_types.String),
        Column('topics', ch_types.Array(ch_types.String)),
        Column('data', ch_types.String),
        Column('indexed_at', ch_types.DateTime),
        engines.MergeTree(
            order_by=('chain_id', 'contract_address', 'block_number')
        ),
    )
    dp = Table(
        dp_name,
        meta,
        Column('chain_id', ch_types.UInt64),
        Column('contract_address', ch_types.String),
        Column('deployed_block', ch_types.UInt64),
        engines.MergeTree(order_by=('chain_id', 'contract_address')),
    )
    now = _utc_now()

    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(bt),
                [
                    {
                        'chain_id': 1,
                        'block_number': 100,
                        'block_timestamp': now - timedelta(minutes=10),
                        'indexed_at': now - timedelta(minutes=2),
                    },
                    {
                        'chain_id': 1,
                        'block_number': 100,
                        'block_timestamp': now - timedelta(minutes=9),
                        'indexed_at': now - timedelta(minutes=1),
                    },
                ],
                execution_options={'settings': {'async_insert': 0}},
            )
            await conn.execute(
                insert(ce),
                [
                    {
                        'chain_id': 1,
                        'contract_address': '0xabc',
                        'block_number': 100,
                        'log_index': 0,
                        'block_hash': '0xb100',
                        'tx_hash': '0xt1',
                        'event_name': 'ContractDeployed',
                        'decoded': '{"appId":"app-z"}',
                        'topics': ['0x01', '0x02'],
                        'data': '0x',
                        'indexed_at': now - timedelta(minutes=1),
                    },
                    {
                        'chain_id': 1,
                        'contract_address': '0xabc',
                        'block_number': 101,
                        'log_index': 0,
                        'block_hash': '0xb101',
                        'tx_hash': '0xt2',
                        'event_name': 'Initialized',
                        'decoded': '{"version":1}',
                        'topics': ['0x03'],
                        'data': '0x',
                        'indexed_at': now - timedelta(minutes=1),
                    },
                ],
                execution_options={'settings': {'async_insert': 0}},
            )
            await conn.execute(
                insert(dp),
                [
                    {
                        'chain_id': 1,
                        'contract_address': '0xabc',
                        'deployed_block': 99,
                    }
                ],
                execution_options={'settings': {'async_insert': 0}},
            )

        async with engine.connect() as conn:
            seq_opts = (
                {'settings': {'select_sequential_consistency': 1}}
                if await _has_setting(conn, 'select_sequential_consistency')
                else {}
            )

            # read_block_times: LIMIT 1 BY block_number
            times = (
                await conn.execute(
                    select(bt.c.block_number, bt.c.block_timestamp)
                    .where(
                        bt.c.chain_id == 1,
                        in_external(bt.c.block_number, [100]),
                    )
                    .order_by(bt.c.block_number, bt.c.indexed_at.desc())
                    .limit_by([bt.c.block_number], 1),
                    execution_options=seq_opts,
                )
            ).all()
            assert len(times) == 1
            assert times[0][1] == now - timedelta(minutes=9)

            # list_blocks_without_time: DISTINCT + NOT IN (SELECT ...)
            known_blocks = select(bt.c.block_number).where(bt.c.chain_id == 1)
            missing = (
                await conn.execute(
                    select(ce.c.block_number)
                    .distinct()
                    .where(
                        ce.c.chain_id == 1,
                        in_external(ce.c.contract_address, ['0xabc']),
                        ce.c.block_number.not_in(known_blocks),
                    )
                    .order_by(ce.c.block_number)
                    .limit(10),
                    execution_options=seq_opts,
                )
            ).scalars().all()
            assert missing == [101]

            # list_app_events: LIMIT 1 BY block_number, log_index
            app_evs = (
                await conn.execute(
                    select(
                        ce.c.block_number,
                        ce.c.log_index,
                        ce.c.tx_hash,
                        ce.c.event_name,
                        ce.c.decoded,
                    )
                    .where(
                        ce.c.chain_id == 1,
                        ce.c.contract_address == '0xabc',
                        ce.c.block_number <= 101,
                    )
                    .order_by(
                        ce.c.block_number,
                        ce.c.log_index,
                        ce.c.indexed_at.desc(),
                    )
                    .limit_by([ce.c.block_number, ce.c.log_index], 1),
                    execution_options=seq_opts,
                )
            ).all()
            assert len(app_evs) == 2

            # list_replay_events
            replay_evs = (
                await conn.execute(
                    select(
                        ce.c.block_number,
                        ce.c.log_index,
                        ce.c.tx_hash,
                        ce.c.event_name,
                        ce.c.decoded,
                    )
                    .where(
                        ce.c.chain_id == 1,
                        ce.c.contract_address == '0xabc',
                        ce.c.block_number <= 101,
                        in_external(ce.c.event_name, ['Initialized']),
                    )
                    .order_by(ce.c.block_number, ce.c.log_index)
                    .limit_by([ce.c.block_number, ce.c.log_index], 1),
                    execution_options=seq_opts,
                )
            ).all()
            assert [r.event_name for r in replay_evs] == ['Initialized']

            # find_app_deployed_block
            dep_blk = (
                await conn.execute(
                    select(ce.c.block_number)
                    .where(
                        ce.c.chain_id == 1,
                        ce.c.contract_address == '0xabc',
                        ce.c.event_name == 'ContractDeployed',
                        func.JSONExtractString(ce.c.decoded, 'appId')
                        == 'app-z',
                    )
                    .order_by(ce.c.block_number, ce.c.log_index)
                    .limit(1),
                    execution_options=seq_opts,
                )
            ).scalar()
            assert dep_blk == 100

            # find_indexed_app_deployment_block (UNION ALL subquery)
            u_sub = union_all(
                select(
                    literal(0).label('source'),
                    dp.c.deployed_block.label('deployed_block'),
                ).where(
                    dp.c.chain_id == 1,
                    dp.c.contract_address == '0xabc',
                ),
                select(
                    literal(1).label('source'),
                    ce.c.block_number.label('deployed_block'),
                ).where(
                    ce.c.chain_id == 1,
                    ce.c.contract_address == '0xabc',
                    ce.c.event_name == 'Initialized',
                    func.JSONExtractUInt(ce.c.decoded, 'version') == 1,
                ),
            ).subquery('dep_union')
            first_blk = (
                await conn.execute(
                    select(u_sub.c.deployed_block)
                    .order_by(u_sub.c.source, u_sub.c.deployed_block)
                    .limit(1),
                    execution_options=seq_opts,
                )
            ).scalar()
            assert first_blk == 99
    finally:
        await _drop(engine, bt_name)
        await _drop(engine, ce_name)
        await _drop(engine, dp_name)
        await engine.dispose()

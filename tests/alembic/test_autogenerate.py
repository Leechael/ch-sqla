from enum import Enum
from io import StringIO
from uuid import uuid4

import pytest
from alembic import op
from alembic.autogenerate.api import compare_metadata
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import (
    Column, MetaData, column, exc, func, inspect, literal, select, table,
    text
)
from sqlalchemy.sql.ddl import CreateTable

import clickhouse_sqlalchemy
from clickhouse_sqlalchemy import Table, engines, types
from clickhouse_sqlalchemy.exceptions import DatabaseException
from clickhouse_sqlalchemy.sql import ddl
from tests.config import database
from tests.session import native_engine, system_native_session
from tests.testcase import quote_identifier
from ._helpers import render_table


def _reset_database():
    quoted = quote_identifier(database)
    system_native_session.execute(
        text('DROP DATABASE IF EXISTS {}'.format(quoted))
    )
    system_native_session.execute(text('CREATE DATABASE {}'.format(quoted)))


def _compare(metadata, **opts):
    with native_engine.connect() as connection:
        context = MigrationContext.configure(
            connection,
            opts={'target_metadata': metadata, **opts}
        )
        return compare_metadata(context, metadata)


def _create(table):
    with native_engine.begin() as connection:
        connection.execute(CreateTable(table))


def test_autogenerate_detects_new_clickhouse_table():
    _reset_database()
    metadata = MetaData()
    table = Table(
        'auto_events',
        metadata,
        Column('id', types.UInt64, nullable=False),
        engines.MergeTree(order_by='id'),
        clickhouse_cluster='cluster1'
    )

    diffs = _compare(metadata)
    rendered = render_table(table)

    assert len(diffs) == 1
    assert diffs[0][0] == 'add_table'
    assert diffs[0][1].name == 'auto_events'
    assert 'clickhouse_sqlalchemy.types.UInt64()' in rendered
    assert "clickhouse_sqlalchemy.engines.MergeTree(order_by='id')" in rendered
    assert "clickhouse_cluster='cluster1'" in rendered


def test_autogenerate_has_no_diff_for_matching_table():
    _reset_database()
    metadata = MetaData()
    table = Table(
        'auto_events',
        metadata,
        Column('id', types.UInt64, nullable=False),
        engines.Memory()
    )
    _create(table)

    assert _compare(metadata) == []


def test_autogenerate_detects_added_clickhouse_column():
    _reset_database()
    existing = MetaData()
    Table(
        'auto_events',
        existing,
        Column('id', types.UInt64, nullable=False),
        engines.Memory()
    )
    _create(existing.tables['auto_events'])

    target = MetaData()
    Table(
        'auto_events',
        target,
        Column('id', types.UInt64, nullable=False),
        Column('name', types.String, nullable=False),
        engines.Memory()
    )

    diffs = _compare(target)

    assert len(diffs) == 1
    assert diffs[0][0] == 'add_column'
    assert diffs[0][3].name == 'name'
    assert isinstance(diffs[0][3].type, types.String)


def _migration_sql(operation, *args, **kwargs):
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={'as_sql': True, 'output_buffer': output}
    )
    with Operations.context(context):
        getattr(op, operation)(*args, **kwargs)
    return output.getvalue()


@pytest.mark.parametrize('cluster,quoted_cluster', [
    ('cluster1', 'cluster1'),
    ('eu-west', '"eu-west"'),
    ('analytics"west', '"analytics""west"'),
])
def test_add_column_on_cluster(cluster, quoted_cluster):
    column = Column(
        'name', types.String,
        clickhouse_cluster=cluster, clickhouse_after=text('id')
    )
    assert _migration_sql(
        'add_column_if_not_exists', 'events', column, schema='analytics'
    ) == (
        f'ALTER TABLE analytics.events ON CLUSTER {quoted_cluster} '
        'ADD COLUMN IF NOT EXISTS name String AFTER id;\n\n'
    )


def test_add_column_does_not_infer_cluster_from_table():
    table = Table(
        'events', MetaData(), Column('id', types.UInt64),
        Column('name', types.String, clickhouse_after=text('id')),
        engines.Memory(), schema='analytics', clickhouse_cluster='cluster1'
    )
    assert _migration_sql(
        'add_column', 'events', table.c.name, schema='analytics'
    ) == 'ALTER TABLE analytics.events ADD COLUMN name String AFTER id;\n\n'


def test_add_column_if_not_exists_without_cluster():
    assert _migration_sql(
        'add_column_if_not_exists', 'events', Column('name', types.String)
    ) == 'ALTER TABLE events ADD COLUMN IF NOT EXISTS name String;\n\n'


def test_drop_column_if_exists():
    assert _migration_sql(
        'drop_column_if_exists', 'events', 'old-value', schema='analytics'
    ) == 'ALTER TABLE analytics.events DROP COLUMN IF EXISTS "old-value";\n\n'


def test_alter_table_adds_guarded_columns_in_one_statement():
    assert _migration_sql(
        'alter_clickhouse_table', 'events',
        ddl.AddColumn(Column('status', types.String, server_default=''),
                      if_not_exists=True),
        ddl.AddColumn(Column('payload', types.String,
                             clickhouse_codec=func.ZSTD(3),
                             clickhouse_after=column('status')),
                      if_not_exists=True),
        schema='analytics', on_cluster='eu-west'
    ) == (
        'ALTER TABLE analytics.events ON CLUSTER "eu-west" '
        "ADD COLUMN IF NOT EXISTS status String DEFAULT '', "
        'ADD COLUMN IF NOT EXISTS payload String CODEC(ZSTD(3)) '
        'AFTER status;\n\n'
    )


def test_alter_table_drops_guarded_columns_in_one_statement():
    assert _migration_sql(
        'alter_clickhouse_table', 'events',
        ddl.DropColumn('payload', if_exists=True),
        ddl.DropColumn('status-value', if_exists=True)
    ) == (
        'ALTER TABLE events DROP COLUMN IF EXISTS payload, '
        'DROP COLUMN IF EXISTS "status-value";\n\n'
    )


def test_alter_table_guarded_columns_can_be_retried_with_data():
    _reset_database()
    events = Table(
        'events', MetaData(), Column('id', types.UInt64),
        engines.MergeTree(order_by='id')
    )
    _create(events)

    with native_engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        connection.execute(events.insert(), [{'id': 1}])
        for _ in range(2):
            operations.alter_clickhouse_table(
                'events',
                ddl.AddColumn(
                    Column('status', types.String, server_default=''),
                    if_not_exists=True
                ),
                ddl.AddColumn(Column('payload', types.String,
                                     clickhouse_codec=func.ZSTD(3)),
                              if_not_exists=True)
            )
        assert connection.execute(
            select(events.c.id, column('status'), column('payload'))
        ).one() == (1, '', '')

        for _ in range(2):
            operations.alter_clickhouse_table(
                'events', ddl.DropColumn('payload', if_exists=True),
                ddl.DropColumn('status', if_exists=True)
            )
        assert connection.execute(select(events.c.id)).scalars().all() == [1]
        assert [col['name'] for col in inspect(connection).get_columns(
            'events'
        )] == ['id']


class AuthzDecision(Enum):
    none = 0
    allow = 1
    deny = 2


def test_alter_column_combines_type_and_default():
    assert _migration_sql(
        'alter_column', 'events', 'authz-decision', schema='analytics',
        type_=types.Enum8(AuthzDecision), server_default='none'
    ) == (
        'ALTER TABLE analytics.events MODIFY COLUMN "authz-decision" '
        "Enum8('none' = 0, 'allow' = 1, 'deny' = 2) DEFAULT 'none';\n\n"
    )


def test_alter_column_type_only():
    assert _migration_sql(
        'alter_column', 'events', 'value', type_=types.Decimal(30, 8)
    ) == 'ALTER TABLE events MODIFY COLUMN value Decimal(30, 8);\n\n'


@pytest.mark.parametrize('default, clause', [
    (literal(1) + 2, 'DEFAULT 1 + 2'), (None, 'REMOVE DEFAULT')
])
def test_alter_column_default_only(default, clause):
    assert _migration_sql(
        'alter_column', 'events', 'value', server_default=default
    ) == f'ALTER TABLE events MODIFY COLUMN value {clause};\n\n'


def test_alter_column_enum_and_default_executes():
    _reset_database()
    old_decision = Enum('OldDecision', {'allow': 1, 'deny': 2})
    table = Table(
        'events', MetaData(), Column('id', types.UInt64),
        Column('decision', types.Enum8(old_decision),
               server_default=literal('allow')),
        engines.MergeTree(order_by='id')
    )
    _create(table)

    with native_engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        operations.alter_column(
            'events', 'decision', type_=types.Enum8(AuthzDecision),
            server_default='none'
        )
        connection.execute(table.insert(), [{'id': 1}])
        assert connection.execute(
            select(column('decision')).select_from(table)
            .where(table.c.id == 1)
        ).scalar_one() == 'none'


def test_create_table_and_add_column_string_server_default():
    t = Table(
        'events', MetaData(),
        Column('id', types.UInt64),
        Column('status', types.String, server_default='none'),
        engines.MergeTree(order_by='id'),
    )
    ddl_sql = str(CreateTable(t).compile(native_engine))
    assert "status String DEFAULT 'none'" in ddl_sql
    assert _migration_sql(
        'add_column', 'events',
        Column('status', types.String, server_default='none')
    ) == "ALTER TABLE events ADD COLUMN status String DEFAULT 'none';\n\n"


def test_alter_column_expression_server_default_executes():
    _reset_database()
    events = Table(
        'events', MetaData(),
        Column('id', types.UInt64),
        Column('next_id', types.UInt64),
        engines.MergeTree(order_by='id'),
    )
    assert _migration_sql(
        'alter_column', 'events', 'next_id',
        server_default=events.c.id + 1
    ) == 'ALTER TABLE events MODIFY COLUMN next_id DEFAULT id + 1;\n\n'

    _create(events)
    with native_engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        operations.alter_column(
            'events', 'next_id', server_default=events.c.id + 1
        )
        connection.execute(events.insert(), [{'id': 41}])
        assert connection.execute(
            select(events.c.next_id).where(events.c.id == 41)
        ).scalar_one() == 42


def test_alter_column_narrow_enum_and_remove_default_executes():
    _reset_database()
    old_decision = Enum('OldDecision', {'allow': 1, 'deny': 2})
    modify_sql = str(ddl.AlterTable(
        table('events'),
        ddl.ModifyColumn(
            'decision', type_=types.Enum8(old_decision), server_default=None
        ),
    ).compile(native_engine))
    assert modify_sql == (
        'ALTER TABLE events MODIFY COLUMN decision REMOVE DEFAULT, '
        "MODIFY COLUMN decision Enum8('allow' = 1, 'deny' = 2)"
    )
    assert _migration_sql(
        'alter_column', 'events', 'decision',
        type_=types.Enum8(old_decision), server_default=None
    ) == (
        'ALTER TABLE events MODIFY COLUMN decision REMOVE DEFAULT;\n\n'
        "ALTER TABLE events MODIFY COLUMN decision "
        "Enum8('allow' = 1, 'deny' = 2);\n\n"
    )

    events = Table(
        'events', MetaData(),
        Column('id', types.UInt64),
        Column('decision', types.Enum8(AuthzDecision),
               server_default='none'),
        Column('note', types.String, server_default='empty'),
        engines.MergeTree(order_by='id'),
    )
    _create(events)

    with native_engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        operations.alter_column(
            'events', 'decision', type_=types.Enum8(old_decision),
            server_default=None
        )
        operations.alter_column('events', 'note', server_default=None)
        connection.execute(
            events.insert(), [{'id': 1, 'decision': 'allow'}]
        )
        row = connection.execute(
            select(events.c.decision, events.c.note)
            .where(events.c.id == 1)
        ).one()
        assert row == (AuthzDecision.allow, '')


@pytest.mark.parametrize('kwargs,expected_type', [
    ({'existing_type': types.String, 'nullable': True}, 'Nullable(String)'),
    (
        {'existing_type': types.Nullable(types.String), 'nullable': False},
        'String'
    ),
    (
        {
            'existing_type': types.LowCardinality(types.String),
            'nullable': True
        },
        'LowCardinality(Nullable(String))'
    ),
    (
        {'type_': types.LowCardinality(types.String), 'nullable': True},
        'LowCardinality(Nullable(String))'
    ),
    (
        {
            'existing_type': types.LowCardinality(
                types.Nullable(types.String)
            ),
            'nullable': False
        },
        'LowCardinality(String)'
    ),
    ({'type_': types.Array(types.Int64), 'nullable': True}, 'Array(Int64)'),
])
def test_alter_column_nullable_compilation(kwargs, expected_type):
    assert _migration_sql(
        'alter_column', 'events', 'col', **kwargs
    ) == f'ALTER TABLE events MODIFY COLUMN col {expected_type};\n\n'


@pytest.mark.parametrize('kwargs', [
    {'nullable': True},
    {'nullable': False},
    {'existing_type': types.Array(types.Int64), 'nullable': True},
])
def test_alter_column_nullable_errors(kwargs):
    with pytest.raises(exc.CompileError):
        _migration_sql('alter_column', 'events', 'col', **kwargs)


def test_alter_column_nullable_executes():
    _reset_database()
    events = Table(
        'events', MetaData(),
        Column('id', types.UInt64),
        Column('name', types.String),
        Column('tag', types.LowCardinality(types.String)),
        engines.MergeTree(order_by='id'),
    )
    _create(events)

    with native_engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        operations.alter_column(
            'events', 'name', existing_type=types.String, nullable=True
        )
        operations.alter_column(
            'events', 'tag',
            type_=types.LowCardinality(types.String), nullable=True
        )
        connection.execute(
            events.insert(), [{'id': 1, 'name': None, 'tag': None}]
        )
        row = connection.execute(
            select(events.c.name, events.c.tag).where(events.c.id == 1)
        ).one()
        assert row == (None, None)

        connection.execute(text('TRUNCATE TABLE events'))
        operations.alter_column(
            'events', 'name',
            existing_type=types.Nullable(types.String), nullable=False,
            server_default=''
        )
        operations.alter_column(
            'events', 'tag',
            existing_type=types.LowCardinality(
                types.Nullable(types.String)
            ),
            nullable=False, server_default=''
        )
        cols = {
            c['name']: c['type']
            for c in inspect(connection).get_columns('events')
        }
        assert not isinstance(cols['name'], types.Nullable)
        assert not isinstance(cols['tag'].nested_type, types.Nullable)


def test_guarded_column_ops_support_on_cluster():
    assert _migration_sql(
        'add_column_if_not_exists', 'events',
        Column('status', types.String), schema='analytics',
        on_cluster='eu-west'
    ) == (
        'ALTER TABLE analytics.events ON CLUSTER "eu-west" '
        'ADD COLUMN IF NOT EXISTS status String;\n\n'
    )
    assert _migration_sql(
        'drop_column_if_exists', 'events', 'status',
        schema='analytics', on_cluster='eu-west'
    ) == (
        'ALTER TABLE analytics.events ON CLUSTER "eu-west" '
        'DROP COLUMN IF EXISTS status;\n\n'
    )


def test_create_materialized_view_validation():
    selectable = select(column('id'))
    target = table('target')
    engine = engines.MergeTree(order_by='id')

    with pytest.raises(TypeError, match='Table or table'):
        ddl.CreateMaterializedView(
            table('mv'), selectable=selectable, to='target_str'
        )
    with pytest.raises(TypeError, match='Table or table'):
        _migration_sql(
            'create_materialized_view', 'mv', selectable, to='target_str'
        )
    with pytest.raises(TypeError, match='SELECT'):
        ddl.CreateMaterializedView(
            table('mv'), selectable='SELECT 1', to=target
        )
    with pytest.raises(ValueError, match='exactly one of to or engine'):
        ddl.CreateMaterializedView(table('mv'), selectable=selectable)
    with pytest.raises(ValueError, match='exactly one of to or engine'):
        ddl.CreateMaterializedView(
            table('mv'), selectable=selectable, to=target, engine=engine
        )
    with pytest.raises(ValueError, match='POPULATE is not supported with TO'):
        ddl.CreateMaterializedView(
            table('mv'), selectable=selectable, to=target, populate=True
        )


def test_typed_view_operations():
    from clickhouse_sqlalchemy.alembic.operations import (
        CreateMaterializedViewOp, CreateViewOp, DropViewOp
    )

    selectable = select(column('id').label('id'))
    create_op = CreateViewOp(
        'events_v', selectable, schema='analytics',
        if_not_exists=True, on_cluster='eu-west'
    )
    rev = create_op.reverse()
    assert isinstance(rev, DropViewOp)
    assert rev.name == 'events_v'
    assert rev.schema == 'analytics'
    assert rev.on_cluster == 'eu-west'

    output = StringIO()
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={'as_sql': True, 'output_buffer': output}
    )
    operations = Operations(context)
    operations.invoke(create_op)
    operations.invoke(CreateMaterializedViewOp(
        'events_mv', selectable, to=table('target', schema='analytics'),
        schema='analytics', if_not_exists=True, on_cluster='eu-west'
    ))
    operations.invoke(rev)
    sql = output.getvalue()
    assert 'CREATE VIEW IF NOT EXISTS analytics.events_v' in sql
    assert 'CREATE MATERIALIZED VIEW IF NOT EXISTS analytics.events_mv' in sql
    assert 'DROP VIEW analytics.events_v ON CLUSTER "eu-west"' in sql


@pytest.mark.parametrize('bad_name', ['', None, 123])
def test_skipping_index_and_index_ops_validate_names(bad_name):
    with pytest.raises(ValueError):
        ddl.SkippingIndex(bad_name, 'id', 'minmax', granularity=1)
    with pytest.raises(ValueError):
        ddl.DropIndex(bad_name)
    with pytest.raises(ValueError):
        ddl.MaterializeIndex(bad_name)


def test_add_index_requires_skipping_index():
    with pytest.raises(TypeError, match='SkippingIndex'):
        ddl.AddIndex('not_an_index')


def test_drop_table_sync_preserves_if_exists():
    assert _migration_sql(
        'drop_table', 'events', schema='analytics', if_exists=True,
        clickhouse_sync=True, clickhouse_cluster='us-west'
    ) == 'DROP TABLE IF EXISTS analytics.events ON CLUSTER "us-west" SYNC;\n\n'


def test_exchange_tables_is_one_statement():
    assert _migration_sql(
        'exchange_tables', 'live-events', 'staging-events', schema='analytics',
        on_cluster='us-west'
    ) == (
        'EXCHANGE TABLES analytics."live-events" '
        'AND analytics."staging-events" ON CLUSTER "us-west";\n\n'
    )


def _require_keeper(connection):
    keeper = table('zookeeper', column('path'), schema='system')
    try:
        connection.execute(
            select(keeper.c.path).where(keeper.c.path == '/').limit(1)
        ).first()
    except DatabaseException as error:
        if getattr(error.orig, 'code', None) not in (60, 139):
            raise
        pytest.skip('ClickHouse Keeper is not configured')


def test_exchange_and_sync_drop_reuses_replicated_keeper_path():
    _reset_database()
    prefix = f'/ch-sqla-tests/{uuid4().hex}'

    with native_engine.begin() as connection:
        _require_keeper(connection)
        operations = Operations(MigrationContext.configure(connection))

        def create(name, suffix):
            return operations.create_table(
                name, Column('id', types.UInt64),
                engines.ReplicatedMergeTree(
                    f'{prefix}/{suffix}', 'local', order_by='id'
                )
            )

        def drop(name):
            operations.drop_table(name, if_exists=True, clickhouse_sync=True)

        def ids(name):
            target = table(name, column('id', types.UInt64))
            return connection.execute(select(target.c.id)).scalars().all()

        try:
            live = create('live_events', 'live')
            staging = create('staging_events', 'staging')
            connection.execute(live.insert(), [{'id': 1}])
            connection.execute(staging.insert(), [{'id': 2}])
            assert (ids('live_events'), ids('staging_events')) == ([1], [2])

            operations.exchange_tables('live_events', 'staging_events')
            assert (ids('live_events'), ids('staging_events')) == ([2], [1])
            operations.exchange_tables('live_events', 'staging_events')
            assert (ids('live_events'), ids('staging_events')) == ([1], [2])

            drop('staging_events')
            drop('staging_events')
            staging = create('staging_events', 'staging')
            connection.execute(staging.insert(), [{'id': 3}])
            operations.exchange_tables('live_events', 'staging_events')
            assert (ids('live_events'), ids('staging_events')) == ([3], [1])
        finally:
            drop('live_events')
            drop('staging_events')


def test_create_and_drop_view_compile():
    source = table('events', column('id'), schema='analytics')
    assert _migration_sql(
        'create_view', 'billing-records', select(source.c.id),
        schema='analytics', if_not_exists=True, on_cluster='us-west'
    ) == (
        'CREATE VIEW IF NOT EXISTS analytics."billing-records" '
        'ON CLUSTER "us-west" AS SELECT analytics.events.id \n'
        'FROM analytics.events;\n\n'
    )
    assert _migration_sql(
        'drop_view', 'billing-records', schema='analytics', if_exists=True
    ) == 'DROP VIEW IF EXISTS analytics."billing-records";\n\n'


def test_create_materialized_view_with_inferred_columns_compiles():
    source = table('billing_records', column('instance_id'), column('hour'))
    selectable = select(source.c.instance_id, source.c.hour)
    assert ' '.join(_migration_sql(
        'create_materialized_view', 'billing_hourly_summary', selectable,
        engine=engines.ReplicatedSummingMergeTree(
            partition_by=func.toYYYYMM(column('hour')),
            order_by=('instance_id', 'hour')
        ), if_not_exists=True
    ).split()) == (
        'CREATE MATERIALIZED VIEW IF NOT EXISTS billing_hourly_summary '
        'ENGINE = ReplicatedSummingMergeTree() PARTITION BY toYYYYMM(hour) '
        'ORDER BY (instance_id, hour) AS SELECT billing_records.instance_id, '
        'billing_records.hour FROM billing_records;'
    )


def test_create_materialized_view_qualified_target_compiles():
    source = table('events', column('id'))
    target = table('event-log', schema='archive')
    assert ' '.join(_migration_sql(
        'create_materialized_view', 'events-mv', select(source.c.id),
        to=target, schema='analytics', if_not_exists=True
    ).split()) == (
        'CREATE MATERIALIZED VIEW IF NOT EXISTS analytics."events-mv" '
        'TO archive."event-log" AS SELECT events.id FROM events;'
    )


def test_materialized_view_backfill_is_not_repeated():
    _reset_database()
    source = Table(
        'events', MetaData(), Column('id', types.UInt64),
        engines.MergeTree(order_by='id')
    )
    target = Table(
        'event_log', MetaData(), Column('id', types.UInt64),
        engines.MergeTree(order_by='id'), schema=database
    )
    _create(source)
    _create(target)
    selectable = select(source.c.id).where(source.c.id > 0)

    with native_engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        connection.execute(source.insert(), [{'id': 0}, {'id': 1}])
        operations.create_view('positive_events', selectable)
        view = table('positive_events', column('id'))
        assert connection.execute(select(view.c.id)).scalars().all() == [1]
        connection.execute(target.insert().from_select(['id'], selectable))

        for _ in range(2):
            operations.create_materialized_view(
                'events_mv', selectable, to=target, if_not_exists=True
            )
        connection.execute(source.insert(), [{'id': 2}])
        assert connection.execute(
            select(target.c.id).order_by(target.c.id)
        ).scalars().all() == [1, 2]

        for _ in range(2):
            operations.drop_view('events_mv', if_exists=True)
            operations.drop_view('positive_events', if_exists=True)
        connection.execute(source.insert(), [{'id': 3}])
        assert connection.execute(
            select(target.c.id).order_by(target.c.id)
        ).scalars().all() == [1, 2]


def test_replicated_materialized_view_infers_columns_and_drops_synchronously():
    _reset_database()
    source = Table(
        'billing_records', MetaData(), Column('instance_id', types.UInt64),
        Column('hour', types.DateTime, server_default=func.now()),
        Column('total', types.UInt64),
        engines.MergeTree(order_by='instance_id')
    )
    _create(source)
    view = table('billing_hourly_summary', column('instance_id'),
                 column('hour'), column('total'))
    selectable = select(
        source.c.instance_id, source.c.hour,
        func.sum(source.c.total).label('total')
    ).group_by(source.c.instance_id, source.c.hour)

    with native_engine.begin() as connection:
        _require_keeper(connection)
        operations = Operations(MigrationContext.configure(connection))
        try:
            operations.create_materialized_view(
                view.name, selectable,
                engine=engines.ReplicatedSummingMergeTree(
                    partition_by=func.toYYYYMM(view.c.hour),
                    order_by=('instance_id', 'hour')
                )
            )
            connection.execute(source.insert(), [
                {'instance_id': 1, 'total': 3}, {'instance_id': 1, 'total': 4}
            ])
            assert connection.execute(
                select(view.c.instance_id, view.c.total)
            ).one() == (1, 7)
        finally:
            operations.drop_table(
                view.name, if_exists=True, clickhouse_sync=True
            )
        operations.drop_table(view.name, if_exists=True, clickhouse_sync=True)
        assert view.name not in inspect(connection).get_view_names()


def test_create_table_contains_inline_skipping_index():
    sql = ' '.join(_migration_sql(
        'create_table', 'files', Column('id', types.UInt64),
        Column('checksum', types.String), engines.MergeTree(order_by='id'),
        ddl.SkippingIndex('checksum_bloom_idx', 'checksum', 'bloom_filter',
                          granularity=1),
        if_not_exists=True
    ).split())
    assert sql == (
        'CREATE TABLE IF NOT EXISTS files ( id UInt64, checksum String, '
        'INDEX checksum_bloom_idx checksum TYPE bloom_filter GRANULARITY 1 '
        ') ENGINE = MergeTree() ORDER BY id;'
    )


def test_alter_skipping_indexes_compiles_ordered_actions():
    assert _migration_sql(
        'alter_clickhouse_table', 'files',
        ddl.AddIndex(ddl.SkippingIndex('check-sum', 'checksum', 'bloom_filter',
                                       granularity=1), if_not_exists=True),
        ddl.AddIndex(ddl.SkippingIndex(
            'set_idx', 'id', 'set', type_args=(1000,), granularity=1
        ), if_not_exists=True),
        ddl.MaterializeIndex('check-sum'),
        ddl.DropIndex('old_idx', if_exists=True),
    ) == (
        'ALTER TABLE files ADD INDEX IF NOT EXISTS "check-sum" checksum '
        'TYPE bloom_filter GRANULARITY 1, ADD INDEX IF NOT EXISTS set_idx '
        'id TYPE set(1000) GRANULARITY 1, MATERIALIZE INDEX "check-sum", '
        'DROP INDEX IF EXISTS old_idx;\n\n'
    )


def test_skipping_indexes_can_be_materialized_and_dropped_with_existing_data():
    _reset_database()
    indexes = table('data_skipping_indices', column('name'), column('table'),
                    column('database'), column('data_compressed_bytes'),
                    schema='system')
    with native_engine.begin() as connection:
        options = connection.get_execution_options()
        connection.execution_options(settings={
            **options.get('settings', {}), 'mutations_sync': 1
        })
        operations = Operations(MigrationContext.configure(connection))
        files = operations.create_table(
            'files', Column('id', types.UInt64),
            Column('checksum', types.String), engines.MergeTree(order_by='id'),
            ddl.SkippingIndex('checksum_bloom_idx', 'checksum',
                              'bloom_filter', granularity=1)
        )
        connection.execute(files.insert(), [{'id': 1, 'checksum': 'abc'}])
        for _ in range(2):
            operations.alter_clickhouse_table(
                'files', ddl.AddIndex(ddl.SkippingIndex(
                    'id_minmax_idx', files.c.id, 'minmax', granularity=1
                ), if_not_exists=True), ddl.AddIndex(ddl.SkippingIndex(
                    'id_set_idx', files.c.id, 'set', type_args=(1000,),
                    granularity=1
                ), if_not_exists=True)
            )
        operations.alter_clickhouse_table(
            'files', ddl.MaterializeIndex('id_minmax_idx'),
            ddl.MaterializeIndex('id_set_idx')
        )
        statement = select(
            indexes.c.name, indexes.c.data_compressed_bytes
        ).where(indexes.c.table == 'files', indexes.c.database == database)
        found = dict(connection.execute(statement).all())
        assert found.keys() == {
            'checksum_bloom_idx', 'id_minmax_idx', 'id_set_idx'
        }
        assert all(size > 0 for size in found.values())

        for _ in range(2):
            operations.alter_clickhouse_table(
                'files', ddl.DropIndex('id_minmax_idx', if_exists=True),
                ddl.DropIndex('id_set_idx', if_exists=True)
            )
        assert [row.name for row in connection.execute(statement)] == [
            'checksum_bloom_idx'
        ]
        assert connection.scalar(select(files.c.checksum)) == 'abc'


def test_autogenerate_detects_type_change_when_compare_type_enabled():
    _reset_database()
    existing = MetaData()
    Table(
        'auto_events',
        existing,
        Column('id', types.UInt64, nullable=False),
        engines.Memory()
    )
    _create(existing.tables['auto_events'])

    target = MetaData()
    Table(
        'auto_events',
        target,
        Column('id', types.String, nullable=False),
        engines.Memory()
    )

    diffs = _compare(target, compare_type=True)

    assert len(diffs) == 1
    assert diffs[0][0][0] == 'modify_type'
    assert diffs[0][0][3] == 'id'
    assert isinstance(diffs[0][0][5], types.UInt64)
    assert isinstance(diffs[0][0][6], types.String)


def test_rendered_create_table_migration_executes_and_reflects():
    _reset_database()
    metadata = MetaData()
    table = Table(
        'smoke_events',
        metadata,
        Column('id', types.UInt64, nullable=False),
        Column('created_at', types.DateTime64(3), nullable=False),
        Column('name', types.LowCardinality(types.Nullable(types.String))),
        Column('scores', types.Array(types.UInt32)),
        Column('props', types.Map(types.String, types.UInt64)),
        engines.MergeTree(
            partition_by=text('toYYYYMM(created_at)'),
            order_by='id',
            index_granularity=8192
        )
    )
    rendered = render_table(table)

    with native_engine.begin() as connection:
        context = MigrationContext.configure(connection)
        namespace = {
            'op': Operations(context),
            'sa': __import__('sqlalchemy'),
            'clickhouse_sqlalchemy': clickhouse_sqlalchemy,
        }
        exec('def upgrade():\n' + rendered, namespace)
        namespace['upgrade']()

        reflected = Table(
            'smoke_events',
            MetaData(),
            autoload_with=connection
        )

        assert 'smoke_events' in inspect(connection).get_table_names()
        assert set(reflected.c.keys()) == {
            'id', 'created_at', 'name', 'scores', 'props'
        }
        assert isinstance(reflected.c.id.type, types.UInt64)
        assert isinstance(reflected.engine, engines.MergeTree)

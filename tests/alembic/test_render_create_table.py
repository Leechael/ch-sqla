from io import StringIO

import warnings

import pytest
import sqlalchemy as sa
from sqlalchemy import Column, MetaData, func, text
from sqlalchemy.sql.ddl import CreateTable
from alembic.operations import Operations
from alembic.operations.ops import CreateTableOp
from alembic.runtime.migration import MigrationContext

import clickhouse_sqlalchemy
from clickhouse_sqlalchemy import Table, engines, types
from clickhouse_sqlalchemy.sql import ddl
from clickhouse_sqlalchemy.drivers.base import clickhouse_dialect
from ._helpers import (
    assert_migration_python_compiles, render_ops, render_table
)


def _table(engine, *columns, **kwargs):
    metadata = MetaData()
    base_columns = [
        Column('id', types.UInt64),
        Column('dt', types.DateTime),
        Column('sign', types.Int8),
        Column('version', types.UInt64),
        Column('value', types.UInt64),
    ]
    return Table(
        'events',
        metadata,
        *(base_columns + list(columns) + [engine]),
        **kwargs
    )


ENGINE_CASES = [
    (engines.Memory(), 'clickhouse_sqlalchemy.engines.Memory()'),
    (engines.Log(), 'clickhouse_sqlalchemy.engines.Log()'),
    (engines.TinyLog(), 'clickhouse_sqlalchemy.engines.TinyLog()'),
    (engines.MergeTree(order_by='id'),
     "clickhouse_sqlalchemy.engines.MergeTree(order_by='id')"),
    (engines.MergeTree(
        partition_by=text('toYYYYMM(dt)'),
        order_by=('id', 'dt'),
        primary_key='id',
        sample_by='id',
        ttl=text('dt + INTERVAL 1 DAY'),
        index_granularity=8192
    ),
     "clickhouse_sqlalchemy.engines.MergeTree("
     "partition_by=sa.text('toYYYYMM(dt)'), "
     "order_by=('id', 'dt',), primary_key='id', sample_by='id', "
     "ttl=sa.text('dt + INTERVAL 1 DAY'), index_granularity=8192)"),
    (engines.ReplacingMergeTree(version='version', order_by='id'),
     "clickhouse_sqlalchemy.engines.ReplacingMergeTree("
     "version='version', order_by='id')"),
    (engines.SummingMergeTree(columns=('value',), order_by='id'),
     "clickhouse_sqlalchemy.engines.SummingMergeTree("
     "columns='value', order_by='id')"),
    (engines.AggregatingMergeTree(order_by='id'),
     "clickhouse_sqlalchemy.engines.AggregatingMergeTree(order_by='id')"),
    (engines.CollapsingMergeTree('sign', order_by='id'),
     "clickhouse_sqlalchemy.engines.CollapsingMergeTree("
     "'sign', order_by='id')"),
    (engines.VersionedCollapsingMergeTree('sign', 'version', order_by='id'),
     "clickhouse_sqlalchemy.engines.VersionedCollapsingMergeTree("
     "'sign', 'version', order_by='id')"),
    (engines.ReplicatedMergeTree('/clickhouse/{shard}', '{replica}',
                                 order_by='id'),
     "clickhouse_sqlalchemy.engines.ReplicatedMergeTree("
     "'/clickhouse/{shard}', '{replica}', order_by='id')"),
    (engines.Distributed('cluster', 'db', 'events', 'rand()'),
     "clickhouse_sqlalchemy.engines.Distributed("
     "'cluster', 'db', 'events', 'rand()')"),
    (engines.Buffer('db', 'events', 1, 2, 3, 4, 5, 6, 7),
     "clickhouse_sqlalchemy.engines.Buffer("
     "'db', 'events', 1, 2, 3, 4, 5, 6, 7)"),
]


@pytest.mark.parametrize(
    'engine,expected',
    ENGINE_CASES,
    ids=[case[0].__class__.__name__ for case in ENGINE_CASES]
)
def test_create_table_renders_clickhouse_engines(engine, expected):
    rendered = render_table(_table(engine))

    assert expected in rendered
    assert '{}()'.format(engine.__class__.__name__) not in rendered or (
        expected.endswith('{}()'.format(engine.__class__.__name__))
    )
    assert_migration_python_compiles(rendered)


@pytest.mark.parametrize('engine_cls,kwargs,expected', [
    (engines.ReplicatedMergeTree, {}, "order_by='id'"),
    (engines.ReplicatedAggregatingMergeTree, {}, "order_by='id'"),
    (engines.ReplicatedCollapsingMergeTree,
     {'sign_col': 'sign'}, "sign_col='sign', order_by='id'"),
    (engines.ReplicatedVersionedCollapsingMergeTree,
     {'sign_col': 'sign', 'version_col': 'version'},
     "sign_col='sign', version_col='version', order_by='id'"),
    (engines.ReplicatedSummingMergeTree, {'columns': 'value'},
     "columns='value', order_by='id'"),
])
def test_create_table_renders_replicated_engine_defaults(
        engine_cls, kwargs, expected):
    rendered = render_table(_table(engine_cls(order_by='id', **kwargs)))
    assert f'engines.{engine_cls.__name__}({expected})' in rendered
    assert_migration_python_compiles(rendered)


@pytest.mark.parametrize('engine_cls,replica_args,sql_replica_args', [
    (engines.ReplacingMergeTree, (), ()),
    (engines.ReplicatedReplacingMergeTree, (), ()),
    (engines.ReplicatedReplacingMergeTree, ('/table/path', '{replica}'),
     ("'/table/path'", "'{replica}'")),
])
@pytest.mark.parametrize('column_args', [
    (), ('version',), ('version', 'deleted')
])
def test_replacing_engine_migration_ddl(
        engine_cls, replica_args, sql_replica_args, column_args):
    deleted = Column('deleted', types.UInt8)
    engine_kwargs = dict(zip(('version', 'is_deleted'), column_args))
    if 'is_deleted' in engine_kwargs:
        engine_kwargs['is_deleted'] = deleted
    engine = engine_cls(*replica_args, order_by='id', **engine_kwargs)
    table = _table(engine, deleted)
    rendered = render_table(table)
    engine_call = '{}({})'.format(
        engine_cls.__name__, ', '.join(sql_replica_args + column_args)
    )
    expected = 'ENGINE = ' + engine_call + '\n'
    ddl = str(CreateTable(table).compile(dialect=clickhouse_dialect))
    assert expected in ddl

    output = StringIO()
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={'as_sql': True, 'output_buffer': output}
    )
    namespace = {
        'sa': sa, 'op': Operations(context),
        'clickhouse_sqlalchemy': clickhouse_sqlalchemy
    }
    exec('def upgrade():\n' + rendered, namespace)
    namespace['upgrade']()
    assert expected in output.getvalue()
    if not replica_args:
        assert 'None, None' not in rendered


def test_create_table_renders_column_attributes_and_table_options():
    table = _table(
        engines.MergeTree(order_by='id'),
        Column(
            'materialized_at',
            types.DateTime,
            clickhouse_materialized=func.now(),
            clickhouse_codec=('DoubleDelta', 'ZSTD'),
            comment='materialized timestamp'
        ),
        Column(
            'alias_id',
            types.UInt64,
            clickhouse_alias=text('id'),
            clickhouse_after=text('id')
        ),
        clickhouse_cluster='cluster1',
        schema='analytics',
        comment='events table',
        info={'owner': 'tests'}
    )

    rendered = render_table(table)
    ddl = str(CreateTable(table).compile(dialect=clickhouse_dialect))

    assert "schema='analytics'" in rendered
    assert "comment='events table'" in rendered
    assert "info={'owner': 'tests'}" in rendered
    assert "clickhouse_cluster='cluster1'" in rendered
    assert "clickhouse_materialized=sa.text('now()')" in rendered
    assert "clickhouse_alias=sa.text('id')" in rendered
    assert "clickhouse_after=sa.text('id')" in rendered
    assert "clickhouse_codec=('DoubleDelta', 'ZSTD')" in rendered
    assert 'ON CLUSTER cluster1' in ddl
    assert 'ENGINE = MergeTree()' in ddl
    assert_migration_python_compiles(rendered)


def test_create_table_renders_type_engine_and_cluster_together():
    table = _table(
        engines.MergeTree(order_by='id'),
        Column('payload', types.Nullable(types.LowCardinality(types.String))),
        clickhouse_cluster='cluster1'
    )

    rendered = render_table(table)

    assert (
        'clickhouse_sqlalchemy.types.Nullable('
        'clickhouse_sqlalchemy.types.LowCardinality('
        'clickhouse_sqlalchemy.types.String()))'
    ) in rendered
    assert "clickhouse_sqlalchemy.engines.MergeTree(order_by='id')" in rendered
    assert "clickhouse_cluster='cluster1'" in rendered
    assert (
        rendered.index('clickhouse_sqlalchemy.types.Nullable')
        < rendered.index('clickhouse_sqlalchemy.engines.MergeTree')
        < rendered.index('clickhouse_cluster')
    )
    assert_migration_python_compiles(rendered)


def test_create_table_renders_if_not_exists():
    table = _table(engines.Memory())
    op = CreateTableOp.from_table(table)
    op.if_not_exists = True

    rendered = render_ops(op)

    assert 'if_not_exists=True' in rendered
    assert_migration_python_compiles(rendered)


def test_create_table_renders_inline_skipping_indexes():
    payload = Column('payload', types.String)
    t = _table(
        engines.MergeTree(order_by='id'),
        payload,
        ddl.SkippingIndex(
            'payload_bloom_idx', 'payload', 'bloom_filter', granularity=1
        ),
        ddl.SkippingIndex(
            'id_set_idx', 'id', 'set', type_args=(1000,), granularity=2
        ),
        ddl.SkippingIndex(
            'payload_lower_idx', func.lower(payload), 'ngrambf_v1',
            type_args=(3, 256, 2, 0), granularity=1
        ),
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        rendered = render_table(t)

    assert not caught
    assert_migration_python_compiles(rendered)

    expected_ddl = str(CreateTable(t).compile(dialect=clickhouse_dialect))
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={'as_sql': True, 'output_buffer': output}
    )
    namespace = {
        'sa': sa, 'op': Operations(context),
        'clickhouse_sqlalchemy': clickhouse_sqlalchemy
    }
    exec('def upgrade():\n' + rendered, namespace)
    namespace['upgrade']()
    rendered_ddl = output.getvalue()

    for line in expected_ddl.splitlines():
        if line.strip().startswith('INDEX '):
            assert line.strip().rstrip(',') in rendered_ddl

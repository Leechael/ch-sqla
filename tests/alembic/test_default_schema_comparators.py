from io import StringIO

import pytest
from alembic import context as alembic_context
from alembic.autogenerate.api import AutogenContext, render_python_code
from alembic.autogenerate import comparators
from alembic.config import Config
from alembic.ddl.impl import DefaultImpl
from alembic.operations import Operations, ops
from alembic.operations.ops import CreateTableOp
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Column, MetaData
from sqlalchemy.sql.ddl import CreateTable

from clickhouse_sqlalchemy import Table, engines, types
from clickhouse_sqlalchemy.alembic import dialect
from clickhouse_sqlalchemy.alembic.comparators import compare_mat_view


def _registry_functions(dispatcher, target, qualifier):
    functions = []
    for key, registered in dispatcher._registry.items():
        if key[0] != target or key[1] != qualifier:
            continue
        for item in registered:
            if isinstance(item, tuple):
                fn, _subgroup = item
            else:
                fn = item
            functions.append(fn)
    return functions


def test_clickhouse_alembic_impl_imports_with_current_alembic():
    context = MigrationContext.configure(dialect_name='clickhouse')

    assert context.impl.__class__ is dialect.ClickHouseDialectImpl


def test_clickhouse_schema_comparator_keeps_default_table_comparator():
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={'target_metadata': MetaData()}
    )
    autogen_context = AutogenContext(context, metadata=MetaData())

    dispatcher = getattr(autogen_context, 'comparators', comparators)
    default_schema = _registry_functions(dispatcher, 'schema', 'default')
    clickhouse_schema = _registry_functions(dispatcher, 'schema', 'clickhouse')

    assert default_schema
    assert compare_mat_view in clickhouse_schema


def _version_table_ddl(context, version_table_pk):
    version = context._version
    ddl = str(CreateTable(version).compile(dialect=context.dialect))

    assert 'CREATE TABLE migration_db.schema_version' in ddl
    assert 'version_num String' in ddl
    assert 'dt DateTime DEFAULT now()' in ddl
    assert 'row_id UUID DEFAULT generateUUIDv4()' in ddl
    assert 'ORDER BY row_id\n' in ddl
    assert list(version.primary_key.columns.keys()) == (
        ['version_num'] if version_table_pk else []
    )
    return ddl


@pytest.mark.parametrize('version_table_pk', [True, False])
def test_version_table_uses_clickhouse_engine(version_table_pk):
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={
            'version_table': 'schema_version',
            'version_table_schema': 'migration_db',
            'version_table_pk': version_table_pk,
        },
    )

    ddl = _version_table_ddl(context, version_table_pk)
    assert 'ENGINE = ReplacingMergeTree(dt)' in ddl
    assert 'ON CLUSTER' not in ddl


@pytest.mark.parametrize('version_table_pk', [True, False])
@pytest.mark.parametrize('legacy', [False, True], ids=['current', 'legacy'])
@pytest.mark.parametrize('clustered', [False, True], ids=['local', 'cluster'])
def test_patch_alembic_version_table(
        monkeypatch, version_table_pk, legacy, clustered
):
    if legacy:
        monkeypatch.setattr(
            dialect.ClickHouseDialectImpl, 'version_table_impl',
            DefaultImpl.version_table_impl,
        )
    options = {}
    if clustered:
        options = {
            'cluster': 'migration_cluster',
            'table_path': '/clickhouse/migrations',
            'replica_name': '{replica}',
        }
    with EnvironmentContext(Config(), None) as environment:
        environment.configure(
            dialect_name='clickhouse',
            version_table='schema_version',
            version_table_schema='migration_db',
            version_table_pk=version_table_pk,
        )
        dialect.patch_alembic_version(alembic_context, **options)
        ddl = _version_table_ddl(environment.get_context(), version_table_pk)

    if clustered:
        assert ' ON CLUSTER migration_cluster' in ddl
        assert (
            "ENGINE = ReplicatedReplacingMergeTree("
            "'/clickhouse/migrations', '{replica}', dt)" in ddl
        )
    else:
        assert 'ON CLUSTER' not in ddl
        assert 'ENGINE = ReplacingMergeTree(dt)' in ddl


def test_create_table_autogenerate_renders_clickhouse_engine():
    metadata = MetaData()
    table = Table(
        'events',
        metadata,
        Column('id', types.UInt64),
        engines.MergeTree(order_by='id'),
        clickhouse_cluster='cluster1'
    )
    operation = CreateTableOp.from_table(table)
    context = MigrationContext.configure(dialect_name='clickhouse')

    rendered = render_python_code(
        ops.UpgradeOps([operation]),
        migration_context=context,
        user_module_prefix=None
    )

    assert "clickhouse_sqlalchemy.engines.MergeTree(order_by='id')" in rendered
    assert "clickhouse_cluster='cluster1'" in rendered
    assert (
        rendered.index("clickhouse_sqlalchemy.engines.MergeTree")
        < rendered.index("clickhouse_cluster")
    )


def test_create_table_operation_compiles_clickhouse_engine():
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name='clickhouse',
        opts={'as_sql': True, 'output_buffer': output}
    )

    Operations(context).create_table(
        'events',
        Column('id', types.UInt64),
        engines.MergeTree(order_by='id')
    )

    ddl = output.getvalue()
    assert 'CREATE TABLE events' in ddl
    assert 'ENGINE = MergeTree()' in ddl
    assert 'ORDER BY id' in ddl

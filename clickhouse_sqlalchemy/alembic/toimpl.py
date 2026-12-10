from alembic.ddl import base
from alembic.operations import Operations
from sqlalchemy import table
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.ddl import CreateColumn

from clickhouse_sqlalchemy.sql import ddl
from . import operations


@compiles(base.AddColumn, 'clickhouse')
def visit_add_column(element, compiler, **kw):
    column = element.column
    cluster = column.dialect_options['clickhouse']['cluster']
    action = ddl.AddColumn(
        column, if_not_exists=getattr(element, 'if_not_exists', False)
    )
    return compiler.process(ddl.AlterTable(
        table(element.table_name, schema=element.schema), action,
        on_cluster=cluster
    ))


@compiles(base.DropColumn, 'clickhouse')
def visit_drop_column(element, compiler, **kw):
    action = ddl.DropColumn(
        element.column.name, if_exists=getattr(element, 'if_exists', False)
    )
    return compiler.process(ddl.AlterTable(
        table(element.table_name, schema=element.schema), action
    ))


@Operations.implementation_for(operations.AlterClickHouseTableOp)
def alter_clickhouse_table(operations, operation):
    return operations.execute(ddl.AlterTable(
        table(operation.table_name, schema=operation.schema),
        *operation.actions, on_cluster=operation.on_cluster
    ))


@Operations.implementation_for(operations.AddColumnIfNotExistsOp)
def add_column_if_not_exists(operations, operation):
    column = operation.column
    on_cluster = (
        operation.on_cluster
        or column.dialect_options['clickhouse']['cluster']
    )
    return operations.execute(ddl.AlterTable(
        table(operation.table_name, schema=operation.schema),
        ddl.AddColumn(column, if_not_exists=True),
        on_cluster=on_cluster
    ))


@Operations.implementation_for(operations.DropColumnIfExistsOp)
def drop_column_if_exists(operations, operation):
    return operations.execute(ddl.AlterTable(
        table(operation.table_name, schema=operation.schema),
        ddl.DropColumn(operation.column_name, if_exists=True),
        on_cluster=operation.on_cluster
    ))


@Operations.implementation_for(operations.ExchangeTablesOp)
def exchange_tables(operations, operation):
    return operations.execute(ddl.ExchangeTables(
        table(operation.left_name, schema=operation.schema),
        table(operation.right_name, schema=operation.schema),
        on_cluster=operation.on_cluster
    ))


@Operations.implementation_for(operations.CreateViewOp)
def create_view(operations, operation):
    return operations.execute(ddl.CreateView(
        table(operation.name, schema=operation.schema), operation.selectable,
        if_not_exists=operation.if_not_exists,
        on_cluster=operation.on_cluster
    ))


@Operations.implementation_for(operations.DropViewOp)
def drop_view(operations, operation):
    return operations.execute(ddl.DropView(
        table(operation.name, schema=operation.schema),
        if_exists=operation.if_exists, on_cluster=operation.on_cluster
    ))


@Operations.implementation_for(operations.CreateMaterializedViewOp)
def create_materialized_view(operations, operation):
    return operations.execute(ddl.CreateMaterializedView(
        table(operation.name, schema=operation.schema),
        if_not_exists=operation.if_not_exists,
        selectable=operation.selectable, to=operation.to,
        engine=operation.engine, on_cluster=operation.on_cluster,
        populate=operation.populate
    ))


@Operations.implementation_for(operations.CreateMatViewOp)
def create_mat_view(operations, operation):
    impl = operations.impl
    ddl_compiler = impl.dialect.ddl_compiler(impl.dialect, None)

    text = 'CREATE MATERIALIZED VIEW '

    if operation.kwargs.get('if_not_exists'):
        text += 'IF NOT EXISTS '

    text += operation.name

    if operation.kwargs.get('on_cluster'):
        text += ' ON CLUSTER ' + operation.kwargs['on_cluster']

    text += ' (' + ', '.join(
        ddl_compiler.process(CreateColumn(c)) for c in operation.columns
    ) + ') '

    text += 'ENGINE = ' + operation.engine

    if operation.kwargs.get('populate'):
        text += ' POPULATE'

    text += ' AS ' + operation.selectable

    operations.execute(text)


@Operations.implementation_for(operations.CreateMatViewToTableOp)
def create_mat_view_to_table(operations, operation):
    text = 'CREATE MATERIALIZED VIEW '

    if operation.kwargs.get('if_not_exists'):
        text += 'IF NOT EXISTS '

    text += operation.name

    if operation.kwargs.get('on_cluster'):
        text += ' ON CLUSTER ' + operation.kwargs['on_cluster']

    text += ' TO ' + operation.inner_name

    if operation.kwargs.get('populate'):
        text += ' POPULATE'

    text += ' AS ' + operation.selectable

    operations.execute(text)


@Operations.implementation_for(operations.AttachMatViewOp)
def attach_mat_view(operations, operation):
    impl = operations.impl
    ddl_compiler = impl.dialect.ddl_compiler(impl.dialect, None)

    text = 'ATTACH MATERIALIZED VIEW '

    if operation.kwargs.get('if_not_exists'):
        text += 'IF NOT EXISTS '

    text += operation.name + ' '

    if operation.kwargs.get('on_cluster'):
        text += ' ON CLUSTER ' + operation.kwargs['on_cluster']

    text += ' (' + ', '.join(
        ddl_compiler.process(CreateColumn(c)) for c in operation.columns
    ) + ') '

    text += 'ENGINE = ' + operation.engine + ' AS ' + operation.selectable

    operations.execute(text)

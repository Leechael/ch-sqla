from alembic.ddl import base
from alembic.operations import Operations
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.ddl import CreateColumn

from . import operations


@compiles(base.AddColumn, 'clickhouse')
def visit_add_column(element, compiler, **kw):
    cluster = element.column.dialect_options['clickhouse']['cluster']
    table = base.alter_table(compiler, element.table_name, element.schema)
    if cluster:
        table += ' ON CLUSTER ' + compiler.preparer.quote(cluster)

    column = base.add_column(compiler, element.column, **kw)
    if getattr(element, 'if_not_exists', False):
        # Alembic 1.15's add_column() compiler helper has no guard argument.
        column = 'ADD COLUMN IF NOT EXISTS ' + column[len('ADD COLUMN '):]
    return f'{table} {column}'


@compiles(base.DropColumn, 'clickhouse')
def visit_drop_column(element, compiler, **kw):
    if not getattr(element, 'if_exists', False):
        return base.visit_drop_column(element, compiler, **kw)

    table = base.alter_table(compiler, element.table_name, element.schema)
    column = base.format_column_name(compiler, element.column.name)
    return f'{table} DROP COLUMN IF EXISTS {column}'


@Operations.implementation_for(operations.AddColumnIfNotExistsOp)
def add_column_if_not_exists(operations, operation):
    ddl = base.AddColumn(
        operation.table_name, operation.column, schema=operation.schema
    )
    ddl.if_not_exists = True
    return operations.execute(ddl)


@Operations.implementation_for(operations.DropColumnIfExistsOp)
def drop_column_if_exists(operations, operation):
    ddl = base.DropColumn(
        operation.table_name, operation.to_column(), schema=operation.schema
    )
    ddl.if_exists = True
    return operations.execute(ddl)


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

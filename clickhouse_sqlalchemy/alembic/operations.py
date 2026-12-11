from alembic.operations import Operations, MigrateOperation
from alembic.operations.ops import AddColumnOp, DropColumnOp, ExecuteSQLOp


@Operations.register_operation('alter_clickhouse_table')
class AlterClickHouseTableOp(MigrateOperation):
    def __init__(self, table_name, actions, schema, on_cluster):
        self.table_name = table_name
        self.actions = actions
        self.schema = schema
        self.on_cluster = on_cluster

    @classmethod
    def alter_clickhouse_table(cls, operations, table_name, *actions,
                               schema=None, on_cluster=None):
        """Apply ordered ClickHouse actions in one ALTER TABLE statement."""
        return operations.invoke(cls(table_name, actions, schema, on_cluster))


@Operations.register_operation('add_column_if_not_exists')
class AddColumnIfNotExistsOp(AddColumnOp):
    def __init__(self, table_name, column, *, schema=None, on_cluster=None,
                 **kw):
        super().__init__(table_name, column, schema=schema, **kw)
        self.on_cluster = on_cluster

    @classmethod
    def add_column_if_not_exists(cls, operations, table_name, column, *,
                                 schema=None, on_cluster=None):
        """Add a column if absent, including on Alembic 1.15."""
        return operations.invoke(
            cls(table_name, column, schema=schema, on_cluster=on_cluster)
        )


@Operations.register_operation('drop_column_if_exists')
class DropColumnIfExistsOp(DropColumnOp):
    def __init__(self, table_name, column_name, *, schema=None,
                 on_cluster=None, **kw):
        super().__init__(table_name, column_name, schema=schema, **kw)
        self.on_cluster = on_cluster

    @classmethod
    def drop_column_if_exists(cls, operations, table_name, column_name, *,
                              schema=None, on_cluster=None):
        """Drop a column if present (including on Alembic 1.15)."""
        return operations.invoke(
            cls(table_name, column_name, schema=schema, on_cluster=on_cluster)
        )


@Operations.register_operation('exchange_tables')
class ExchangeTablesOp(MigrateOperation):
    def __init__(self, left_name, right_name, schema, on_cluster):
        self.left_name = left_name
        self.right_name = right_name
        self.schema = schema
        self.on_cluster = on_cluster

    @classmethod
    def exchange_tables(cls, operations, left_name, right_name, *, schema=None,
                        on_cluster=None):
        """Atomically exchange two table names in ClickHouse."""
        return operations.invoke(
            cls(left_name, right_name, schema, on_cluster)
        )


@Operations.register_operation('create_view')
class CreateViewOp(MigrateOperation):
    def __init__(self, name, selectable, *, schema=None,
                 if_not_exists=False, on_cluster=None):
        self.name = name
        self.selectable = selectable
        self.schema = schema
        self.if_not_exists = if_not_exists
        self.on_cluster = on_cluster

    @classmethod
    def create_view(cls, operations, name, selectable, *, schema=None,
                    if_not_exists=False, on_cluster=None):
        """Create a ClickHouse view from a SQLAlchemy SELECT."""
        return operations.invoke(cls(
            name, selectable, schema=schema, if_not_exists=if_not_exists,
            on_cluster=on_cluster
        ))

    def reverse(self):
        return DropViewOp(
            self.name, schema=self.schema, on_cluster=self.on_cluster
        )


@Operations.register_operation('drop_view')
class DropViewOp(MigrateOperation):
    def __init__(self, name, *, schema=None, if_exists=False, on_cluster=None):
        self.name = name
        self.schema = schema
        self.if_exists = if_exists
        self.on_cluster = on_cluster

    @classmethod
    def drop_view(cls, operations, name, *, schema=None, if_exists=False,
                  on_cluster=None):
        """Drop a regular view or a materialized view with a TO target."""
        return operations.invoke(cls(
            name, schema=schema, if_exists=if_exists, on_cluster=on_cluster
        ))


@Operations.register_operation('create_materialized_view')
class CreateMaterializedViewOp(MigrateOperation):
    def __init__(self, name, selectable, *, to=None, engine=None, schema=None,
                 if_not_exists=False, on_cluster=None, populate=False):
        self.name = name
        self.selectable = selectable
        self.to = to
        self.engine = engine
        self.schema = schema
        self.if_not_exists = if_not_exists
        self.on_cluster = on_cluster
        self.populate = populate

    @classmethod
    def create_materialized_view(cls, operations, name, selectable, *, to=None,
                                 engine=None, schema=None, if_not_exists=False,
                                 on_cluster=None, populate=False):
        """Create a materialized view from a SELECT with inferred columns."""
        return operations.invoke(cls(
            name, selectable, to=to, engine=engine, schema=schema,
            if_not_exists=if_not_exists, on_cluster=on_cluster,
            populate=populate
        ))


@Operations.register_operation('create_mat_view')
class CreateMatViewOp(MigrateOperation):
    def __init__(self, name, selectable, engine, *columns, **kwargs):
        self.name = name
        self.selectable = selectable
        self.engine = engine
        self.columns = columns
        self.kwargs = kwargs

    @classmethod
    def create_mat_view(cls, operations, name, selectable, engine, *columns,
                        **kwargs):
        """Issue a "CREATE MATERIALIZED VIEW" instruction."""

        op = CreateMatViewOp(name, selectable, engine, *columns, **kwargs)
        return operations.invoke(op)

    def reverse(self):
        return DropMatViewOp(
            self.name, self.selectable, self.engine, *self.columns,
            **self.kwargs
        )


@Operations.register_operation('create_mat_view_to_table')
class CreateMatViewToTableOp(MigrateOperation):
    def __init__(self, name, selectable, inner_name, **kwargs):
        self.name = name
        self.selectable = selectable
        self.inner_name = inner_name
        self.kwargs = kwargs

    @classmethod
    def create_mat_view_to_table(cls, operations, name, selectable, inner_name,
                                 **kwargs):
        """Issue a "CREATE MATERIALIZED VIEW" instruction wit "TO" clause."""

        op = CreateMatViewToTableOp(name, selectable, inner_name, **kwargs)
        return operations.invoke(op)

    def reverse(self):
        return DropMatViewToTableOp(
            self.name, self.selectable, self.inner_name, **self.kwargs
        )


@Operations.register_operation('drop_mat_view_to_table')
class DropMatViewToTableOp(MigrateOperation):
    def __init__(self, name, old_selectable, inner_name, **kwargs):
        self.name = name
        self.old_selectable = old_selectable
        self.inner_name = inner_name
        self.kwargs = kwargs

    @classmethod
    def drop_mat_view_to_table(cls, operations, name, **kwargs):
        """Issue a "DROP VIEW" instruction."""

        sql = 'DROP VIEW '
        if kwargs.get('if_exists'):
            sql += 'IF EXISTS '

        sql += name

        if kwargs.get('on_cluster'):
            sql += ' ON CLUSTER ' + kwargs['on_cluster']

        op = ExecuteSQLOp(sql)
        return operations.invoke(op)

    def reverse(self):
        return CreateMatViewToTableOp(
            self.name, self.old_selectable, self.inner_name, **self.kwargs
        )


@Operations.register_operation('drop_mat_view')
class DropMatViewOp(MigrateOperation):
    def __init__(self, name, selectable, engine, *columns, **kwargs):
        self.name = name
        self.selectable = selectable
        self.engine = engine
        self.columns = columns
        self.kwargs = kwargs

    @classmethod
    def drop_mat_view(cls, operations, name, **kwargs):
        """Issue a "DROP VIEW" instruction."""

        sql = 'DROP VIEW '
        if kwargs.get('if_exists'):
            sql += 'IF EXISTS '

        sql += name

        if kwargs.get('on_cluster'):
            sql += ' ON CLUSTER ' + kwargs['on_cluster']

        op = ExecuteSQLOp(sql)
        return operations.invoke(op)

    def reverse(self):
        return CreateMatViewOp(
            self.name, self.selectable, self.engine, *self.columns,
            **self.kwargs
        )


@Operations.register_operation('attach_mat_view')
class AttachMatViewOp(MigrateOperation):
    def __init__(self, name, selectable, engine, *columns, **kwargs):
        self.name = name
        self.selectable = selectable
        self.engine = engine
        self.columns = columns
        self.kwargs = kwargs

    @classmethod
    def attach_mat_view(cls, operations, name, selectable, engine, *columns,
                        **kwargs):
        """Issue a "ATTACH MATERIALIZED VIEW" instruction."""

        op = AttachMatViewOp(name, selectable, engine, *columns, **kwargs)
        return operations.invoke(op)

    def reverse(self):
        return DetachMatViewOp(
            self.name, self.selectable, self.engine, *self.columns,
            **self.kwargs
        )


@Operations.register_operation('detach_mat_view')
class DetachMatViewOp(MigrateOperation):
    def __init__(self, name, old_selectable, engine, *columns, **kwargs):
        self.name = name
        self.old_selectable = old_selectable
        self.engine = engine
        self.columns = columns
        self.kwargs = kwargs

    @classmethod
    def detach_mat_view(cls, operations, name, **kwargs):
        """Issue a "DETACH VIEW" instruction."""

        sql = 'DETACH VIEW '

        if kwargs.get('if_exists'):
            sql += 'IF EXISTS '

        sql += name

        if kwargs.get('on_cluster'):
            sql += ' ON CLUSTER ' + kwargs['on_cluster']

        if kwargs.get('permanently'):
            sql += ' PERMANENTLY'

        op = ExecuteSQLOp(sql)
        return operations.invoke(op)

    def reverse(self):
        return AttachMatViewOp(
            self.name, self.old_selectable, self.engine, *self.columns,
            **self.kwargs
        )

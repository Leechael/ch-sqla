from sqlalchemy.sql.ddl import (
    SchemaDropper as SchemaDropperBase, DropTable as DropTableBase,
    SchemaGenerator as SchemaGeneratorBase, _CreateDropBase,
    ExecutableDDLElement
)
from sqlalchemy.sql.expression import ClauseElement, UnaryExpression
from sqlalchemy.sql.operators import custom_op
from sqlalchemy.sql.type_api import to_instance


class AlterTable(ExecutableDDLElement):
    """Apply one or more ordered ClickHouse actions in a single ALTER TABLE."""

    __visit_name__ = 'clickhouse_alter_table'

    def __init__(self, table, *actions, on_cluster=None):
        if not actions:
            raise ValueError('ALTER TABLE needs at least one action')
        self.table = table
        self.actions = actions
        self.on_cluster = on_cluster


class AddColumn(ClauseElement):
    __visit_name__ = 'clickhouse_add_column'

    def __init__(self, column, *, if_not_exists=False):
        self.column = column
        self.if_not_exists = if_not_exists


class DropColumn(ClauseElement):
    __visit_name__ = 'clickhouse_drop_column'

    def __init__(self, name, *, if_exists=False):
        self.name = name
        self.if_exists = if_exists


class ModifyColumn(ClauseElement):
    __visit_name__ = 'clickhouse_modify_column'

    def __init__(self, name, *, type_=None, server_default=False):
        if type_ is None and server_default is False:
            raise ValueError('MODIFY COLUMN needs a type or server default')
        self.name = name
        self.type_ = to_instance(type_) if type_ is not None else None
        self.server_default = server_default


class DropTable(DropTableBase):
    def __init__(self, element, bind=None, if_exists=False, *, sync=None):
        options = element.dialect_options['clickhouse']
        self.on_cluster = options['cluster']
        self.sync = options['sync'] if sync is None else sync
        super(DropTable, self).__init__(element, if_exists=if_exists)


class ExchangeTables(ExecutableDDLElement):
    """Atomically exchange two table names in ClickHouse."""

    __visit_name__ = 'exchange_tables'

    def __init__(self, left, right, *, on_cluster=None):
        self.left = left
        self.right = right
        self.on_cluster = on_cluster


class DropView(DropTableBase):
    def __init__(self, element, bind=None, if_exists=False):
        self.on_cluster = element.cluster
        super(DropView, self).__init__(element, if_exists=if_exists)


class SchemaDropper(SchemaDropperBase):
    def __init__(self, dialect, connection, if_exists=False, **kwargs):
        self.if_exists = if_exists
        super(SchemaDropper, self).__init__(dialect, connection, **kwargs)

    def visit_table(self, table, **kwargs):
        table.dispatch.before_drop(
            table,
            self.connection,
            checkfirst=self.checkfirst,
            _ddl_runner=self,
        )

        self.connection.execute(DropTable(table, if_exists=self.if_exists))

        table.dispatch.after_drop(
            table,
            self.connection,
            checkfirst=self.checkfirst,
            _ddl_runner=self,
        )

    def visit_materialized_view(self, table, **kwargs):
        self.connection.execute(DropView(table, if_exists=self.if_exists))


class CreateMaterializedView(_CreateDropBase):
    """Represent a CREATE MATERIALIZED VIEW statement."""

    __visit_name__ = "create_materialized_view"

    def __init__(self, element, if_not_exists=False):
        self.if_not_exists = if_not_exists
        super(CreateMaterializedView, self).__init__(element)


class SchemaGenerator(SchemaGeneratorBase):
    def __init__(self, dialect, connection, if_not_exists=False, **kwargs):
        self.if_not_exists = if_not_exists
        super(SchemaGenerator, self).__init__(dialect, connection, **kwargs)

    def visit_materialized_view(self, table, **kwargs):
        self.connection.execute(
            CreateMaterializedView(table, if_not_exists=self.if_not_exists)
        )


def ttl_delete(expr):
    return UnaryExpression(expr, modifier=custom_op('DELETE'))


def ttl_to_disk(expr, disk):
    assert isinstance(disk, str), 'Disk must be str'
    return expr.op('TO DISK')(disk)


def ttl_to_volume(expr, volume):
    assert isinstance(volume, str), 'Volume must be str'
    return expr.op('TO VOLUME')(volume)

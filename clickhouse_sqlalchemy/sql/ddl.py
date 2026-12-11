import re

from sqlalchemy import Column, MetaData, Table, column
from sqlalchemy.schema import Constraint
from sqlalchemy.sql.ddl import (
    SchemaDropper as SchemaDropperBase, DropTable as DropTableBase,
    SchemaGenerator as SchemaGeneratorBase, _CreateDropBase,
    ExecutableDDLElement
)
from sqlalchemy.sql.expression import (
    ClauseElement, ColumnElement, UnaryExpression
)
from sqlalchemy.sql.operators import custom_op
from sqlalchemy.sql.selectable import SelectBase, TableClause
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


class SkippingIndex(Constraint):
    """A ClickHouse data skipping index usable inline in CREATE TABLE."""

    __visit_name__ = 'skipping_index'

    def __init__(self, name, expression, index_type, *, type_args=(),
                 granularity):
        if not isinstance(name, str) or not name:
            raise ValueError('SkippingIndex requires a non-empty name')
        super().__init__(name=name)
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', index_type):
            raise ValueError('index_type must be a ClickHouse type name')
        if type(granularity) is not int or granularity < 1:
            raise ValueError('granularity must be a positive integer')
        self.expression = (
            column(expression) if isinstance(expression, str) else expression
        )
        if not isinstance(self.expression, ColumnElement):
            raise TypeError('A skipping index needs a column or expression')
        self.index_type = index_type
        self.type_args = tuple(type_args)
        self.granularity = granularity

    def _copy(self, **kw):
        copy = SkippingIndex(
            self.name, self.expression, self.index_type,
            type_args=self.type_args, granularity=self.granularity
        )
        return self._schema_item_copy(copy)


class AddIndex(ClauseElement):
    __visit_name__ = 'clickhouse_add_index'

    def __init__(self, index, *, if_not_exists=False):
        if not isinstance(index, SkippingIndex):
            raise TypeError('AddIndex requires a SkippingIndex')
        self.index = index
        self.if_not_exists = if_not_exists


class DropIndex(ClauseElement):
    __visit_name__ = 'clickhouse_drop_index'

    def __init__(self, name, *, if_exists=False):
        if not isinstance(name, str) or not name:
            raise ValueError('Index name must be a non-empty string')
        self.name = name
        self.if_exists = if_exists


class MaterializeIndex(ClauseElement):
    __visit_name__ = 'clickhouse_materialize_index'

    def __init__(self, name):
        if not isinstance(name, str) or not name:
            raise ValueError('Index name must be a non-empty string')
        self.name = name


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
    __visit_name__ = 'drop_view'

    def __init__(self, element, bind=None, if_exists=False, *,
                 on_cluster=None):
        self.on_cluster = (
            getattr(element, 'cluster', None)
            if on_cluster is None else on_cluster
        )
        super(DropView, self).__init__(element, if_exists=if_exists)


class CreateView(_CreateDropBase):
    """Create a regular ClickHouse view from a SQLAlchemy SELECT."""

    __visit_name__ = 'create_view'

    def __init__(self, element, selectable, *, if_not_exists=False,
                 on_cluster=None):
        if not isinstance(selectable, SelectBase):
            raise TypeError('A view requires a SQLAlchemy SELECT')
        self.selectable = selectable
        self.if_not_exists = if_not_exists
        self.on_cluster = on_cluster
        super().__init__(element)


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

    def __init__(self, element, if_not_exists=False, *, selectable=None,
                 to=None, engine=None, on_cluster=None, populate=False):
        self.if_not_exists = if_not_exists
        self.selectable = selectable
        self.to = to
        self.on_cluster = on_cluster
        self.populate = populate
        self.storage = None
        if selectable is not None or to is not None or engine is not None:
            if not isinstance(selectable, SelectBase):
                raise TypeError('A materialized view requires a SELECT')
            if to is not None and not isinstance(to, TableClause):
                raise TypeError(
                    'Materialized view target must be a Table or table() '
                    'clause'
                )
            if (to is None) == (engine is None):
                raise ValueError('Supply exactly one of to or engine')
            if to is not None and populate:
                raise ValueError('POPULATE is not supported with TO')
            if engine is not None:
                # Resolve engine keys against the names produced by SELECT.
                self.storage = Table(
                    element.name, MetaData(),
                    *(Column(name, expr.type)
                      for name, expr in selectable.selected_columns.items()),
                    engine
                )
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

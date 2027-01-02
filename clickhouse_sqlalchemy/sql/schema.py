from __future__ import annotations

from typing import Any

from sqlalchemy import Table as TableBase
from sqlalchemy.sql.base import (
    DialectKWArgs, Immutable
)
from sqlalchemy.sql.cache_key import NO_CACHE
from sqlalchemy.sql.schema import SchemaItem
from sqlalchemy.sql.selectable import FromClause, Join, TableClause

from clickhouse_sqlalchemy.sql.dml import Delete, Insert, Update
from clickhouse_sqlalchemy.sql.selectable import Select


def _has_external_data(table: Any) -> bool:
    dialect_options = getattr(table, 'dialect_options', None)
    if not dialect_options or 'clickhouse' not in dialect_options:
        return False
    ch_options = dialect_options['clickhouse']
    non_defaults = getattr(ch_options, '_non_defaults', None)
    if non_defaults is not None:
        return 'data' in non_defaults and non_defaults['data'] is not None
    return ch_options.get('data') is not None


def _external_table_cache_key(
    cls: type,
    table: Any,
    anon_map: Any,
) -> Any:
    col_keys = []
    for col in table.columns:
        type_key = col.type._static_cache_key
        if type_key is NO_CACHE:
            anon_map[NO_CACHE] = True
            return None
        col_keys.append((col.name, type_key))
    return (cls, table.name, tuple(col_keys))


class ExternalTable(TableClause):
    """Lightweight query-local ClickHouse external table (no MetaData)."""

    def __init__(
        self,
        name: str,
        *columns: Any,
        clickhouse_data: Any = (),
    ) -> None:
        super().__init__(name, *columns)
        self.dialect_options: dict[str, dict[str, Any]] = {
            'clickhouse': {'data': clickhouse_data},
        }

    def _gen_cache_key(self, anon_map: Any, bindparams: Any) -> Any:
        # Pure value tuple: never store self or clickhouse_data in cache keys.
        return _external_table_cache_key(ExternalTable, self, anon_map)


class Table(TableBase):
    def _gen_cache_key(self, anon_map: Any, bindparams: Any) -> Any:
        if _has_external_data(self):
            return _external_table_cache_key(type(self), self, anon_map)
        return super()._gen_cache_key(anon_map, bindparams)

    def drop(self, bind=None, checkfirst=False, if_exists=False):
        if bind is None:
            bind = self.bind
        bind._run_ddl_visitor(ddl.SchemaDropper, self,
                              checkfirst=checkfirst, if_exists=if_exists)

    def join(self, right, onclause=None, isouter=False, full=False,
             type=None, strictness=None, distribution=None):
        flags = tuple({
            'full': full,
            'type': type,
            'strictness': strictness,
            'distribution': distribution
        }.items())
        return Join(self, right, onclause=onclause, isouter=isouter,
                    full=flags)

    def select(self, whereclause=None, **params):
        if whereclause:
            return Select(self, whereclause, **params)
        return Select(self, **params)

    def insert(self):
        return Insert(self)

    def update(self):
        return Update(self)

    def delete(self):
        return Delete(self)

    @classmethod
    def _make_from_standard(cls, std_table, _extend_on=None):
        ch_table = cls(std_table.name, std_table.metadata)
        ch_table.schema = std_table.schema
        ch_table.fullname = std_table.fullname
        ch_table.implicit_returning = std_table.implicit_returning
        ch_table.comment = std_table.comment
        ch_table.info = std_table.info
        ch_table._prefixes = std_table._prefixes
        ch_table.dialect_options = std_table.dialect_options

        if _extend_on is None:
            ch_table._columns = std_table._columns
            ch_table.columns = std_table.columns
            ch_table.c = std_table.c

        return ch_table


from . import ddl  # noqa: E402


class MaterializedView(DialectKWArgs, SchemaItem, Immutable, FromClause):
    __visit_name__ = 'materialized_view'

    def __init__(self, *args, **kwargs):
        pass

    @property
    def bind(self):
        return self.metadata.bind

    @property
    def metadata(self):
        return self.inner_table.metadata

    def __new__(cls, inner_model, selectable, if_not_exists=False,
                cluster=None, populate=False, use_to=None,
                mv_suffix='_mv', name=None):
        rv = object.__new__(cls)
        rv.__init__()

        rv.mv_selectable = selectable
        rv.inner_table = inner_model.__table__
        rv.if_not_exists = if_not_exists
        rv.cluster = cluster
        rv.populate = populate
        rv.to = use_to

        table = inner_model.__table__
        metadata = rv.inner_table.metadata

        if use_to:
            if name is None:
                name = table.name + mv_suffix
        else:
            name = table.name

        rv.name = name

        metadata.info.setdefault('mat_views', set()).add(name)
        if not hasattr(metadata, 'mat_views'):
            metadata.mat_views = {}
        metadata.mat_views[name] = rv

        table.info['mv_storage'] = True

        return rv

    def __repr__(self):
        args = [repr(self.name), repr(self.metadata)]

        if self.to:
            args += ['TO ' + repr(self.inner_table.name)]
        else:
            args += (
                [repr(x) for x in self.inner_table.columns]
                + [repr(self.inner_table.engine)]
                + ['%s=%s' % (k, repr(getattr(self, k))) for k in ['schema']]
            )

        args += ['AS ' + str(self.mv_selectable)]

        return 'MaterializedView(%s)' % ', '.join(args)

    def create(self, bind=None, checkfirst=False, if_not_exists=False):
        if bind is None:
            bind = self.bind
        bind._run_ddl_visitor(ddl.SchemaGenerator, self, checkfirst=checkfirst,
                              if_not_exists=if_not_exists)

    def drop(self, bind=None, checkfirst=False, if_exists=False):
        if bind is None:
            bind = self.bind
        bind._run_ddl_visitor(ddl.SchemaDropper, self, checkfirst=checkfirst,
                              if_exists=if_exists)

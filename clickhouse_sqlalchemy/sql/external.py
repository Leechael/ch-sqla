from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence, Sized
from typing import TYPE_CHECKING, Any, Optional, Union

from sqlalchemy import Column, exc, false, true
from sqlalchemy.sql import coercions, elements, roles, sqltypes, visitors
from sqlalchemy.sql.elements import ColumnClause
from sqlalchemy.sql.schema import Table as TableBase
from sqlalchemy.sql.type_api import TypeEngine, to_instance

from .. import types
from .schema import ExternalTable, _has_external_data
from .selectable import select

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

__all__ = (
    'external_table',
    'in_external',
    'not_in_external',
)

_TypeArg = Union[TypeEngine[Any], type[TypeEngine[Any]]]
_IDENT_NON_WORD_RE = re.compile(r'[^A-Za-z0-9_]+')


def _sanitize_ident_part(raw: str) -> str:
    cleaned = _IDENT_NON_WORD_RE.sub('_', raw).strip('_')
    return cleaned or 'scope'


def _default_external_table_name(
    exprs: Sequence[Any],
    negate: bool,
) -> str:
    prefix = '_ch_ext_not_' if negate else '_ch_ext_'
    parts = []
    for expr in exprs:
        part = getattr(expr, 'name', None)
        if not isinstance(part, str) or not part:
            part = 'scope'
        parts.append(_sanitize_ident_part(part))
    suffix = '__'.join(parts)
    # Keep deterministic name well under ClickHouse's identifier length limit.
    max_suffix = 64 - len(prefix)
    if len(suffix) > max_suffix:
        suffix = suffix[:max_suffix].rstrip('_') or 'scope'
    return prefix + suffix


def _add_external_table(
    seen_by_name: dict[str, Any],
    result: list[Any],
    table: Any,
) -> None:
    existing = seen_by_name.get(table.name)
    if existing is None:
        seen_by_name[table.name] = table
        result.append(table)
    elif existing is not table:
        raise exc.ArgumentError(
            f'Conflicting external tables named {table.name!r} in statement. '
            'Use distinct names for separate external tables.'
        )


def collect_external_tables(
    statement: Any,
    existing: Optional[Iterable[Any]] = None,
) -> list[Any]:
    """Collect external tables from ``existing`` and ``statement``.

    Identical table objects are deduplicated. Distinct external tables
    sharing the same name raise :class:`sqlalchemy.exc.ArgumentError`.
    """
    seen_by_name: dict[str, Any] = {}
    result: list[Any] = []

    if existing is not None:
        for table in existing:
            _add_external_table(seen_by_name, result, table)

    if isinstance(statement, elements.ClauseElement):
        for element in visitors.iterate(statement, {}):
            if (
                isinstance(element, (TableBase, ExternalTable))
                and _has_external_data(element)
            ):
                _add_external_table(seen_by_name, result, element)

    return result


def _is_tuple_type(col_type: TypeEngine[Any]) -> bool:
    return isinstance(col_type, (types.Tuple, sqltypes.TupleType))


def _deduplicate_rows(rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    try:
        return list(dict.fromkeys(rows))
    except TypeError:
        unique: list[tuple[Any, ...]] = []
        for row in rows:
            if row not in unique:
                unique.append(row)
        return unique


def _normalize_external_data(
    data: Iterable[Any],
    columns: Sequence[Any],
    deduplicate: bool,
) -> list[tuple[Any, ...]]:
    column_count = len(columns)
    if column_count == 0:
        raise exc.ArgumentError('external_table requires at least one column')

    if isinstance(data, (str, bytes, bytearray, Mapping)):
        raise exc.ArgumentError(
            'external_table data must be an iterable of rows or scalar values'
        )

    rows: list[tuple[Any, ...]] = []
    if column_count == 1:
        is_tuple_col = _is_tuple_type(columns[0].type)
        for item in data:
            if is_tuple_col:
                if (
                    isinstance(item, tuple)
                    and len(item) == 1
                    and isinstance(item[0], tuple)
                ):
                    rows.append(item)
                else:
                    rows.append((item,))
            elif isinstance(item, tuple):
                if len(item) != 1:
                    raise exc.ArgumentError(
                        'Expected a scalar value or 1-tuple for '
                        'single-column external table, got tuple of length '
                        f'{len(item)}'
                    )
                rows.append(item)
            else:
                rows.append((item,))
    else:
        for item in data:
            if isinstance(item, (str, bytes, bytearray, Mapping)) or not (
                isinstance(item, Sequence)
            ):
                raise exc.ArgumentError(
                    f'Expected a {column_count}-element row sequence for '
                    f'external table, got {type(item).__name__}'
                )
            row = tuple(item)
            if len(row) != column_count:
                raise exc.ArgumentError(
                    f'Expected {column_count} values per row for external '
                    f'table, got {len(row)}'
                )
            rows.append(row)

    if deduplicate:
        return _deduplicate_rows(rows)
    return rows


def external_table(
    name: str,
    *columns: Union[Column[Any], ColumnClause[Any]],
    data: Iterable[Any],
    deduplicate: bool = False,
) -> ExternalTable:
    """Create a query-local ClickHouse external table carrying ``data``.

    Uses a lightweight :class:`ExternalTable` (no ``MetaData``) whose cache
    key excludes ``clickhouse_data`` so repeated calls hit the compiled
    statement cache without pinning payloads.

    For single-column tables, ``data`` may contain either flat scalar values
    or 1-tuples. For multi-column tables, ``data`` must contain row sequences
    matching the column count.
    """
    rows = _normalize_external_data(data, columns, deduplicate=deduplicate)
    clause_cols = [
        ColumnClause(col.name, col.type) for col in columns
    ]
    return ExternalTable(name, *clause_cols, clickhouse_data=rows)


def _resolve_external_column_type(
    expr: ColumnElement[Any],
    explicit_type: Optional[_TypeArg] = None,
) -> TypeEngine[Any]:
    if explicit_type is not None:
        return to_instance(explicit_type)
    inferred = expr.type
    if isinstance(inferred, sqltypes.NullType):
        raise exc.ArgumentError(
            f'Cannot infer ClickHouse type for expression {expr!r}; '
            'pass type_= explicitly.'
        )
    return inferred


def _build_external_membership(
    expr: Any,
    values: Iterable[Any],
    *,
    negate: bool,
    name: Optional[str] = None,
    type_: Optional[Union[_TypeArg, Sequence[_TypeArg]]] = None,
    deduplicate: bool = True,
) -> ColumnElement[bool]:
    if isinstance(values, (str, bytes, bytearray, Mapping)):
        raise exc.ArgumentError(
            'values must be an iterable of items, not a string or mapping'
        )
    materialized = list(values)
    if not materialized:
        return true() if negate else false()

    if isinstance(expr, elements.Tuple):
        exprs = list(expr.clauses)
        if not exprs:
            raise exc.ArgumentError(
                'tuple_() expression must contain at least one element'
            )
        if type_ is None:
            col_types = [
                _resolve_external_column_type(subexpr) for subexpr in exprs
            ]
        elif (
            isinstance(type_, Sequence)
            and not isinstance(type_, (str, bytes, bytearray))
        ):
            if len(type_) != len(exprs):
                raise exc.ArgumentError(
                    f'Expected {len(exprs)} types for tuple expression, '
                    f'got {len(type_)}'
                )
            col_types = [to_instance(t) for t in type_]
        else:
            raise exc.ArgumentError(
                'type_ must be a sequence matching the tuple width'
            )
        table_name = name or _default_external_table_name(exprs, negate)
        cols = [
            ColumnClause(f'c{i}', col_type)
            for i, col_type in enumerate(col_types)
        ]
        ext_tbl = external_table(
            table_name, *cols, data=materialized, deduplicate=deduplicate
        )
        subquery = select(*ext_tbl.c)
        return expr.not_in(subquery) if negate else expr.in_(subquery)

    target = coercions.expect(roles.ExpressionElementRole, expr)
    if isinstance(type_, (list, tuple)):
        raise exc.ArgumentError(
            'type_ must be a single SQLAlchemy type for a scalar expression'
        )
    table_name = name or _default_external_table_name((target,), negate)
    col_type = _resolve_external_column_type(target, explicit_type=type_)
    ext_tbl = external_table(
        table_name,
        ColumnClause('v', col_type),
        data=materialized,
        deduplicate=deduplicate,
    )
    subquery = select(ext_tbl.c.v)
    return target.not_in(subquery) if negate else target.in_(subquery)


def in_external(
    expr: Any,
    values: Iterable[Any],
    *,
    name: Optional[str] = None,
    type_: Optional[Union[_TypeArg, Sequence[_TypeArg]]] = None,
    deduplicate: bool = True,
) -> ColumnElement[bool]:
    """Return ``expr IN (SELECT ... FROM <external table>)``.

    Supports both scalar expressions and ``sqlalchemy.tuple_(...)``.
    Empty ``values`` compiles directly to ``false()`` without sending an
    external table. Uses a deterministic table name derived from ``expr``
    when ``name`` is omitted so repeated calls share one compiled cache entry.
    """
    return _build_external_membership(
        expr,
        values,
        negate=False,
        name=name,
        type_=type_,
        deduplicate=deduplicate,
    )


def not_in_external(
    expr: Any,
    values: Iterable[Any],
    *,
    name: Optional[str] = None,
    type_: Optional[Union[_TypeArg, Sequence[_TypeArg]]] = None,
    deduplicate: bool = True,
) -> ColumnElement[bool]:
    """Return ``expr NOT IN (SELECT ... FROM <external table>)``.

    Supports both scalar expressions and ``sqlalchemy.tuple_(...)``.
    Empty ``values`` compiles directly to ``true()`` without sending an
    external table. Uses a deterministic table name derived from ``expr``
    when ``name`` is omitted so repeated calls share one compiled cache entry.
    """
    return _build_external_membership(
        expr,
        values,
        negate=True,
        name=name,
        type_=type_,
        deduplicate=deduplicate,
    )


def _validate_max_expanding_in_size(limit: Any) -> Optional[int]:
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise exc.ArgumentError(
            'max_expanding_in_size must be a non-negative integer or None'
        )
    return limit


def _check_expanding_param_value(
    name: Optional[str],
    value: Any,
    limit: int,
) -> None:
    if (
        value is not None
        and isinstance(value, Sized)
        and not isinstance(value, (str, bytes, bytearray, Mapping))
        and len(value) > limit
    ):
        param_desc = f'parameter {name!r}' if name else 'expanding IN list'
        raise exc.ArgumentError(
            f'Expanding IN/NOT IN {param_desc} contains {len(value)} items, '
            f'which exceeds max_expanding_in_size={limit}. '
            'Use in_external() / not_in_external() / external_table() '
            'instead to avoid ClickHouse max_query_size (code 62) errors.'
        )

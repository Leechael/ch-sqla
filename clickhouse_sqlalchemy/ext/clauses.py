from __future__ import annotations

from typing import Any, Callable, Optional

from sqlalchemy import exc, literal_column
from sqlalchemy.sql import coercions, roles, sqltypes, type_api
from sqlalchemy.sql.cache_key import NO_CACHE
from sqlalchemy.sql.elements import (
    BindParameter,
    BooleanClauseList,
    ClauseElement,
    ColumnElement,
    ClauseList,
    _label_reference,
)
from sqlalchemy.sql.util import _offset_or_limit_clause
from sqlalchemy.sql.visitors import InternalTraversal, Visitable

from .. import types


class SampleParam(BindParameter):
    inherit_cache = True


def sample_clause(element):
    """Convert the given value to an "sample" clause.

    This handles incoming element to an expression; if
    an expression is already given, it is passed through.

    """
    if element is None:
        return None
    elif hasattr(element, '__clause_element__'):
        return element.__clause_element__()
    elif isinstance(element, Visitable):
        return element
    else:
        return SampleParam(None, element, unique=True)


class LimitByClause(ClauseElement):
    __visit_name__ = 'limit_by'
    _traverse_internals = [
        ('by_clauses', InternalTraversal.dp_clauseelement),
        ('limit', InternalTraversal.dp_clauseelement),
        ('offset', InternalTraversal.dp_clauseelement),
    ]

    def __init__(self, by_clauses, limit, offset):
        self.by_clauses = ClauseList(
            *by_clauses, _literal_as_text_role=roles.ByOfRole
        )
        self.offset = _offset_or_limit_clause(offset)
        self.limit = _offset_or_limit_clause(limit)

    def __bool__(self):
        return bool(self.by_clauses.clauses)


class _Prewhere(ColumnElement):
    """Mark a filter while retaining SQLAlchemy's expression traversal."""

    __visit_name__ = 'prewhere'
    type = sqltypes.BOOLEANTYPE
    _traverse_internals = [
        ('element', InternalTraversal.dp_clauseelement),
    ]

    def __init__(self, criterion):
        self.element = coercions.expect(roles.WhereHavingRole, criterion)
        self._propagate_attrs = self.element._propagate_attrs

    @property
    def _from_objects(self):
        return self.element._from_objects

    @staticmethod
    def _whereclause(criteria):
        # Expose the predicates without their SELECT-only placement marker.
        return BooleanClauseList._construct_for_whereclause(tuple(
            criterion.element if isinstance(criterion, _Prewhere)
            else criterion for criterion in criteria
        ))


class WithFill(_label_reference):
    """Apply WITH FILL to an ORDER BY key, including its sort modifiers."""

    # Joined eager loading unwraps label references when projecting sort keys
    # and when reapplying their ordering outside the limited subquery.
    __visit_name__ = 'with_fill'
    _traverse_internals = _label_reference._traverse_internals + [
        ('from_', InternalTraversal.dp_clauseelement),
        ('to', InternalTraversal.dp_clauseelement),
        ('step', InternalTraversal.dp_clauseelement),
    ]

    def __init__(
        self,
        element: Any,
        *,
        from_: Optional[Any] = None,
        to: Optional[Any] = None,
        step: Optional[Any] = None,
    ) -> None:
        super().__init__(coercions.expect(roles.OrderByRole, element))
        self.from_, self.to, self.step = (
            coercions.expect(roles.ExpressionElementRole, value)
            if value is not None else None
            for value in (from_, to, step)
        )


class Lambda(ColumnElement):
    """Represent a lambda function, ``Lambda(lambda x: 2 * x)``."""

    __visit_name__ = 'lambda'
    inherit_cache = False

    def __init__(self, func: Callable[..., Any]) -> None:
        if not callable(func):
            raise exc.ArgumentError('func must be callable')

        self.type = type_api.NULLTYPE
        self.func = func

    def _gen_cache_key(self, anon_map, bindparams):
        # Distinct Python callables cannot safely share a compiled cache key.
        anon_map[NO_CACHE] = True
        return None


class ArrayJoin(ClauseList):
    __visit_name__ = 'array_join'
    inherit_cache = True


class LeftArrayJoin(ClauseList):
    __visit_name__ = 'left_array_join'
    inherit_cache = True


_INTERVAL_UNIT_TYPES = {
    'NANOSECOND': types.IntervalNanosecond,
    'MICROSECOND': types.IntervalMicrosecond,
    'MILLISECOND': types.IntervalMillisecond,
    'SECOND': types.IntervalSecond,
    'MINUTE': types.IntervalMinute,
    'HOUR': types.IntervalHour,
    'DAY': types.IntervalDay,
    'WEEK': types.IntervalWeek,
    'MONTH': types.IntervalMonth,
    'QUARTER': types.IntervalQuarter,
    'YEAR': types.IntervalYear,
}

INTERVAL_UNITS = frozenset(_INTERVAL_UNIT_TYPES)


class Interval(ColumnElement[Any]):
    """Represent a ClickHouse ``INTERVAL <value> <UNIT>`` expression."""

    __visit_name__ = 'clickhouse_interval'
    _traverse_internals = [
        ('value', InternalTraversal.dp_clauseelement),
        ('unit', InternalTraversal.dp_string),
    ]

    def __init__(self, value: Any, unit: str) -> None:
        if not isinstance(unit, str):
            raise ValueError(f'Invalid ClickHouse interval unit: {unit!r}')
        normalized_unit = unit.strip().upper()
        unit_type = _INTERVAL_UNIT_TYPES.get(normalized_unit)
        if unit_type is None:
            allowed = ', '.join(sorted(INTERVAL_UNITS))
            raise ValueError(
                f'Invalid ClickHouse interval unit {unit!r}. '
                f'Expected one of: {allowed}'
            )
        if isinstance(value, bool):
            raise ValueError(
                'Interval value must be an integer or SQL expression'
            )
        if isinstance(value, int):
            self.value: ColumnElement[Any] = literal_column(str(value))
        else:
            self.value = coercions.expect(roles.ExpressionElementRole, value)
        self.unit = normalized_unit
        self.type = unit_type()


def interval(value: Any, unit: str) -> Interval:
    """Create a ClickHouse ``INTERVAL <value> <UNIT>`` expression."""
    return Interval(value, unit)

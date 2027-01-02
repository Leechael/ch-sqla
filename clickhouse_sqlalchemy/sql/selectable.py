from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional, Sequence, TypeVar

from sqlalchemy.sql.base import _generative
from sqlalchemy.sql.selectable import (
    CompoundSelect as StandardCompoundSelect,
    Select as StandardSelect,
    _CompoundSelectKeyword,
)
from sqlalchemy.sql.visitors import InternalTraversal

from ..ext.clauses import (
    ArrayJoin,
    LeftArrayJoin,
    LimitByClause,
    _Prewhere,
    sample_clause,
)

if TYPE_CHECKING:
    from sqlalchemy.sql._typing import (
        _ColumnExpressionArgument,
        _FromClauseArgument,
        _OnClauseArgument,
    )

_Self = TypeVar('_Self', bound='Any')

__all__ = (
    'CompoundSelect',
    'Select',
    'select',
    'union',
    'union_all',
)


class _SettingsMixin:
    _settings: Optional[dict[str, Any]] = None

    @_generative
    def settings(self: _Self, **settings: Any) -> _Self:
        if not settings:
            return self
        merged = dict(self._settings) if self._settings else {}
        merged.update(settings)
        self._settings = merged
        return self


class CompoundSelect(_SettingsMixin, StandardCompoundSelect):
    inherit_cache = True

    @classmethod
    def _create_union(cls, *selects: Any) -> CompoundSelect:
        return cls(_CompoundSelectKeyword.UNION, *selects)

    @classmethod
    def _create_union_all(cls, *selects: Any) -> CompoundSelect:
        return cls(_CompoundSelectKeyword.UNION_ALL, *selects)


def union(*selects: Any) -> CompoundSelect:
    return CompoundSelect._create_union(*selects)


def union_all(*selects: Any) -> CompoundSelect:
    return CompoundSelect._create_union_all(*selects)


class Select(_SettingsMixin, StandardSelect):
    _with_cube = False
    _with_rollup = False
    _with_totals = False
    _final_clause = None
    _sample_clause = None
    _limit_by_clause = None
    _array_join = None
    _settings = None

    _traverse_internals = StandardSelect._traverse_internals + [
        ('_with_cube', InternalTraversal.dp_boolean),
        ('_with_rollup', InternalTraversal.dp_boolean),
        ('_with_totals', InternalTraversal.dp_boolean),
        ('_final_clause', InternalTraversal.dp_plain_obj),
        ('_sample_clause', InternalTraversal.dp_clauseelement),
        ('_limit_by_clause', InternalTraversal.dp_clauseelement),
        ('_array_join', InternalTraversal.dp_clauseelement),
    ]

    @staticmethod
    def _compile_state_factory(statement, *args, **kwargs):
        state = StandardSelect._compile_state_factory(
            statement, *args, **kwargs
        )
        target = state.statement
        eager_adapter = getattr(state, 'compound_eager_adapter', None)
        if eager_adapter is not None:
            # The inner SELECT reads the original tables and applies limits.
            # The outer SELECT only adds the eager-loading joins.
            target = eager_adapter.selectable.element

        if target is not statement:
            target._with_cube = statement._with_cube
            target._with_rollup = statement._with_rollup
            target._with_totals = statement._with_totals
            target._final_clause = statement._final_clause
            target._sample_clause = statement._sample_clause
            target._limit_by_clause = statement._limit_by_clause
            target._array_join = statement._array_join
            target._settings = statement._settings
        return state

    @_generative
    def with_cube(self: _Self) -> _Self:
        self._with_cube = True
        return self

    @_generative
    def with_rollup(self: _Self) -> _Self:
        self._with_rollup = True
        return self

    @_generative
    def with_totals(self: _Self) -> _Self:
        self._with_totals = True
        return self

    @_generative
    def final(self: _Self) -> _Self:
        self._final_clause = True
        return self

    @_generative
    def sample(self: _Self, sample: Any) -> _Self:
        self._sample_clause = sample_clause(sample)
        return self

    def prewhere(
        self: _Self, *criteria: _ColumnExpressionArgument[bool]
    ) -> _Self:
        """Return a new SELECT with PREWHERE filters joined by AND."""
        return self.where(*(_Prewhere(criterion) for criterion in criteria))

    @property
    def whereclause(self) -> Optional[Any]:
        """Return the WHERE and PREWHERE predicates as a reusable filter."""
        return _Prewhere._whereclause(self._where_criteria)

    @_generative
    def limit_by(
        self: _Self,
        by_clauses: Sequence[_ColumnExpressionArgument[Any]],
        limit: Any,
        offset: Any = None,
    ) -> _Self:
        self._limit_by_clause = LimitByClause(by_clauses, limit, offset)
        return self

    def _add_array_join(
        self, columns: Sequence[Any], left: bool
    ) -> None:
        join_type = ArrayJoin if not left else LeftArrayJoin
        self._array_join = join_type(*columns)

    @_generative
    def array_join(
        self: _Self,
        *columns: _ColumnExpressionArgument[Any],
        **kwargs: Any,
    ) -> _Self:
        left = kwargs.get("left", False)
        self._add_array_join(columns, left=left)
        return self

    @_generative
    def left_array_join(
        self: _Self,
        *columns: _ColumnExpressionArgument[Any],
    ) -> _Self:
        self._add_array_join(columns, left=True)
        return self

    def union(self, *other: Any) -> CompoundSelect:
        return CompoundSelect._create_union(self, *other)

    def union_all(self, *other: Any) -> CompoundSelect:
        return CompoundSelect._create_union_all(self, *other)

    def join(
        self: _Self,
        right: _FromClauseArgument,
        onclause: Optional[_OnClauseArgument] = None,
        isouter: bool = False,
        full: bool = False,
        type: Optional[str] = None,
        strictness: Optional[str] = None,
        distribution: Optional[str] = None,
    ) -> _Self:
        flags = tuple({
            'full': full,
            'type': type,
            'strictness': strictness,
            'distribution': distribution
        }.items())
        return super().join(right, onclause=onclause, isouter=isouter,
                            full=flags)


select = Select

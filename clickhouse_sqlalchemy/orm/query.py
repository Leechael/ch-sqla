from functools import partial, wraps

from sqlalchemy import exc
from sqlalchemy.sql.base import _generative
from sqlalchemy.sql.selectable import Select as StandardSelect
from sqlalchemy.orm.query import Query as BaseQuery

from ..ext.clauses import (
    ArrayJoin,
    LeftArrayJoin,
    LimitByClause,
    _Prewhere,
    sample_clause,
)
from ..sql.selectable import Select


def _compile_state_factory(orig_compile_state_factory, query, statement,
                           *args, **kwargs):
    rv = orig_compile_state_factory(statement, *args, **kwargs)
    new_stmt = rv.statement
    new_stmt._with_cube = query._with_cube
    new_stmt._with_rollup = query._with_rollup
    new_stmt._with_totals = query._with_totals
    new_stmt._array_join = query._array_join
    new_stmt._settings = query._settings
    return rv


class Query(BaseQuery):
    _with_cube = False
    _with_rollup = False
    _with_totals = False
    _final = None
    _sample = None
    _limit_by = None
    _array_join = None
    _settings = None

    def _statement_20(self, *args, **kwargs):
        statement = super(Query, self)._statement_20(*args, **kwargs)
        if isinstance(statement, StandardSelect) and (
            self._final is not None
            or self._sample is not None
            or self._limit_by is not None
            or self._array_join is not None
            or self._with_cube
            or self._with_rollup
            or self._with_totals
            or self._settings
        ):
            # Preserve all ClickHouse-specific modifiers on the CH SELECT.
            modified = Select()
            modified.__dict__.update(
                statement.__dict__,
                _with_cube=self._with_cube,
                _with_rollup=self._with_rollup,
                _with_totals=self._with_totals,
                _final_clause=self._final,
                _sample_clause=sample_clause(self._sample),
                _limit_by_clause=self._limit_by,
                _array_join=self._array_join,
                _settings=self._settings,
            )
            statement = modified

        statement._compile_state_factory = partial(
            _compile_state_factory, statement._compile_state_factory, self
        )

        return statement

    def _from_selectable(self, fromclause, set_entity_from=True):
        query = super()._from_selectable(fromclause, set_entity_from)
        # The wrapped query already carries these clauses in its own SELECT.
        for attr in (
            "_with_cube", "_with_rollup", "_with_totals", "_final",
            "_sample", "_limit_by", "_array_join", "_settings",
        ):
            query.__dict__.pop(attr, None)
        return query

    @_generative
    def with_cube(self):
        if not self._group_by_clauses:
            raise exc.InvalidRequestError(
                "Query.with_cube() can be used only with specified "
                "GROUP BY, call group_by()"
            )
        if self._with_rollup:
            raise exc.InvalidRequestError(
                "Query.with_cube() and Query.with_rollup() are mutually "
                "exclusive"
            )

        self._with_cube = True
        return self

    @_generative
    def with_rollup(self):
        if not self._group_by_clauses:
            raise exc.InvalidRequestError(
                "Query.with_rollup() can be used only with specified "
                "GROUP BY, call group_by()"
            )
        if self._with_cube:
            raise exc.InvalidRequestError(
                "Query.with_cube() and Query.with_rollup() are mutually "
                "exclusive"
            )

        self._with_rollup = True
        return self

    @_generative
    def with_totals(self):
        if not self._group_by_clauses:
            raise exc.InvalidRequestError(
                "Query.with_totals() can be used only with specified "
                "GROUP BY, call group_by()"
            )

        self._with_totals = True
        return self

    def _add_array_join(self, columns, left):
        join_type = ArrayJoin if not left else LeftArrayJoin
        self._array_join = join_type(*columns)

    @_generative
    def array_join(self, *columns, **kwargs):
        left = kwargs.get("left", False)
        self._add_array_join(columns, left=left)
        return self

    @_generative
    def left_array_join(self, *columns):
        self._add_array_join(columns, left=True)
        return self

    @_generative
    def final(self):
        self._final = True
        return self

    @_generative
    def sample(self, sample):
        self._sample = sample
        return self

    def prewhere(self, *criteria):
        """Return a new query with PREWHERE filters joined by AND."""
        return self.filter(*(_Prewhere(criterion) for criterion in criteria))

    @property
    def whereclause(self):
        """Return the WHERE and PREWHERE predicates as a reusable filter.

        Use this accessor rather than ``statement.whereclause`` to remove
        the PREWHERE placement marker.
        """
        return _Prewhere._whereclause(self._where_criteria)

    @wraps(BaseQuery.update)
    def update(self, *args, **kwargs):
        self._assert_no_prewhere_for_mutation()
        return super().update(*args, **kwargs)

    @wraps(BaseQuery.delete)
    def delete(self, *args, **kwargs):
        self._assert_no_prewhere_for_mutation()
        return super().delete(*args, **kwargs)

    def _assert_no_prewhere_for_mutation(self):
        if any(isinstance(criterion, _Prewhere)
               for criterion in self._where_criteria):
            raise exc.CompileError(
                'PREWHERE is only supported on SELECT; '
                'use filter() for UPDATE or DELETE'
            )

    @_generative
    def limit_by(self, by_clauses, limit, offset=None):
        self._limit_by = LimitByClause(by_clauses, limit, offset)
        return self

    @_generative
    def settings(self, **settings):
        if not settings:
            return self
        merged = dict(self._settings) if self._settings else {}
        merged.update(settings)
        self._settings = merged
        return self

    def join(self, target, onclause=None, **kwargs):
        spec = {
            'type': kwargs.pop('type', None),
            'strictness': kwargs.pop('strictness', None),
            'distribution': kwargs.pop('distribution', None)
        }
        rv = super().join(target, onclause, **kwargs)
        x = rv._setup_joins[-1]
        x_spec = dict(spec)
        # use 'full' key to pass extra flags
        x_spec['full'] = x[-1]['full']
        x[-1]['full'] = tuple(x_spec.items())

        return rv

    def outerjoin(self, *props, **kwargs):
        kwargs['type'] = kwargs.get('type') or 'LEFT OUTER'
        return self.join(*props, **kwargs)

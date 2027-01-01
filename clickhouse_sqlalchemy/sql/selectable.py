from sqlalchemy.sql.base import _generative
from sqlalchemy.sql.cache_key import NO_CACHE
from sqlalchemy.sql.selectable import (
    Select as StandardSelect,
)

from ..ext.clauses import (
    ArrayJoin,
    LeftArrayJoin,
    LimitByClause,
    _Prewhere,
    sample_clause,
)


__all__ = ('Select', 'select')


class Select(StandardSelect):
    _with_cube = False
    _with_rollup = False
    _with_totals = False
    _final_clause = None
    _sample_clause = None
    _limit_by_clause = None
    _array_join = None
    _settings = None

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

    def _gen_cache_key(self, anon_map, bindparams):
        # The standard cache traversal omits the ClickHouse-specific clauses.
        anon_map[NO_CACHE] = True
        return None

    @_generative
    def with_cube(self):
        self._with_cube = True
        return self

    @_generative
    def with_rollup(self):
        self._with_rollup = True
        return self

    @_generative
    def with_totals(self):
        self._with_totals = True
        return self

    @_generative
    def final(self):
        self._final_clause = True
        return self

    @_generative
    def sample(self, sample):
        self._sample_clause = sample_clause(sample)
        return self

    def prewhere(self, *criteria):
        """Return a new SELECT with PREWHERE filters joined by AND."""
        return self.where(*(_Prewhere(criterion) for criterion in criteria))

    @property
    def whereclause(self):
        """Return the WHERE and PREWHERE predicates as a reusable filter."""
        return _Prewhere._whereclause(self._where_criteria)

    @_generative
    def limit_by(self, by_clauses, limit, offset=None):
        self._limit_by_clause = LimitByClause(by_clauses, limit, offset)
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
    def settings(self, **settings):
        if not settings:
            return self
        merged = dict(self._settings) if self._settings else {}
        merged.update(settings)
        self._settings = merged
        return self

    def join(self, right, onclause=None, isouter=False, full=False, type=None,
             strictness=None, distribution=None):
        flags = tuple({
            'full': full,
            'type': type,
            'strictness': strictness,
            'distribution': distribution
        }.items())
        return super().join(right, onclause=onclause, isouter=isouter,
                            full=flags)


select = Select

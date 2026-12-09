from sqlalchemy import exc
from sqlalchemy.sql import coercions, roles, sqltypes, type_api
from sqlalchemy.sql.elements import (
    BindParameter,
    BooleanClauseList,
    ColumnElement,
    ClauseList,
    _label_reference,
)
from sqlalchemy.sql.util import _offset_or_limit_clause
from sqlalchemy.sql.visitors import InternalTraversal, Visitable


class SampleParam(BindParameter):
    pass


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


class LimitByClause:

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

    def __init__(self, element, *, from_=None, to=None, step=None):
        super().__init__(coercions.expect(roles.OrderByRole, element))
        self.from_, self.to, self.step = (
            coercions.expect(roles.ExpressionElementRole, value)
            if value is not None else None
            for value in (from_, to, step)
        )


class Lambda(ColumnElement):
    """Represent a lambda function, ``Lambda(lambda x: 2 * x)``."""

    __visit_name__ = 'lambda'

    def __init__(self, func):
        if not callable(func):
            raise exc.ArgumentError('func must be callable')

        self.type = type_api.NULLTYPE
        self.func = func


class ArrayJoin(ClauseList):
    __visit_name__ = 'array_join'


class LeftArrayJoin(ClauseList):
    __visit_name__ = 'left_array_join'

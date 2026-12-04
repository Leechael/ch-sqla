from collections.abc import Mapping

from sqlalchemy import types
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.cache_key import NO_CACHE
from sqlalchemy.sql.elements import Label, ColumnClause
from sqlalchemy.sql.type_api import UserDefinedType
from sqlalchemy.util import memoized_property

from .common import Array


class Nested(types.TypeEngine):
    __visit_name__ = 'nested'
    should_evaluate_none = True

    def __init__(self, *columns):
        if not columns:
            raise ValueError('columns must be specified for nested type')
        self.columns = columns
        self._columns_dict = {col.name: col for col in columns}
        super(Nested, self).__init__()

    @memoized_property
    def _static_cache_key(self):
        fields = []
        for column in self.columns:
            type_key = column.type._static_cache_key
            if type_key is NO_CACHE:
                return NO_CACHE
            fields.append((column.name, type_key))
        return (type(self), tuple(fields))

    def bind_processor(self, dialect):
        if dialect.driver != 'http':
            return None
        processors = {
            column.name: processor for column in self.columns
            if (processor := Array(column.type).bind_processor(dialect))
            is not None
        }
        if not processors:
            return None

        def process(value):
            if not isinstance(value, Mapping):
                return value
            result = dict(value)
            for name, processor in processors.items():
                if name in result:
                    result[name] = processor(result[name])
            return result

        return process

    def adapt(self, cls, **kw):
        """Produce a new Nested type of class *cls* with the same children."""
        if not issubclass(cls, Nested):
            raise NotImplementedError(
                "Nested type adaptation to %s is not supported" %
                cls.__name__
            )

        try:
            typ = cls(*self.columns)
        except TypeError as exc:
            raise NotImplementedError(
                "Nested type adaptation to %s is not supported" %
                cls.__name__
            ) from exc
        else:
            typ._variant_mapping = self._variant_mapping
            return typ

    def copy(self, **kw):
        """Return an independent copy of this Nested type."""
        return self.adapt(self.__class__)

    class Comparator(UserDefinedType.Comparator):
        def __getattr__(self, key):
            str_key = key.rstrip("_")
            try:
                sub = self.type._columns_dict[str_key]
            except KeyError:
                raise AttributeError(key)
            else:
                sub = sub._copy()
                sub.type = Array(sub.type)
                return NestedColumn(self.expr, sub)

    comparator_factory = Comparator


class NestedColumn(ColumnClause):
    """A dotted reference such as ``table.nested.child``.

    NestedColumn depends on the parent expression plus a synthetic Array
    child type, so it opts out of SQLAlchemy's generic cache inheritance.
    """
    inherit_cache = False

    def __init__(self, parent, sub_column):
        self.parent = parent
        self.sub_column = sub_column
        if isinstance(self.parent, Label):
            table = self.parent.element.table
        else:
            table = self.parent.table
        super(NestedColumn, self).__init__(
            sub_column.name,
            sub_column.type,
            _selectable=table
        )


@compiles(NestedColumn)
def _comp(element, compiler, **kw):
    from_labeled_label = False
    if isinstance(element.parent, Label):
        from_labeled_label = True
    return "%s.%s" % (
        compiler.process(element.parent,
                         from_labeled_label=from_labeled_label,
                         within_label_clause=False,
                         within_columns_clause=True),
        compiler.visit_column(element, include_table=False),
    )

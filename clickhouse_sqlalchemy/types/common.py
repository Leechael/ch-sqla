import enum
import re
from collections.abc import Mapping
from itertools import count
from typing import Type, Union

from sqlalchemy import types
from sqlalchemy.sql.cache_key import NO_CACHE
from sqlalchemy.sql.functions import Function
from sqlalchemy.sql.type_api import to_instance
from sqlalchemy.util import memoized_property


class ClickHouseTypeEngine(types.TypeEngine):
    def compile(self, dialect=None):
        from clickhouse_sqlalchemy.drivers.base import clickhouse_dialect

        return super(ClickHouseTypeEngine, self).compile(
            dialect=clickhouse_dialect
        )


class String(types.String, ClickHouseTypeEngine):
    pass


class Int(types.Integer, ClickHouseTypeEngine):
    pass


class Float(types.Float, ClickHouseTypeEngine):
    pass


class Boolean(types.Boolean, ClickHouseTypeEngine):
    pass


class JSON(types.JSON, ClickHouseTypeEngine):
    __visit_name__ = 'json'


class Array(ClickHouseTypeEngine):
    __visit_name__ = 'array'

    hashable = False

    def __init__(self, item_type):
        self.item_type = item_type
        self.item_type_impl = to_instance(item_type)
        super(Array, self).__init__()

    def __repr__(self):
        nested_type_str = \
            f'{self.item_type_impl.__module__}.{self.item_type_impl!r}'
        return f'Array({nested_type_str})'

    @property
    def python_type(self):
        return list

    def bind_processor(self, dialect):
        if dialect.driver != 'http':
            return None
        item_processor = self.item_type_impl._cached_bind_processor(dialect)
        if item_processor is None:
            return None

        def process(value):
            if isinstance(value, (list, tuple)):
                return [item_processor(item) for item in value]
            return value

        return process

    def literal_processor(self, dialect):
        item_processor = self.item_type_impl.literal_processor(dialect)

        def process(value):
            processed_value = []
            for x in value:
                if item_processor:
                    x = item_processor(x)
                processed_value.append(x)
            return '[' + ', '.join(processed_value) + ']'
        return process


class Nullable(ClickHouseTypeEngine):
    __visit_name__ = 'nullable'

    def __init__(self, nested_type):
        self.nested_type = to_instance(nested_type)
        super(Nullable, self).__init__()

    def bind_processor(self, dialect):
        if dialect.driver != 'http':
            return None
        inner = self.nested_type._cached_bind_processor(dialect)
        if inner is None:
            return None

        def process(value):
            return None if value is None else inner(value)

        return process


class UUID(String):
    __visit_name__ = 'uuid'

    def literal_processor(self, dialect):
        string_processor = types.String().literal_processor(dialect)

        def process(value):
            return string_processor(str(value))
        return process


class LowCardinality(ClickHouseTypeEngine):
    __visit_name__ = 'lowcardinality'

    def __init__(self, nested_type):
        self.nested_type = to_instance(nested_type)
        super(LowCardinality, self).__init__()

    def __repr__(self):
        nested_type_str = f'{self.nested_type.__module__}.{self.nested_type!r}'
        return f'LowCardinality({nested_type_str})'


class Int8(Int):
    __visit_name__ = 'int8'


class UInt8(Int):
    __visit_name__ = 'uint8'


class Int16(Int):
    __visit_name__ = 'int16'


class UInt16(Int):
    __visit_name__ = 'uint16'


class Int32(Int):
    __visit_name__ = 'int32'


class UInt32(Int):
    __visit_name__ = 'uint32'


class Int64(Int):
    __visit_name__ = 'int64'


class UInt64(Int):
    __visit_name__ = 'uint64'


class Int128(Int):
    __visit_name__ = 'int128'


class UInt128(Int):
    __visit_name__ = 'uint128'


class Int256(Int):
    __visit_name__ = 'int256'


class UInt256(Int):
    __visit_name__ = 'uint256'


class Float32(Float):
    __visit_name__ = 'float32'


class Float64(Float):
    __visit_name__ = 'float64'


class Date(types.Date, ClickHouseTypeEngine):
    __visit_name__ = 'date'


class Date32(types.Date, ClickHouseTypeEngine):
    __visit_name__ = 'date32'


class DateTime(types.DateTime, ClickHouseTypeEngine):
    __visit_name__ = 'datetime'

    def __init__(self, timezone=None):
        super(DateTime, self).__init__()
        self.timezone = timezone


class DateTime64(DateTime, ClickHouseTypeEngine):
    __visit_name__ = 'datetime64'

    def __init__(self, precision=3, timezone=None):
        self.precision = precision
        super(DateTime64, self).__init__(timezone=timezone)


class _ReflectedEnumLabels:
    def __init__(self, options):
        self.options = tuple(options.items())

    def __call__(self, enum_class):
        return [label for label, _ in self.options]


class Enum(types.Enum, ClickHouseTypeEngine):
    __visit_name__ = 'enum'
    native_enum = True

    def __init__(self, *enums, **kw):
        if not enums:
            enums = kw.get('_enums', ())  # passed as keyword

        super(Enum, self).__init__(*enums, **kw, convert_unicode=False)

    @classmethod
    def _from_reflection(cls, name, options):
        enum_name = f'{name}_enum'
        private_prefix = f'_{enum_name}__'
        candidates = (f'_ch_enum_{suffix}' for suffix in count())
        unused_names = (
            candidate for candidate in candidates if candidate not in options
        )
        members = {}
        for label, value in options.items():
            member = label
            # Python reserves _sunder_ and __dunder__ names, but not _ or __.
            # Python 3.9 also raises on a bare private prefix.
            if label in ('', 'mro', private_prefix) or re.fullmatch(
                r'(_{1,2})[^_](?:.*[^_])?\1', label, re.DOTALL
            ):
                member = next(unused_names)
            members[member] = value

        enum_class = enum.Enum(enum_name, members)
        # Private-looking names can become class attributes instead of members.
        kept = enum_class.__members__
        if len(kept) != len(members):
            members = {
                member if member in kept else next(unused_names): value
                for member, value in members.items()
            }
            enum_class = enum.Enum(enum_name, members)

        # Keep SQLAlchemy's bind/result lookup on database labels, not
        # generated Python names. Carry the same mapping through type copies.
        labels = None
        if members.keys() != options.keys():
            labels = _ReflectedEnumLabels(options)
        return cls(enum_class, values_callable=labels)


class Enum8(Enum):
    __visit_name__ = 'enum8'


class Enum16(Enum):
    __visit_name__ = 'enum16'


class Decimal(types.Numeric, ClickHouseTypeEngine):
    __visit_name__ = 'numeric'


class Decimal32(Decimal):
    __visit_name__ = 'decimal32'

    def __init__(self, scale=0, **kw):
        kw['precision'] = 9
        super(Decimal32, self).__init__(scale=scale, **kw)


class Decimal64(Decimal):
    __visit_name__ = 'decimal64'

    def __init__(self, scale=0, **kw):
        kw['precision'] = 18
        super(Decimal64, self).__init__(scale=scale, **kw)


class Decimal128(Decimal):
    __visit_name__ = 'decimal128'

    def __init__(self, scale=0, **kw):
        kw['precision'] = 38
        super(Decimal128, self).__init__(scale=scale, **kw)


class Decimal256(Decimal):
    __visit_name__ = 'decimal256'

    def __init__(self, scale=0, **kw):
        kw['precision'] = 76
        super(Decimal256, self).__init__(scale=scale, **kw)


class FixedString(String):
    __visit_name__ = 'fixedstring'

    def __init__(self, length, **kw):
        self.length = length
        super(FixedString, self).__init__(length=length, **kw)


class IntervalDay(ClickHouseTypeEngine):
    __visit_name__ = 'intervalday'


class IntervalWeek(ClickHouseTypeEngine):
    __visit_name__ = 'intervalweek'


class IntervalMonth(ClickHouseTypeEngine):
    __visit_name__ = 'intervalmonth'


class IntervalYear(ClickHouseTypeEngine):
    __visit_name__ = 'intervalyear'


class IntervalHour(ClickHouseTypeEngine):
    __visit_name__ = 'intervalhour'


class IntervalMinute(ClickHouseTypeEngine):
    __visit_name__ = 'intervalminute'


class IntervalSecond(ClickHouseTypeEngine):
    __visit_name__ = 'intervalsecond'


class IntervalNanosecond(ClickHouseTypeEngine):
    __visit_name__ = 'intervalnanosecond'


class IntervalMicrosecond(ClickHouseTypeEngine):
    __visit_name__ = 'intervalmicrosecond'


class IntervalMillisecond(ClickHouseTypeEngine):
    __visit_name__ = 'intervalmillisecond'


class IntervalQuarter(ClickHouseTypeEngine):
    __visit_name__ = 'intervalquarter'


class Nothing(ClickHouseTypeEngine):
    __visit_name__ = 'nothing'


class Null(ClickHouseTypeEngine):
    __visit_name__ = 'null'


class _TupleValue(tuple):
    """Distinguish typed Tuples from plain Python tuples used as arrays."""


class Tuple(ClickHouseTypeEngine):
    __visit_name__ = 'tuple'

    def __init__(self, *nested_types):
        self.nested_types = nested_types
        super(Tuple, self).__init__()

    @memoized_property
    def _static_cache_key(self):
        fields = []
        for field in self.nested_types:
            name, field_type = field if isinstance(field, tuple) else (
                None, field
            )
            type_key = to_instance(field_type)._static_cache_key
            if type_key is NO_CACHE:
                return NO_CACHE
            fields.append((name, type_key))
        return (type(self), tuple(fields))

    def bind_processor(self, dialect):
        if dialect.driver != 'http':
            return None
        item_processors = [
            to_instance(
                field[1] if isinstance(field, tuple) else field
            )._cached_bind_processor(dialect)
            for field in self.nested_types
        ]

        def process(value):
            if isinstance(value, (tuple, list)):
                items = [
                    proc(item) if proc is not None else item
                    for item, proc in zip(value, item_processors)
                ]
                if len(value) > len(item_processors):
                    items.extend(value[len(item_processors):])
                return _TupleValue(items)
            return value

        return process


class Map(ClickHouseTypeEngine):
    __visit_name__ = 'map'

    def __init__(self, key_type, value_type):
        self.key_type = key_type
        self.value_type = value_type
        super(Map, self).__init__()

    def bind_processor(self, dialect):
        if dialect.driver != 'http':
            return None
        key_proc = to_instance(self.key_type)._cached_bind_processor(dialect)
        val_proc = to_instance(self.value_type)._cached_bind_processor(
            dialect
        )
        if key_proc is None and val_proc is None:
            return None

        def process(value):
            if isinstance(value, Mapping):
                return {
                    (key_proc(k) if key_proc else k): (
                        val_proc(v) if val_proc else v
                    )
                    for k, v in value.items()
                }
            return value

        return process


class AggregateFunction(ClickHouseTypeEngine):
    __visit_name__ = 'aggregatefunction'

    def __init__(
        self,
        agg_func: Union[Function, str],
        *nested_types: Union[Type[ClickHouseTypeEngine], ClickHouseTypeEngine],
    ):
        self.agg_func = agg_func
        self.nested_types = [to_instance(val) for val in nested_types]
        super(AggregateFunction, self).__init__()

    def __repr__(self) -> str:
        type_strs = [f'{val.__module__}.{val!r}' for val in self.nested_types]

        if isinstance(self.agg_func, str):
            agg_str = self.agg_func
        else:
            agg_str = f'sa.func.{self.agg_func}'

        return f"AggregateFunction({agg_str}, {', '.join(type_strs)})"


class SimpleAggregateFunction(ClickHouseTypeEngine):
    __visit_name__ = 'simpleaggregatefunction'

    def __init__(
        self,
        agg_func: Union[Function, str],
        *nested_types: Union[Type[ClickHouseTypeEngine], ClickHouseTypeEngine],
    ):
        self.agg_func = agg_func
        self.nested_types = [to_instance(val) for val in nested_types]
        super(SimpleAggregateFunction, self).__init__()

    def __repr__(self) -> str:
        type_strs = [f'{val.__module__}.{val!r}' for val in self.nested_types]

        if isinstance(self.agg_func, str):
            agg_str = self.agg_func
        else:
            agg_str = f'sa.func.{self.agg_func}'

        return f"SimpleAggregateFunction({agg_str}, {', '.join(type_strs)})"

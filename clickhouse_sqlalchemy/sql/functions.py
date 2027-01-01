from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy import func, literal_column
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import coercions, roles
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import Function, GenericFunction

from clickhouse_sqlalchemy import types

if TYPE_CHECKING:
    from sqlalchemy.sql._typing import _ColumnExpressionArgument

_T = TypeVar('_T', bound=Any)


class quantile(GenericFunction[_T]):
    inherit_cache = True

    def __init__(
        self, level: float, expr: _ColumnExpressionArgument[Any],
        condition: _ColumnExpressionArgument[Any] = None, **kwargs: Any
    ):
        arg: ColumnElement[Any] = coercions.expect(
            roles.ExpressionElementRole, expr, apply_propagate_attrs=self
        )

        args = [arg]
        if condition is not None:
            condition = coercions.expect(
                roles.ExpressionElementRole, condition,
                apply_propagate_attrs=self
            )
            args.append(condition)

        self.level = level

        if isinstance(arg.type, (types.Decimal, types.Float, types.Int)):
            return_type = types.Float64
        elif isinstance(arg.type, types.DateTime):
            return_type = types.DateTime
        elif isinstance(arg.type, types.Date):
            return_type = types.Date
        else:
            return_type = types.Float64

        kwargs['type_'] = return_type
        kwargs['_parsed_args'] = args
        super().__init__(arg, **kwargs)


class quantileIf(quantile[_T]):
    inherit_cache = True


@compiles(quantile, 'clickhouse')
@compiles(quantileIf, 'clickhouse')
def compile_quantile(element, compiler, **kwargs):
    args_str = compiler.function_argspec(element, **kwargs)
    return f'{element.name}({element.level}){args_str}'


def tuple_element(
    expr: _ColumnExpressionArgument[Any],
    index: int,
) -> Function[Any]:
    """Return ``tupleElement(expr, index)`` for a 1-based tuple index."""
    if isinstance(index, bool) or not isinstance(index, int) or index < 1:
        raise ValueError('tuple_element index must be an integer >= 1')
    return func.tupleElement(expr, literal_column(str(index)))


def _register_typed_function(ch_name: str, return_type: Any) -> type:
    return type(
        ch_name,
        (GenericFunction,),
        {
            'name': ch_name,
            'type': return_type,
            'inherit_cache': True,
        },
    )


_TYPED_FUNCTIONS: tuple[tuple[str, Any], ...] = (
    # String
    ('JSONExtractString', types.String),
    ('toString', types.String),
    ('lowerUTF8', types.String),
    ('upperUTF8', types.String),
    ('replaceRegexpOne', types.String),
    ('replaceRegexpAll', types.String),
    ('formatDateTime', types.String),
    ('hex', types.String),
    # Array
    ('emptyArrayString', types.Array(types.String)),
    ('emptyArrayUInt16', types.Array(types.UInt16)),
    # Integer
    ('JSONExtractInt', types.Int64),
    ('toUnixTimestamp64Milli', types.Int64),
    ('JSONExtractUInt', types.UInt64),
    ('generateSnowflakeID', types.UInt64),
    ('toUnixTimestamp', types.UInt32),
    # Boolean
    ('JSONExtractBool', types.Boolean),
    ('isValidJSON', types.Boolean),
    ('JSONHas', types.Boolean),
    ('startsWith', types.Boolean),
    ('endsWith', types.Boolean),
    ('has', types.Boolean),
    ('hasAny', types.Boolean),
    ('hasAll', types.Boolean),
    ('arrayExists', types.Boolean),
    # Date / DateTime
    ('toDate', types.Date),
    ('toMonday', types.Date),
    ('toStartOfMonth', types.Date),
    ('toStartOfHour', types.DateTime),
    ('toStartOfMinute', types.DateTime),
    ('toStartOfDay', types.DateTime),
    ('toStartOfFiveMinutes', types.DateTime),
    ('toStartOfTenMinutes', types.DateTime),
    ('toStartOfFifteenMinutes', types.DateTime),
    ('toStartOfInterval', types.DateTime),
    ('toDateTime64', types.DateTime64),
    ('fromUnixTimestamp64Milli', types.DateTime64),
    ('now64', types.DateTime64),
)

for _fn_name, _fn_type in _TYPED_FUNCTIONS:
    globals()[_fn_name] = _register_typed_function(_fn_name, _fn_type)

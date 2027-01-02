import re
import weakref
from collections.abc import Mapping

from asynch.errors import ServerException as AsynchServerException
from clickhouse_driver.errors import ErrorCodes
from clickhouse_driver.errors import ServerException as NativeServerException
from sqlalchemy import (
    exc, schema, select, text, type_coerce, types as sqltypes, util as sa_util,
)
from sqlalchemy.engine import default, reflection
from sqlalchemy.sql import (
    compiler, elements, type_api, visitors
)
from sqlalchemy.util import (
    warn,
)

from .compilers.ddlcompiler import ClickHouseDDLCompiler
from .compilers.sqlcompiler import ClickHouseSQLCompiler
from .compilers.typecompiler import ClickHouseTypeCompiler
from .http.exceptions import HTTPException
from .reflection import ClickHouseInspector
from .util import (
    _split_option,
    get_inner_spec, parse_arguments, parse_named_type_argument,
    parse_string_literal,
)
from .. import types
from ..exceptions import DatabaseException
from ..sql.external import (
    _check_expanding_param_value,
    _validate_max_expanding_in_size,
    collect_external_tables,
)

# Column specifications
colspecs = {}


_flatten_nested_set_re = re.compile(
    r'^\s*SET\s+(.+?)\s*;?\s*$',
    re.IGNORECASE | re.DOTALL,
)

_missing_table_codes = (ErrorCodes.UNKNOWN_TABLE, ErrorCodes.UNKNOWN_DATABASE)
_http_error_code_re = re.compile(
    r'^\s*Code:\s*([0-9]{1,3})\.\s+DB::Exception:'
)


def _is_missing_table_error(error):
    if isinstance(error, exc.DBAPIError):
        error = error.orig
    if isinstance(error, DatabaseException):
        error = error.orig
    if isinstance(error, (NativeServerException, AsynchServerException)):
        return error.code in _missing_table_codes
    if isinstance(error, HTTPException):
        # HTTPException.code is the HTTP status, not the ClickHouse code.
        match = _http_error_code_re.match(str(error))
        return match is not None and int(match[1]) in _missing_table_codes
    return False


# Type converters
ischema_names = {
    'Int256': types.Int256,
    'Int128': types.Int128,
    'Int64': types.Int64,
    'Int32': types.Int32,
    'Int16': types.Int16,
    'Int8': types.Int8,
    'UInt256': types.UInt256,
    'UInt128': types.UInt128,
    'UInt64': types.UInt64,
    'UInt32': types.UInt32,
    'UInt16': types.UInt16,
    'UInt8': types.UInt8,
    'Date': types.Date,
    'Date32': types.Date32,
    'DateTime': types.DateTime,
    'DateTime64': types.DateTime64,
    'Float64': types.Float64,
    'Float32': types.Float32,
    'Decimal': types.Decimal,
    'Decimal32': types.Decimal32,
    'Decimal64': types.Decimal64,
    'Decimal128': types.Decimal128,
    'Decimal256': types.Decimal256,
    'String': types.String,
    'FixedString': types.FixedString,
    'Bool': types.Boolean,
    'Boolean': types.Boolean,
    'UUID': types.UUID,
    'IPv4': types.IPv4,
    'IPv6': types.IPv6,
    'Enum8': types.Enum8,
    'Enum16': types.Enum16,
    'IntervalDay': types.IntervalDay,
    'IntervalWeek': types.IntervalWeek,
    'IntervalMonth': types.IntervalMonth,
    'IntervalYear': types.IntervalYear,
    'IntervalHour': types.IntervalHour,
    'IntervalMinute': types.IntervalMinute,
    'IntervalSecond': types.IntervalSecond,
    'IntervalNanosecond': types.IntervalNanosecond,
    'IntervalMicrosecond': types.IntervalMicrosecond,
    'IntervalMillisecond': types.IntervalMillisecond,
    'IntervalQuarter': types.IntervalQuarter,
    'Nothing': types.Nothing,
    'Null': types.Null,
    'JSON': types.JSON,
    'Object(\'json\')': types.JSON,
    '_array': types.Array,
    '_nullable': types.Nullable,
    '_lowcardinality': types.LowCardinality,
    '_tuple': types.Tuple,
    '_map': types.Map,
    '_nested': types.Nested,
    '_aggregatefunction': types.AggregateFunction,
    '_simpleaggregatefunction': types.SimpleAggregateFunction,
}


class ClickHouseIdentifierPreparer(compiler.IdentifierPreparer):

    reserved_words = compiler.IdentifierPreparer.reserved_words | set((
        'index',  # reserved in the 'create table' syntax, at least.
    ))
    # Alternatively, use `_requires_quotes = lambda self, value: True`

    def _escape_identifier(self, value):
        value = value.replace(self.escape_quote, self.escape_to_quote)
        return value.replace('%', '%%')


class ClickHouseExecutionContextBase(default.DefaultExecutionContext):
    @classmethod
    def _init_compiled(
        cls, dialect, connection, dbapi_connection, execution_options,
        compiled, parameters, invoked_statement, extracted_parameters,
        cache_hit=default.CacheStats.CACHING_DISABLED,
        **kwargs,
    ):
        cls._validate_nested_insert_parameter_groups(compiled, parameters)
        execution_options = cls._apply_clickhouse_execution_options(
            execution_options, invoked_statement, compiled,
        )
        cls._validate_expanding_in_size(
            dialect, execution_options, compiled, parameters,
            extracted_parameters,
        )
        if (
            'param_dict' not in
            default.DefaultExecutionContext._init_compiled.__code__.co_varnames
        ):
            kwargs.pop('param_dict', None)
        return super(ClickHouseExecutionContextBase, cls)._init_compiled(
            dialect, connection, dbapi_connection, execution_options,
            compiled, parameters, invoked_statement, extracted_parameters,
            cache_hit=cache_hit,
            **kwargs
        )

    @staticmethod
    def _apply_clickhouse_execution_options(
        execution_options, invoked_statement, compiled,
    ):
        statement = invoked_statement
        if not isinstance(statement, elements.ClauseElement):
            statement = getattr(compiled, 'statement', None)

        updates = {}

        stmt_settings = getattr(invoked_statement, '_settings', None)
        if not stmt_settings and compiled is not None:
            stmt_settings = getattr(
                getattr(compiled, 'statement', None), '_settings', None
            )
        if stmt_settings:
            explicit_settings = execution_options.get('settings') or {}
            updates['settings'] = {**stmt_settings, **explicit_settings}

        explicit_ext = execution_options.get('external_tables')
        collected_ext = collect_external_tables(
            statement, existing=explicit_ext,
        )
        if collected_ext or explicit_ext is not None:
            updates['external_tables'] = collected_ext

        if not updates:
            return execution_options
        if hasattr(execution_options, 'union'):
            return execution_options.union(updates)
        return {**execution_options, **updates}

    @staticmethod
    def _validate_expanding_in_size(
        dialect, execution_options, compiled, parameters,
        extracted_parameters,
    ):
        if 'max_expanding_in_size' in execution_options:
            limit = _validate_max_expanding_in_size(
                execution_options['max_expanding_in_size']
            )
        else:
            limit = getattr(dialect, 'max_expanding_in_size', None)

        if limit is None:
            return

        post_compile_params = getattr(compiled, 'post_compile_params', None)
        if not post_compile_params:
            return

        if parameters and len(parameters) > 1:
            return

        raw_params = parameters[0] if parameters else None
        params_map = compiled.construct_params(
            raw_params,
            escape_names=False,
            extracted_parameters=extracted_parameters,
        )
        for bind in post_compile_params:
            if not bind.expanding:
                continue
            escaped_name = compiled.bind_names.get(bind)
            if escaped_name in params_map:
                value = params_map[escaped_name]
            else:
                value = params_map.get(bind.key)
            _check_expanding_param_value(
                escaped_name or bind.key, value, limit,
            )

    @staticmethod
    def _validate_nested_insert_parameter_groups(compiled, parameters):
        """Reject unbound dotted Nested keys and inconsistent batch rows.

        ClickHouse requires every row in a batch to contain the same set
        of columns.  When Nested columns are expanded into ``parent.child``
        keys downstream, a row that omits the whole Nested dict would drop
        *all* of those keys while another row keeps them.  We catch that
        mismatch early so the error message mentions the Nested column name
        rather than the cryptic expanded keys.
        """
        try:
            if not compiled.isinsert or not parameters:
                return

            insert_stmt = compiled.statement
            if (
                insert_stmt.select is not None
                or insert_stmt._values
                or getattr(insert_stmt, '_multi_values', None)
            ):
                return

            table = insert_stmt.table
        except AttributeError:
            return

        nested_columns = ClickHouseDialect._get_nested_insert_columns(table)
        if not nested_columns:
            return

        if not all(isinstance(row, Mapping) for row in parameters):
            return

        # SQLAlchemy would otherwise discard these keys when constructing
        # the parameters, before Nested expansion sees them.
        dotted_children = {
            f'{column.name}.{child.name}': column.key
            for column in nested_columns
            for child in column.type.columns
        }
        for row in parameters:
            for key in row:
                if key not in dotted_children or key in table.c:
                    continue
                if any(
                    key in (bind.key, name)
                    for bind, name in compiled.bind_names.items()
                ):
                    continue
                raise ValueError(
                    "Dotted Nested INSERT parameter %r is not supported. "
                    "Pass child arrays in a mapping under %r instead."
                    % (key, dotted_children[key])
                )

        if len(parameters) <= 1:
            return

        expected = {
            column.key
            for row in parameters
            for column in nested_columns
            if column.key in row
        }
        if not expected:
            return

        for index, row in enumerate(parameters, 1):
            present = {
                column.key
                for column in nested_columns
                if column.key in row
            }
            if present != expected:
                raise ValueError(
                    "Every row in a batch INSERT must include the same "
                    "Nested columns. Expected Nested columns %s in row %s, "
                    "but row has %s. Use empty child arrays for rows with no "
                    "nested values."
                    % (sorted(expected), index, sorted(present))
                )

    @sa_util.memoized_property
    def should_autocommit(self):
        return False  # No DML supported, never autocommit


class ClickHouseDialect(default.DefaultDialect):
    name = 'clickhouse'
    supports_cast = True
    supports_unicode_statements = True
    supports_unicode_binds = True
    supports_sane_rowcount = False
    supports_sane_multi_rowcount = False
    supports_native_decimal = True
    supports_native_boolean = True
    # ClickHouse's / already performs true division.
    div_is_floordiv = False
    non_native_boolean_check_constraint = False
    supports_alter = True
    supports_sequences = False
    supports_native_enum = True  # Do not render check constraints on enums.
    supports_multivalues_insert = True
    supports_statement_cache = True

    supports_comments = True
    inline_comments = True
    renders_insert_values_template = False

    # Dialect related-features
    supports_delete = True
    supports_update = True
    supports_engine_reflection = True
    supports_table_comment_reflection = True

    engine_reflection = True  # Disables engine reflection from URL.
    max_expanding_in_size = None

    max_identifier_length = 127
    default_paramstyle = 'pyformat'
    colspecs = colspecs
    ischema_names = ischema_names
    convert_unicode = True
    returns_unicode_strings = True
    description_encoding = None
    postfetch_lastrowid = False
    forced_server_version_string = None

    preparer = ClickHouseIdentifierPreparer
    type_compiler = ClickHouseTypeCompiler
    statement_compiler = ClickHouseSQLCompiler
    ddl_compiler = ClickHouseDDLCompiler

    construct_arguments = [
        (schema.Table, {
            'data': [],
            'cluster': None,
            'sync': False,
        }),
        (schema.Column, {
            'codec': None,
            'materialized': None,
            'alias': None,
            'after': None,
            'cluster': None,
        }),
    ]

    inspector = ClickHouseInspector

    def __init__(
        self,
        json_serializer=None,
        json_deserializer=None,
        max_expanding_in_size=None,
        **kwargs,
    ):
        default.DefaultDialect.__init__(self, **kwargs)
        self._json_deserializer = json_deserializer
        self._json_serializer = json_serializer
        self.max_expanding_in_size = _validate_max_expanding_in_size(
            max_expanding_in_size
        )
        self._flatten_nested_settings = weakref.WeakKeyDictionary()
        self._warned_flatten_nested_tracking_unavailable = False

    def initialize(self, connection):
        super(ClickHouseDialect, self).initialize(connection)

        version = self.server_version_info

        self.supports_delete = version >= (1, 1, 54388)
        self.supports_update = version >= (18, 12, 14)
        self.supports_engine_reflection = version >= (18, 16)
        self.supports_table_comment_reflection = version >= (21, 6)

    def _execute(self, connection, sql, scalar=False, **kwargs):
        raise NotImplementedError

    @reflection.cache
    def get_view_names(self, connection, schema=None, **kw):
        query = text(
            "SELECT name FROM system.tables WHERE engine LIKE '%View' "
            "AND database = :database"
        )

        database = schema or connection.engine.url.database
        rows = self._execute(connection, query, database=database)
        return [row.name for row in rows]

    def has_table(self, connection, table_name, schema=None, **kw):
        quote = self._quote_table_name
        if schema:
            qualified_name = quote(schema) + '.' + quote(table_name)
        else:
            qualified_name = quote(table_name)
        query = text('EXISTS TABLE {}'.format(qualified_name))
        for r in self._execute(connection, query):
            if r.result == 1:
                return True
        return False

    def _quote_table_name(self, table_name):
        # Use case: `describe table (select ...)`, over a TextClause.
        if isinstance(table_name, elements.TextClause):
            return str(table_name)
        return self.identifier_preparer.quote_identifier(table_name)

    @reflection.cache
    def get_columns(self, connection, table_name, schema=None, **kw):
        quote = self._quote_table_name
        if schema:
            qualified_name = quote(schema) + '.' + quote(table_name)
        else:
            qualified_name = quote(table_name)
        query = 'DESCRIBE TABLE {}'.format(qualified_name)
        try:
            rows = list(self._execute(connection, query))
        except (
            exc.DBAPIError, DatabaseException, NativeServerException,
            AsynchServerException,
        ) as error:
            if (not isinstance(table_name, elements.TextClause)
                    and _is_missing_table_error(error)):
                name = f'{schema}.{table_name}' if schema else table_name
                raise exc.NoSuchTableError(name) from error
            raise

        return [
            self._get_column_info(
                r.name, r.type, r.default_type, r.default_expression,
                getattr(r, 'comment', None)
            ) for r in rows
        ]

    def _get_column_info(self, name, format_type, default_type,
                         default_expression, comment):
        col_type = self._get_column_type(name, format_type)
        col_default = self._get_column_default(default_type,
                                               default_expression)
        result = {
            'name': name,
            'type': col_type,
            'nullable': format_type.startswith('Nullable('),
            'default': col_default,
            'comment': comment or None
        }
        return result

    def _get_column_default(self, default_type, default_expression):
        if default_type == 'DEFAULT':
            return default_expression
        return None

    def _get_column_type(self, name, spec):
        if spec.startswith('Array'):
            inner = get_inner_spec(spec)
            coltype = self.ischema_names['_array']
            return coltype(self._get_column_type(name, inner))

        elif spec.startswith('FixedString'):
            length = int(spec[12:-1])
            return self.ischema_names['FixedString'](length)

        elif spec.startswith('Nullable'):
            inner = get_inner_spec(spec)
            coltype = self.ischema_names['_nullable']
            return coltype(self._get_column_type(name, inner))

        elif spec.startswith('LowCardinality'):
            inner = get_inner_spec(spec)
            coltype = self.ischema_names['_lowcardinality']
            return coltype(self._get_column_type(name, inner))

        elif spec.startswith('AggregateFunction'):
            params = get_inner_spec(spec)

            arguments = parse_arguments(params)
            agg_func, inner = arguments[0], arguments[1:]

            inner_types = [
                self._get_column_type(name, param)
                for param in inner
            ]
            coltype = self.ischema_names['_aggregatefunction']
            return coltype(agg_func, *inner_types)

        elif spec.startswith('SimpleAggregateFunction'):
            params = get_inner_spec(spec)

            arguments = parse_arguments(params)
            agg_func, inner = arguments[0], arguments[1:]

            inner_types = [
                self._get_column_type(name, param)
                for param in inner
            ]
            coltype = self.ischema_names['_simpleaggregatefunction']
            return coltype(agg_func, *inner_types)

        elif spec.startswith('Tuple'):
            inner = get_inner_spec(spec)
            coltype = self.ischema_names['_tuple']
            inner_types = []
            for arg in parse_arguments(inner):
                arg_name, type_spec = parse_named_type_argument(arg)
                col_type = self._get_column_type(name, type_spec)
                if arg_name:
                    inner_types.append((arg_name, col_type))
                else:
                    inner_types.append(col_type)
            return coltype(*inner_types)

        elif spec.startswith('Map'):
            inner = get_inner_spec(spec)
            coltype = self.ischema_names['_map']
            inner_types = [
                self._get_column_type(name, t)
                for t in parse_arguments(inner)
            ]
            return coltype(*inner_types)

        elif spec.startswith('Nested'):
            inner = get_inner_spec(spec)
            columns = []
            for arg in parse_arguments(inner):
                arg_name, type_spec = parse_named_type_argument(arg)
                if not arg_name:
                    warn("Did not recognize nested column '%s' of column '%s'"
                         % (arg, name))
                    return sqltypes.NullType
                columns.append(
                    schema.Column(
                        arg_name,
                        type_api.to_instance(
                            self._get_column_type(arg_name, type_spec)
                        )
                    )
                )

            coltype = self.ischema_names['_nested']
            return coltype(*columns)

        elif spec.startswith('Enum'):
            pos = spec.find('(')
            type = spec[:pos]
            coltype = self.ischema_names[type]

            options = dict()
            if pos >= 0:
                options = self._parse_options(
                    spec[pos + 1: spec.rfind(')')]
                )
            if not options:
                return sqltypes.NullType

            return coltype._from_reflection(name, options)

        elif spec.startswith('Decimal'):
            if spec.startswith('Decimal32'):
                coltype = self.ischema_names['Decimal32']
                return coltype(self._parse_decimal_scale(spec))
            elif spec.startswith('Decimal64'):
                coltype = self.ischema_names['Decimal64']
                return coltype(self._parse_decimal_scale(spec))
            elif spec.startswith('Decimal128'):
                coltype = self.ischema_names['Decimal128']
                return coltype(self._parse_decimal_scale(spec))
            elif spec.startswith('Decimal256'):
                coltype = self.ischema_names['Decimal256']
                return coltype(self._parse_decimal_scale(spec))
            else:
                coltype = self.ischema_names['Decimal']
                return coltype(*self._parse_decimal_params(spec))
        elif spec.startswith('Interval'):
            try:
                return self.ischema_names[spec]
            except KeyError:
                warn("Did not recognize type '%s' of column '%s'" %
                     (spec, name))
                return sqltypes.NullType
        elif spec.startswith('DateTime64'):
            coltype = self.ischema_names['DateTime64']
            return coltype(*self._parse_detetime64_params(spec))
        elif spec.startswith('DateTime'):
            coltype = self.ischema_names['DateTime']
            return coltype(*self._parse_detetime_params(spec))
        elif spec.startswith('JSON(') and spec.endswith(')'):
            return self.ischema_names['JSON']
        else:
            try:
                return self.ischema_names[spec]
            except KeyError:
                warn("Did not recognize type '%s' of column '%s'" %
                     (spec, name))
                return sqltypes.NullType

    @staticmethod
    def _parse_decimal_params(spec):
        inner_spec = get_inner_spec(spec)
        precision, scale = inner_spec.split(',')
        return int(precision.strip()), int(scale.strip())

    @staticmethod
    def _parse_decimal_scale(spec):
        inner_spec = get_inner_spec(spec)
        return int(inner_spec.strip())

    @staticmethod
    def _parse_detetime64_params(spec):
        inner_spec = get_inner_spec(spec)
        if not inner_spec:
            return []
        params = list(parse_arguments(inner_spec))
        params[0] = int(params[0])
        if len(params) > 1:
            params[1] = parse_string_literal(params[1])
        return params

    @staticmethod
    def _parse_detetime_params(spec):
        inner_spec = get_inner_spec(spec)
        if not inner_spec:
            return []
        return [parse_string_literal(inner_spec)]

    @staticmethod
    def _parse_options(option_string):
        options = dict()
        for option in parse_arguments(option_string):
            if not option:
                continue

            name, value = _split_option(option)
            name = parse_string_literal(name)
            options[name] = int(value.strip())

        return options

    @reflection.cache
    def get_schema_names(self, connection, **kw):
        rows = self._execute(connection, 'SHOW DATABASES')
        return [row.name for row in rows]

    @reflection.cache
    def get_foreign_keys(self, connection, table_name, schema=None, **kw):
        # No support for foreign keys.
        return []

    @reflection.cache
    def get_pk_constraint(self, connection, table_name, schema=None, **kw):
        if not self.supports_engine_reflection:
            return {}

        if schema:
            query = (("SELECT primary_key FROM system.tables "
                     "WHERE database='{}' AND name='{}'")
                     .format(schema, table_name))
        else:
            query = (
                "SELECT primary_key FROM system.tables WHERE name='{}'"
            ).format(table_name)

        rows = self._execute(connection, query)
        for r in rows:
            primary_keys = r.primary_key
            if primary_keys:
                return {
                    "constrained_columns": tuple(primary_keys.split(", ")),
                }
        return {}

    @reflection.cache
    def get_indexes(self, connection, table_name, schema=None, **kw):
        # No support for indexes.
        return []

    @reflection.cache
    def get_table_names(self, connection, schema=None, **kw):
        query = text(
            "SELECT name FROM system.tables "
            "WHERE engine NOT LIKE '%View' "
            "AND name NOT LIKE '.inner%' "
            "AND database = :database"
        )

        database = schema or connection.engine.url.database
        rows = self._execute(connection, query, database=database)
        return [row.name for row in rows]

    @reflection.cache
    def get_engine(self, connection, table_name, schema=None, **kw):
        columns = [
            'name', 'engine_full', 'engine', 'partition_key', 'sorting_key',
            'primary_key', 'sampling_key'
        ]

        database = schema if schema else connection.engine.url.database

        query = text(
            'SELECT {} FROM system.tables '
            'WHERE database = :database AND name = :name'
            .format(', '.join(columns))
        )

        rows = self._execute(
            connection, query, database=database, name=table_name
        )

        row = next(rows, None)

        if row:
            return {x: getattr(row, x, None) for x in columns}

    @reflection.cache
    def get_table_comment(self, connection, table_name, schema=None, **kw):
        if not self.supports_table_comment_reflection:
            raise NotImplementedError()

        database = schema if schema else connection.engine.url.database

        query = text(
            'SELECT comment FROM system.tables '
            'WHERE database = :database AND name = :name'
        )
        comment = self._execute(
            connection, query, database=database, name=table_name, scalar=True
        )
        return {'text': comment or None}

    def get_isolation_level_values(self, dbapi_connection):
        return ['AUTOCOMMIT']

    def get_default_isolation_level(self, dbapi_connection):
        return 'AUTOCOMMIT'

    def get_isolation_level(self, dbapi_connection):
        return 'AUTOCOMMIT'

    def set_isolation_level(self, dbapi_connection, level):
        # ClickHouse has no regular transactional isolation levels.
        pass

    def detect_autocommit_setting(self, dbapi_connection):
        return True

    def do_begin(self, dbapi_connection):
        # SQLAlchemy keeps a transaction lifecycle even in autocommit mode.
        pass

    def do_commit(self, dbapi_connection):
        # ClickHouse statements are committed by the server as they execute.
        pass

    def do_rollback(self, dbapi_connection):
        # No support for transactions.
        pass

    def do_savepoint(self, connection, name):
        raise NotImplementedError('ClickHouse does not support SAVEPOINT')

    def do_rollback_to_savepoint(self, connection, name):
        raise NotImplementedError('ClickHouse does not support SAVEPOINT')

    def do_release_savepoint(self, connection, name):
        raise NotImplementedError('ClickHouse does not support SAVEPOINT')

    def do_executemany(self, cursor, statement, parameters, context=None):
        # render single insert inplace
        if (
            context
            and context.isinsert
            and context.compiled.insert_single_values_expr
            and not len(context.compiled_parameters[0])
        ):
            parameters = None

        statement, parameters = self._prepare_flattened_nested_insert(
            statement, parameters, context, cursor
        )
        cursor.executemany(statement, parameters, context=context)

    def do_execute(self, cursor, statement, parameters, context=None):
        statement, parameters = self._prepare_flattened_nested_insert(
            statement, parameters, context, cursor
        )
        cursor.execute(statement, parameters, context=context)
        if self.driver != 'http':
            self._remember_flatten_nested_setting(statement, cursor)

    def _prepare_flattened_nested_insert(
        self, statement, parameters, context=None, cursor=None
    ):
        """Expand dict-style Nested payloads before the driver sees them.

        ClickHouse with ``flatten_nested=1`` stores each Nested child as a
        separate ``Array`` column named ``parent.child``.  SQLAlchemy's
        compiler does not know about this flattening, so a parameter dict
        such as ``{'nested': {'a': [1], 'b': [2]}}`` must be turned into
        ``{'nested.a': [1], 'nested.b': [2]}`` and the INSERT statement
        rewritten to reference those dotted columns.

        If ``flatten_nested=0`` is active, we refuse Nested payloads with a
        clear error because the unflattened array-of-structs shape is not yet
        supported.
        """
        try:
            if not context.isinsert or not parameters:
                return statement, parameters

            insert_stmt = context.compiled.statement
            if (
                insert_stmt.select is not None
                or getattr(insert_stmt, '_multi_values', None)
            ):
                return statement, parameters

            table = insert_stmt.table
        except AttributeError:
            return statement, parameters

        nested_columns = self._get_nested_insert_columns(table)
        if not nested_columns:
            return statement, parameters

        is_many = isinstance(parameters, (list, tuple))
        rows = parameters if is_many else [parameters]
        if not all(isinstance(row, Mapping) for row in rows):
            return statement, parameters

        base_bind_names = getattr(context.compiled, 'escaped_bind_names', {})
        bind_names, inline_exprs, bind_by_key = (
            self._extract_insert_values_metadata(
                table, insert_stmt, context.compiled, base_bind_names
            )
        )
        if inline_exprs and is_many and len(rows) > 1:
            return statement, parameters

        if self._flatten_nested_disabled(context, cursor):
            if any(
                bind_names.get(column.key, column.key) in row
                for row in rows
                for column in nested_columns
            ):
                raise NotImplementedError(
                    "flatten_nested=0 insert support is not implemented. "
                    "Use flatten_nested=1 with {'nested': {'child': [...]}} "
                    "or issue raw ClickHouse SQL for unflattened Nested "
                    "payloads."
                )
            return statement, parameters

        expanded = []
        changed = False
        for row in rows:
            expanded_row, row_changed = self._expand_nested_insert_row(
                row, nested_columns, bind_names
            )
            changed = changed or row_changed
            expanded.append(expanded_row)

        if not changed:
            return statement, parameters

        self._validate_expanded_nested_rows(expanded)
        for column in table.columns:
            default = column.default
            bind_name = bind_names.get(column.key, column.key)
            if (
                default is None or not default.is_clause_element
                or column in inline_exprs
                or bind_name in expanded[0]
            ):
                continue

            # Native batch inserts cannot carry inline SQL expressions.
            # Evaluate client-side SQL defaults before sending flattened rows.
            default_query = select(type_coerce(default.arg, column.type))
            processor = column.type._cached_bind_processor(self)
            for row in expanded:
                value = context.root_connection.scalar(
                    default_query, execution_options=context.execution_options
                )
                row[bind_name] = processor(value) if processor else value

        schema_translate_map = context.execution_options.get(
            'schema_translate_map'
        )
        compiler = self.statement_compiler(
            self, insert_stmt, schema_translate_map=schema_translate_map
        )
        include_values = (
            self.renders_insert_values_template or bool(inline_exprs)
        )
        child_bind_names = None
        if include_values:
            child_bind_names = self._build_nested_child_bind_names(
                table, expanded[0], compiler
            )
        statement = self._render_flattened_nested_insert(
            table, expanded[0], insert_stmt,
            include_values_template=include_values,
            bind_names=bind_names, schema_translate_map=schema_translate_map,
            child_bind_names=child_bind_names, compiler=compiler,
            inline_exprs=inline_exprs, bind_by_key=bind_by_key,
        )
        driver_rows = expanded
        if include_values:
            if any(k != v for k, v in child_bind_names.items()):
                driver_rows = [
                    {child_bind_names.get(key, key): value
                     for key, value in row.items()}
                    for row in expanded
                ]
        else:
            physical_names = {
                bind_names.get(column.key, column.key): column.name
                for column in table.columns
                if not isinstance(column.type, types.Nested)
            }
            driver_rows = [
                {physical_names.get(key, key): value
                 for key, value in row.items()}
                for row in expanded
            ]
        parameters = driver_rows if is_many else driver_rows[0]

        return statement, parameters

    @staticmethod
    def _extract_insert_values_metadata(
        table, insert_stmt, compiled, base_bind_names
    ):
        """Return ``(bind_names, inline_exprs, bind_by_key)`` for INSERT."""
        values = getattr(insert_stmt, '_values', None)
        if not values:
            return base_bind_names, {}, {}

        bind_by_key = {
            bind.key: name
            for bind, name in getattr(compiled, 'bind_names', {}).items()
        }
        effective_bind_names = dict(base_bind_names)
        inline_exprs = {}
        missing = object()

        for column in table.columns:
            expr = missing
            for key in (column, column.key, column.name):
                if key in values:
                    expr = values[key]
                    break
            if expr is missing:
                continue
            if isinstance(expr, elements.BindParameter):
                bound_name = bind_by_key.get(expr.key)
                if bound_name is not None:
                    effective_bind_names[column.key] = bound_name
            elif isinstance(expr, elements.ClauseElement):
                inline_exprs[column] = expr

        return effective_bind_names, inline_exprs, bind_by_key

    @staticmethod
    def _bind_inline_expr_params(compiler, expr, bind_by_key):
        if bind_by_key:
            for element in visitors.iterate(expr, {}):
                if (
                    isinstance(element, elements.BindParameter)
                    and element.key in bind_by_key
                ):
                    bname = bind_by_key[element.key]
                    compiler.bind_names[element] = bname
                    compiler.binds[bname] = element
        return expr

    @staticmethod
    def _get_nested_insert_columns(table):
        """Return all ``Nested`` columns on *table*.

        Re-evaluated on every call so that ``append_column`` and
        ``extend_existing=True`` table redefinitions are always
        visible.  The iteration is cheap (dozens of columns at most)
        and avoids stale-cache bugs.
        """
        return tuple(
            c for c in table.columns if isinstance(c.type, types.Nested)
        )

    @staticmethod
    def _validate_expanded_nested_rows(rows):
        """Ensure every expanded row has the exact same keys."""
        expected = set(rows[0])
        for index, row in enumerate(rows[1:], 2):
            current = set(row)
            if current != expected:
                raise ValueError(
                    "Batch INSERT rows must use the same columns after "
                    "Nested expansion. Row 1 has columns %s, but row %s "
                    "has columns %s."
                    % (
                        sorted(expected),
                        index,
                        sorted(current),
                    )
                )

    def _flatten_nested_disabled(self, context, cursor=None):
        """Return ``True`` if the connection uses ``flatten_nested=0``.

        Checked in priority order:
        1. ``execution_options['settings']['flatten_nested']``
        2. The underlying transport's stored settings:
           - HTTP: ``transport.ch_settings['flatten_nested']``
           - Native: ``transport.settings['flatten_nested']``
        3. The most recent ``SET flatten_nested = X`` on this connection
        """
        try:
            option_setting = (
                context.execution_options['settings']['flatten_nested']
            )
        except (AttributeError, KeyError, TypeError):
            option_setting = None
        if self._is_false_setting(option_setting):
            return True
        if self._is_true_setting(option_setting):
            return False

        transport_setting = self._get_transport_flatten_nested_setting(
            cursor
        )
        if self._is_false_setting(transport_setting):
            return True
        if self._is_true_setting(transport_setting):
            return False

        return self._is_false_setting(
            self._get_remembered_flatten_nested_setting(cursor)
        )

    @staticmethod
    def _get_transport_flatten_nested_setting(cursor):
        """Read ``flatten_nested`` from the driver-specific transport.

        HTTP driver stores settings as ``transport.ch_settings`` (a dict
        of str→str).  Native driver stores them as ``transport.settings``
        (``clickhouse_driver.Client.settings``, also a str→str dict).

        Asynch stores settings in the underlying proto Connection's
        ``settings`` dict at ``cursor._connection._connection.settings``.
        """
        if cursor is None:
            return None
        try:
            transport = cursor._connection.transport
        except AttributeError:
            pass
        else:
            # HTTP driver (RequestsTransport)
            try:
                ch_settings = transport.ch_settings
            except AttributeError:
                pass
            else:
                if isinstance(ch_settings, Mapping):
                    return ch_settings.get('flatten_nested')

            # Native driver (clickhouse_driver.Client)
            try:
                native_settings = transport.settings
            except AttributeError:
                pass
            else:
                if isinstance(native_settings, Mapping):
                    return native_settings.get('flatten_nested')

            return None

        # asynch driver: cursor._connection is asynch.connection.Connection,
        # which wraps proto Connection that holds settings.
        try:
            proto_conn = cursor._connection._connection
            proto_settings = proto_conn.settings
        except AttributeError:
            pass
        else:
            if isinstance(proto_settings, Mapping):
                return proto_settings.get('flatten_nested')

        return None

    def _remember_flatten_nested_setting(self, statement, cursor):
        """Cache the value of a ``SET flatten_nested = X`` statement.

        Native and asynch cursors do not expose the current session settings,
        so we intercept the SET statement itself and stash the value on the
        dialect instance keyed by the underlying DBAPI connection.
        """
        if not isinstance(statement, str):
            return

        match = _flatten_nested_set_re.match(statement)
        if match is None:
            return

        try:
            connection = cursor._connection
        except AttributeError:
            return

        setting = self._find_flatten_nested_set_value(match.group(1))
        if setting is None:
            return

        self._remember_connection_flatten_nested(connection, setting)

    @staticmethod
    def _find_flatten_nested_set_value(settings):
        # This splitter is only used to locate a scalar flatten_nested
        # assignment in a SET list. It is not a full ClickHouse SET parser.
        for item in parse_arguments(settings):
            if '=' not in item:
                continue

            key, value = item.split('=', 1)
            key = key.strip().strip('`"').lower()
            if key == 'flatten_nested':
                return parse_string_literal(value)
        return None

    def _remember_connection_flatten_nested(self, connection, setting):
        try:
            self._flatten_nested_settings[connection] = setting
        except TypeError:
            if not self._warned_flatten_nested_tracking_unavailable:
                warn(
                    "flatten_nested SET tracking is unavailable for this "
                    "driver connection because it cannot be weak-referenced"
                )
                self._warned_flatten_nested_tracking_unavailable = True

    def _get_remembered_flatten_nested_setting(self, cursor):
        """Retrieve the cached ``flatten_nested`` value for this connection."""
        try:
            connection = cursor._connection
        except AttributeError:
            return None

        try:
            return self._flatten_nested_settings[connection]
        except (KeyError, TypeError):
            return None

    @staticmethod
    def _is_false_setting(value):
        # Accept scalar settings with or without SQL string-literal quotes.
        if value is None:
            return False
        if isinstance(value, bool):
            return not value
        if isinstance(value, int):
            return value == 0
        if isinstance(value, str):
            return parse_string_literal(value).strip().lower() in (
                '0', 'false'
            )
        return False

    @staticmethod
    def _is_true_setting(value):
        # Accept scalar settings with or without SQL string-literal quotes.
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value != 0
        if isinstance(value, str):
            return parse_string_literal(value).strip().lower() in (
                '1', 'true'
            )
        return False

    @staticmethod
    def _expand_nested_insert_row(row, nested_columns, bind_names=None):
        """Expand a Nested mapping to dotted keys for flatten_nested=1.

        Turns ``{'nested': {'child': [...]}}`` into
        ``{'nested.child': [...]}``.

        Validates that every required child column is present and rejects
        row-oriented array payloads (unsupported).
        """
        expanded = dict(row)
        changed = False
        bind_names = bind_names or {}

        for column in nested_columns:
            bind_name = bind_names.get(column.key, column.key)
            if bind_name not in expanded:
                continue

            for child in column.type.columns:
                if isinstance(child.type, types.Nested):
                    raise NotImplementedError(
                        "Nested child '%s.%s' is not supported for inserts; "
                        "only one-level Nested columns can be inserted."
                        % (column.name, child.name)
                    )

            nested_value = expanded[bind_name]
            if isinstance(nested_value, (list, tuple)):
                raise NotImplementedError(
                    "Row-oriented Nested payloads are not supported. For "
                    "flatten_nested=1, use {'%s': {'child': [...]}} "
                    "instead. flatten_nested=0 insert support is not "
                    "implemented."
                    % column.name
                )
            if not isinstance(nested_value, Mapping):
                raise TypeError(
                    "Nested column '%s' expects a mapping of child names to "
                    "arrays for flatten_nested=1" % column.name
                )

            changed = True
            expanded.pop(bind_name)
            child_names = {child.name for child in column.type.columns}
            provided_names = set(nested_value)
            extra_names = provided_names - child_names
            if extra_names:
                raise ValueError(
                    "Nested column '%s' got unknown child keys %s. "
                    "Expected child keys are %s."
                    % (
                        column.name,
                        sorted(extra_names),
                        sorted(child_names),
                    )
                )
            missing_names = child_names - provided_names
            if missing_names:
                raise ValueError(
                    "Nested column '%s' is missing child keys %s. "
                    "Provided child keys are %s."
                    % (
                        column.name,
                        sorted(missing_names),
                        sorted(provided_names),
                    )
                )
            lengths = set()
            for child in column.type.columns:
                name = '%s.%s' % (column.name, child.name)
                values = nested_value[child.name]
                if not isinstance(values, (list, tuple)):
                    raise TypeError(
                        "Nested child '%s' expects an array (list or tuple)"
                        % name
                    )
                lengths.add(len(values))
                expanded[name] = values
            if len(lengths) > 1:
                raise ValueError(
                    "Nested column '%s' requires child arrays of the same "
                    "length" % column.name
                )

        return expanded, changed

    @staticmethod
    def _build_nested_child_bind_names(table, row, compiler):
        """Map ``parent.child`` keys to pyformat-safe bind names."""
        escape_chars = compiler.bindname_escape_characters
        used = set(row)
        child_bind_names = {}

        for column in table.columns:
            if not isinstance(column.type, types.Nested):
                continue
            child_keys = [
                '%s.%s' % (column.name, child.name)
                for child in column.type.columns
            ]
            if not all(key in row for key in child_keys):
                continue

            for raw_name in child_keys:
                if not any(ch in escape_chars for ch in raw_name):
                    child_bind_names[raw_name] = raw_name
                    continue

                escaped = ''.join(
                    escape_chars.get(ch, ch) for ch in raw_name
                )
                candidate = escaped
                suffix = 1
                while candidate in used:
                    candidate = '%s_%d' % (escaped, suffix)
                    suffix += 1
                used.add(candidate)
                child_bind_names[raw_name] = candidate

        return child_bind_names

    def _render_flattened_nested_insert(
        self, table, row, insert_stmt, include_values_template,
        bind_names=None, schema_translate_map=None,
        child_bind_names=None, compiler=None,
        inline_exprs=None, bind_by_key=None,
    ):
        """Build the INSERT text with dotted Nested column names.

        Caller must validate every expanded row has this same key set before
        using the first row to render the structured INSERT column list.
        Future ClickHouse-specific INSERT modifiers must be forwarded here.
        """
        if compiler is None:
            compiler = self.statement_compiler(
                self, insert_stmt, schema_translate_map=schema_translate_map
            )
        if include_values_template and child_bind_names is None:
            child_bind_names = self._build_nested_child_bind_names(
                table, row, compiler
            )
        preparer = compiler.preparer
        columns = []
        binds = []
        bind_names = bind_names or {}

        for column in table.columns:
            if isinstance(column.type, types.Nested):
                if inline_exprs and column in inline_exprs:
                    expr = self._bind_inline_expr_params(
                        compiler, inline_exprs[column], bind_by_key
                    )
                    columns.append(preparer.format_column(column))
                    binds.append(compiler.process(expr))
                    continue
                child_keys = [
                    '%s.%s' % (column.name, child.name)
                    for child in column.type.columns
                ]
                if not all(key in row for key in child_keys):
                    continue

                for child in column.type.columns:
                    raw_name = '%s.%s' % (column.name, child.name)
                    bind_name = (
                        child_bind_names.get(raw_name, raw_name)
                        if child_bind_names is not None
                        else raw_name
                    )
                    columns.append(
                        '%s.%s' % (
                            preparer.quote(column.name),
                            preparer.quote(child.name)
                        )
                    )
                    binds.append('%%(%s)s' % bind_name)
                continue

            if inline_exprs and column in inline_exprs:
                expr = self._bind_inline_expr_params(
                    compiler, inline_exprs[column], bind_by_key
                )
                columns.append(preparer.format_column(column))
                binds.append(compiler.process(expr))
                continue

            bind_name = bind_names.get(column.key, column.key)
            if bind_name in row:
                columns.append(preparer.format_column(column))
                binds.append('%%(%s)s' % bind_name)

        cte_prefix, hint_prefix = self._render_insert_prefixes(compiler)
        text = '%sINSERT%s INTO %s (%s) VALUES' % (
            cte_prefix,
            hint_prefix,
            preparer.format_table(table), ', '.join(columns)
        )
        if include_values_template:
            text += ' (%s)' % ', '.join(binds)
        if schema_translate_map:
            text = preparer._render_schema_translates(
                text, schema_translate_map
            )
        return text

    def _render_insert_prefixes(self, compiler):
        """Render INSERT statement prefixes (CTE WITH clause, hints).

        Returns ``(cte_prefix, hint_prefix)`` where *cte_prefix* is the
        ``WITH ...`` clause (with trailing space) and *hint_prefix* is the
        space-separated ``prefix_with()`` hints.
        """
        insert_stmt = compiler.statement
        cte_prefix = ''
        ctes = compiler.ctes
        if ctes:
            cte_clauses = list(ctes.values())
            if cte_clauses:
                cte_prefix = 'WITH ' + ', '.join(cte_clauses) + ' '

        hint_prefix = ''
        hint_clauses = []
        for clause, dialect_name in insert_stmt._prefixes:
            if dialect_name in ('*', self.name):
                hint_clauses.append(compiler.process(clause))
        if hint_clauses:
            hint_prefix = ' ' + ' '.join(hint_clauses)

        return cte_prefix, hint_prefix

    def _check_unicode_returns(self, connection, additional_tests=None):
        return True

    def _check_unicode_description(self, connection):
        return True

    def _get_server_version_info(self, connection):
        version = self.forced_server_version_string

        if version is None:
            version = self._execute(
                connection, 'select version()', scalar=True
            )

        # The first three are numeric, but the last is an alphanumeric build.
        return tuple(int(p) if p.isdigit() else p for p in version.split('.'))

    def _get_default_schema_name(self, connection):
        return self._execute(
            connection, 'select currentDatabase()', scalar=True
        )

    def connect(self, *cargs, **cparams):
        self.forced_server_version_string = cparams.pop(
            'server_version', self.forced_server_version_string)
        return super(ClickHouseDialect, self).connect(*cargs, **cparams)


clickhouse_dialect = ClickHouseDialect()

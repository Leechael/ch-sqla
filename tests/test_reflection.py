import enum
from types import SimpleNamespace

import pytest
from asynch.errors import ServerException as AsynchServerException
from clickhouse_driver.errors import NetworkError, ServerException
from requests.exceptions import ConnectionError
from sqlalchemy import Column, exc, func, inspect, text, types as sa_types
from sqlalchemy.sql.type_api import to_instance

from clickhouse_sqlalchemy import types, engines, Table
from clickhouse_sqlalchemy.drivers.base import ClickHouseDialect
from clickhouse_sqlalchemy.drivers.http.exceptions import HTTPException
from clickhouse_sqlalchemy.exceptions import DatabaseException

from tests.testcase import BaseTestCase
from tests.util import require_server_version, with_native_and_http_sessions


def _http_error(body, status):
    orig = HTTPException(body)
    orig.code = status
    return DatabaseException(orig)


@pytest.fixture(params=['http', 'native', 'native-stream', 'asynch'])
def describe_error(request):
    def error(code):
        message = 'Code: {}. DB::Exception: DESCRIBE failed'.format(code)
        if request.param == 'http':
            return _http_error(message, 404 if code in (60, 81) else 500)
        if request.param == 'native-stream':
            return ServerException(message, code=code)
        if request.param == 'native':
            return DatabaseException(ServerException(message, code=code))
        return exc.DBAPIError.instance(
            'DESCRIBE TABLE missing', {},
            AsynchServerException(message, code=code), AsynchServerException,
        )

    return error


@pytest.fixture(params=[False, True], ids=['execute', 'iterate'])
def failing_describe(monkeypatch, request):
    def dialect_with_error(error):
        dialect = ClickHouseDialect()

        def rows():
            yield SimpleNamespace(
                name='x', type='UInt8', default_type='', default_expression='',
            )
            raise error

        def execute(connection, statement):
            if request.param:
                return rows()
            raise error

        monkeypatch.setattr(dialect, '_execute', execute)
        return dialect

    return dialect_with_error


@pytest.mark.parametrize('schema,code', [(None, 60), ('missing_schema', 81)])
def test_describe_missing_table(
    failing_describe, describe_error, schema, code,
):
    error = describe_error(code)
    dialect = failing_describe(error)

    with pytest.raises(exc.NoSuchTableError) as caught:
        dialect.get_columns(None, 'missing_table', schema=schema)

    expected = 'missing_schema.missing_table' if schema else 'missing_table'
    assert caught.value.args == (expected,)
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    'code', [62, 497, 516], ids=['syntax', 'grant', 'auth'],
)
def test_describe_preserves_other_server_errors(
    failing_describe, describe_error, code,
):
    error = describe_error(code)
    dialect = failing_describe(error)

    with pytest.raises(type(error)) as caught:
        dialect.get_columns(None, 'existing_table')

    assert caught.value is error


def test_describe_preserves_subquery_error(failing_describe, describe_error):
    error = describe_error(60)
    dialect = failing_describe(error)

    with pytest.raises(type(error)) as caught:
        dialect.get_columns(None, text('(SELECT * FROM missing_table)'))

    assert caught.value is error


@pytest.mark.parametrize('error', [
    _http_error('Not found: Code: 60. DB::Exception: missing_table', 404),
    ConnectionError('connection failed'),
    DatabaseException(NetworkError('connection failed')),
    ValueError('malformed response'),
])
def test_describe_preserves_non_server_errors(failing_describe, error):
    dialect = failing_describe(error)

    with pytest.raises(type(error)) as caught:
        dialect.get_columns(None, 'existing_table')

    assert caught.value is error


@pytest.mark.parametrize('enum_type, multiplier', [
    (types.Enum8, 1), (types.Enum16, 256),
])
@pytest.mark.parametrize('labels, reserved', [
    (('first', 'second'), ()),
    (('', 'mro', '_', '__', '_ch_enum_0', '_ch_enum_1', "quote'",
      'back\\slash'), ('', 'mro')),
    (('first', '__doc__'), ('__doc__',)),
    (('first', '_ignore_'), ('_ignore_',)),
    (
        ('_status_enum__private', '_ch_enum_0', '_status_enum___private',
         '_ch_enum_1', '_status_enum__', '_status_enum__public__',
         '_other_enum__private'),
        ('_status_enum__private', '_status_enum___private', '_status_enum__'),
    ),
], ids=['ordinary', 'collisions', 'dunder', 'sunder', 'mangled'])
def test_reflected_enum_labels(
    monkeypatch, enum_type, multiplier, labels, reserved,
):
    values = [(i - 1) * multiplier for i in range(len(labels))]
    escaped = {"quote'": r"quote\'", 'back\\slash': r'back\\slash'}
    options = ', '.join(
        "'{}' = {}".format(escaped.get(label, label), value)
        for label, value in zip(labels, values)
    )
    spec = f'{enum_type.__name__}({options})'
    row = SimpleNamespace(
        name='status', type=spec, default_type='', default_expression='',
    )
    dialect = ClickHouseDialect()
    monkeypatch.setattr(dialect, '_execute', lambda *_: [row])

    reflected = to_instance(dialect.get_columns(None, 'example')[0]['type'])
    assert isinstance(reflected, enum_type)
    assert reflected.enum_class.__name__ == 'status_enum'
    assert list(reflected.enum_class) == [
        reflected.enum_class(value) for value in values
    ]
    for label, value in zip(labels, values):
        if label not in reserved:
            assert reflected.enum_class[label].value == value

    for column_type in (
        reflected, reflected.copy(), reflected.dialect_impl(dialect),
    ):
        assert column_type.enums == list(labels)
        assert column_type.compile(dialect=dialect) == spec
        bind = column_type.bind_processor(dialect)
        read = column_type.result_processor(dialect, None)
        for label, value in zip(labels, values):
            member = column_type.enum_class(value)
            assert read(label) is member
            assert bind(member) == label
            assert bind(label) == label
        assert bind(None) is None
        assert read(None) is None


@pytest.mark.parametrize('enum_type, multiplier', [
    (types.Enum8, 1), (types.Enum16, 256),
])
def test_user_enum_member_processing(enum_type, multiplier):
    choices = enum.Enum('Choice', {'first': -multiplier, 'second': multiplier})
    column_type = enum_type(choices)
    dialect = ClickHouseDialect()
    assert column_type.enum_class is choices
    assert column_type.compile(dialect=dialect) == (
        f"{enum_type.__name__}('first' = {-multiplier}, "
        f"'second' = {multiplier})"
    )
    bind = column_type._cached_bind_processor(dialect)
    read = column_type._cached_result_processor(dialect, None)
    for member in choices:
        assert bind(member) == member.name
        assert read(member.name) is member


@with_native_and_http_sessions
class ReflectionTestCase(BaseTestCase):
    def test_server_default(self):
        metadata = self.metadata()

        args = (
            [Column('x1', sa_types.String),
             Column('x2', sa_types.String, server_default='')] +
            [engines.Memory()]
        )

        table = Table('t', metadata, *args)
        with self.create_table(table):
            self.assertEqual([
                c['default'] for c in inspect(self.session.bind
                                              ).get_columns('t')
            ], [None, "''"])

    def _type_round_trip(self, *types):
        metadata = self.metadata()

        args = (
            [Column('t%d' % i, type_) for i, type_ in enumerate(types)] +
            [engines.Memory()]
        )

        table = Table('t', metadata, *args)
        with self.create_table(table):
            return inspect(self.session.bind).get_columns('t')

    def test_array(self):
        coltype = self._type_round_trip(types.Array(types.Int32))[0]['type']

        self.assertIsInstance(coltype, types.Array)
        self.assertEqual(coltype.item_type, types.Int32)

    def test_array_of_array(self):
        coltype = self._type_round_trip(
            types.Array(types.Array(types.Int32))
        )[0]['type']

        self.assertIsInstance(coltype, types.Array)
        self.assertIsInstance(coltype.item_type, types.Array)
        self.assertEqual(coltype.item_type.item_type, types.Int32)

    def test_sting_length(self):
        coltype = self._type_round_trip(types.String(10))[0]['type']

        self.assertIsInstance(coltype, types.String)
        self.assertEqual(coltype.length, 10)

    def test_nullable(self):
        col = self._type_round_trip(types.Nullable(types.Int32))[0]

        self.assertIsInstance(col['type'], types.Nullable)
        self.assertTrue(col['nullable'])
        self.assertIsInstance(col['type'].nested_type, types.Int32)

    def test_not_null(self):
        metadata = self.metadata()
        table = Table(
            't', metadata,
            Column('x', types.Int32, nullable=False),
            engines.Memory()
        )
        with self.create_table(table):
            col = inspect(self.session.bind).get_columns('t')[0]

        self.assertIsInstance(col['type'], types.Int32)
        self.assertFalse(col['nullable'])

    @require_server_version(19, 3, 3)
    def test_low_cardinality(self):
        coltype = self._type_round_trip(
            types.LowCardinality(types.String)
        )[0]['type']

        self.assertIsInstance(coltype, types.LowCardinality)
        self.assertIsInstance(coltype.nested_type, types.String)

    def test_tuple(self):
        coltype = self._type_round_trip(
            types.Tuple(types.String, types.Int32)
        )[0]['type']

        self.assertIsInstance(coltype, types.Tuple)
        self.assertEqual(coltype.nested_types[0], types.String)
        self.assertEqual(coltype.nested_types[1], types.Int32)

    @require_server_version(21, 1, 3)
    def test_map(self):
        coltype = self._type_round_trip(
            types.Map(types.String, types.String)
        )[0]['type']

        self.assertIsInstance(coltype, types.Map)
        self.assertEqual(coltype.key_type, types.String)
        self.assertEqual(coltype.value_type, types.String)

    def test_enum8(self):
        enum_options = {'three': 3, "quoted' ": 9, 'comma, ': 14}
        coltype = self._type_round_trip(
            types.Enum8(enum.Enum('any8_enum', enum_options))
        )[0]['type']

        self.assertIsInstance(coltype, types.Enum8)
        self.assertEqual(
            {o.name: o.value for o in coltype.enum_class}, enum_options
        )

    def test_enum16(self):
        enum_options = {'first': 1024, 'second': 2048}
        coltype = self._type_round_trip(
            types.Enum16(enum.Enum('any16_enum', enum_options))
        )[0]['type']

        self.assertIsInstance(coltype, types.Enum16)
        self.assertEqual(
            {o.name: o.value for o in coltype.enum_class}, enum_options
        )

    def test_decimal(self):
        coltype = self._type_round_trip(types.Decimal(38, 38))[0]['type']

        self.assertIsInstance(coltype, types.Decimal)
        self.assertEqual(coltype.precision, 38)
        self.assertEqual(coltype.scale, 38)

    @require_server_version(20, 1, 2)
    def test_datetime64(self):
        coltype = self._type_round_trip(
            types.DateTime64(2, 'Europe/Moscow')
        )[0]['type']

        self.assertIsInstance(coltype, types.DateTime64)
        self.assertEqual(coltype.precision, 2)
        self.assertEqual(coltype.timezone, 'Europe/Moscow')

        coltype = self._type_round_trip(
            types.DateTime64()
        )[0]['type']

        self.assertIsInstance(coltype, types.DateTime64)
        self.assertEqual(coltype.precision, 3)
        self.assertIsNone(coltype.timezone)

    def test_datetime(self):
        coltype = self._type_round_trip(
            types.DateTime('Europe/Moscow')
        )[0]['type']

        self.assertIsInstance(coltype, types.DateTime)
        self.assertEqual(coltype.timezone, 'Europe/Moscow')

        coltype = self._type_round_trip(
            types.DateTime()
        )[0]['type']

        self.assertIsInstance(coltype, types.DateTime)
        self.assertIsNone(coltype.timezone)

    def test_aggregate_function(self):
        coltype = self._type_round_trip(
            types.AggregateFunction(func.sum(), types.UInt16)
        )[0]['type']

        self.assertIsInstance(coltype, types.AggregateFunction)
        self.assertEqual(coltype.agg_func, 'sum')
        self.assertEqual(len(coltype.nested_types), 1)
        self.assertIsInstance(coltype.nested_types[0], types.UInt16)

        coltype = self._type_round_trip(
            types.AggregateFunction('quantiles(0.5, 0.9)', types.UInt32)
        )[0]['type']
        self.assertIsInstance(coltype, types.AggregateFunction)
        self.assertEqual(coltype.agg_func, 'quantiles(0.5, 0.9)')
        self.assertEqual(len(coltype.nested_types), 1)
        self.assertIsInstance(coltype.nested_types[0], types.UInt32)

        coltype = self._type_round_trip(
            types.AggregateFunction(
                func.argMin(), types.Float32, types.Float32
            )
        )[0]['type']
        self.assertIsInstance(coltype, types.AggregateFunction)
        self.assertEqual(coltype.agg_func, 'argMin')
        self.assertEqual(len(coltype.nested_types), 2)
        self.assertIsInstance(coltype.nested_types[0], types.Float32)
        self.assertIsInstance(coltype.nested_types[1], types.Float32)

        coltype = self._type_round_trip(
            types.AggregateFunction(
                'sum', types.Decimal(18, 2)
            )
        )[0]['type']
        self.assertIsInstance(coltype, types.AggregateFunction)
        self.assertEqual(coltype.agg_func, 'sum')
        self.assertEqual(len(coltype.nested_types), 1)
        self.assertIsInstance(coltype.nested_types[0], types.Decimal)
        self.assertEqual(coltype.nested_types[0].precision, 18)
        self.assertEqual(coltype.nested_types[0].scale, 2)

    @require_server_version(22, 8, 21)
    def test_simple_aggregate_function(self):
        coltype = self._type_round_trip(
            types.SimpleAggregateFunction(func.sum(), types.UInt64)
        )[0]['type']

        self.assertIsInstance(coltype, types.SimpleAggregateFunction)
        self.assertEqual(coltype.agg_func, 'sum')
        self.assertEqual(len(coltype.nested_types), 1)
        self.assertIsInstance(coltype.nested_types[0], types.UInt64)

        coltype = self._type_round_trip(
            types.SimpleAggregateFunction(
                'sum', types.Float64
            )
        )[0]['type']
        self.assertIsInstance(coltype, types.SimpleAggregateFunction)
        self.assertEqual(coltype.agg_func, 'sum')
        self.assertEqual(len(coltype.nested_types), 1)
        self.assertIsInstance(coltype.nested_types[0], types.Float64)

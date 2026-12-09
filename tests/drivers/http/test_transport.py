from base64 import b64encode
from datetime import date, datetime
from decimal import Decimal
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from requests import Session
from responses import RequestsMock, mock
from sqlalchemy import Column, create_engine, func, text
from sqlalchemy.engine import make_url

from clickhouse_sqlalchemy import types, Table
from clickhouse_sqlalchemy.drivers.http.base import ClickHouseDialect_http
from clickhouse_sqlalchemy.drivers.http.connector import connect
from clickhouse_sqlalchemy.exceptions import DatabaseException
from tests.config import system_http_uri
from tests.testcase import HttpSessionTestCase

try:
    import pendulum
except ImportError:
    pendulum = None
else:
    from clickhouse_sqlalchemy.types.pendulum import (
        PendulumDateTime, PendulumDateTime64,
    )


class HTTPAuthTestCase(TestCase):
    dsn = 'clickhouse+http://clickhouse.invalid/default'
    url = 'http://clickhouse.invalid:8123/'

    def setUp(self):
        self.session = Session()
        self.session.trust_env = False
        self.addCleanup(self.session.close)

    def request_headers(self, dsn=None, **kwargs):
        args, options = ClickHouseDialect_http().create_connect_args(
            make_url(dsn or self.dsn),
        )
        connection = connect(
            *args, http_session=self.session, **options, **kwargs,
        )
        with RequestsMock() as responses:
            responses.post(self.url, body='1\n')
            connection.transport.raw('SELECT 1')
            return responses.calls[0].request.headers

    def assert_authorization(self, headers, expected):
        self.assertTrue(headers.get('Authorization') == expected,
                        'Unexpected HTTP Authorization header')

    def assert_basic_auth(self, headers, credentials):
        token = b64encode(credentials).decode('ascii')
        self.assert_authorization(headers, f'Basic {token}')

    def test_missing_credentials_leaves_authorization_unset(self):
        self.assert_authorization(self.request_headers(), None)

    def test_explicit_credentials_use_basic_auth(self):
        for case, url_credentials, expected in (
            ('username only', 'test-user', b'test-user:'),
            ('empty password', 'test-user:', b'test-user:'),
            ('empty username and password', ':', b':'),
            ('username and password', 'test-user:dummy-key',
             b'test-user:dummy-key'),
        ):
            with self.subTest(case=case):
                dsn = f'clickhouse+http://{url_credentials}@clickhouse.invalid'
                self.assert_basic_auth(self.request_headers(dsn), expected)

    def test_password_only_does_not_serialize_missing_username(self):
        dsn = make_url(self.dsn).set(password='dummy-key')
        self.assert_basic_auth(self.request_headers(dsn), b':dummy-key')

    def test_custom_authorization_header_without_credentials(self):
        self.session.headers['Authorization'] = 'Bearer session-token'
        self.assert_authorization(
            self.request_headers(), 'Bearer session-token',
        )
        headers = self.request_headers(header__authorization='Bearer token')
        self.assert_authorization(headers, 'Bearer token')

    def test_clickhouse_headers_do_not_gain_basic_auth(self):
        headers = self.request_headers(**{
            'header__X-ClickHouse-User': 'test-user',
            'header__X-ClickHouse-Key': 'dummy-key',
        })
        self.assert_authorization(headers, None)
        self.assertTrue(headers.get('X-ClickHouse-User') == 'test-user',
                        'Unexpected X-ClickHouse-User header')
        self.assertTrue(headers.get('X-ClickHouse-Key') == 'dummy-key',
                        'Unexpected X-ClickHouse-Key header')

    def test_session_auth_and_explicit_credential_precedence(self):
        self.session.auth = ('session-user', 'dummy-key')
        self.assert_basic_auth(
            self.request_headers(), b'session-user:dummy-key',
        )

        dsn = 'clickhouse+http://test-user@clickhouse.invalid/default'
        headers = self.request_headers(dsn, header__Authorization='Bearer t')
        self.assert_basic_auth(headers, b'test-user:')
        self.assert_basic_auth(
            self.request_headers(), b'session-user:dummy-key',
        )

    def test_netrc_respects_trust_env_and_explicit_auth(self):
        with TemporaryDirectory() as directory:
            netrc = Path(directory) / '.netrc'
            netrc.write_text(
                'machine clickhouse.invalid login netrc-user '
                'password dummy-key\n',
                encoding='ascii',
            )
            with patch.dict(environ, NETRC=str(netrc)):
                self.assert_authorization(self.request_headers(), None)

                self.session.trust_env = True
                self.assert_basic_auth(
                    self.request_headers(), b'netrc-user:dummy-key',
                )
                headers = self.request_headers(
                    header__Authorization='Bearer test-token',
                )
                self.assert_basic_auth(headers, b'netrc-user:dummy-key')

                dsn = 'clickhouse+http://:@clickhouse.invalid/default'
                self.assert_basic_auth(self.request_headers(dsn), b':')

                self.session.auth = ('session-user', 'dummy-key')
                self.assert_basic_auth(self.request_headers(),
                                       b'session-user:dummy-key')


class HTTPSessionQueryTestCase(TestCase):
    dsn = 'clickhouse+http://clickhouse.invalid/default'
    url = 'http://clickhouse.invalid:8123/'

    def setUp(self):
        self.http = Session()
        self.http.trust_env = False
        self.addCleanup(self.http.close)

    def make_engine(self, query, **connect_args):
        engine = create_engine(
            self.dsn + query,
            connect_args={'http_session': self.http, **connect_args},
        )
        self.addCleanup(engine.dispose)
        engine.dialect.initialize = lambda connection: None
        return engine

    def request_params(self):
        return [
            parse_qs(urlsplit(call.request.url).query, keep_blank_values=True)
            for call in mock.calls
        ]

    @mock.activate
    def test_dsn_session_ids_are_isolated_with_shared_http_session(self):
        first = self.make_engine(
            '?session_id=one%20%26%20two&unknown_option=ignored&timeout=3',
        )
        second = self.make_engine('?session_id=another')
        no_session = self.make_engine('')
        mock.post(self.url, body='n\nUInt8\n1\n')

        transports = []
        for engine in (first, second, no_session, first):
            with engine.connect() as connection:
                transport = connection.connection.dbapi_connection.transport
                transports.append(transport)
                self.assertIs(transport.http, self.http)
                self.assertEqual(
                    connection.exec_driver_sql('SELECT 1').scalar_one(), 1,
                )

        self.assertIs(transports[0], transports[3])
        params = self.request_params()
        self.assertEqual([p.get('session_id') for p in params], [
            ['one & two'], ['another'], None, ['one & two'],
        ])
        self.assertNotIn('unknown_option', params[0])
        self.assertNotIn('timeout', params[0])

    @mock.activate
    def test_connect_args_and_request_params_override_dsn_session_id(self):
        engine = self.make_engine('?session_id=dsn', session_id='connect-arg')
        mock.post(self.url, body='1\n')

        with engine.connect() as connection:
            transport = connection.connection.dbapi_connection.transport
            transport.raw('SELECT 1')
            transport.raw('SELECT 1', params={'session_id': 'request'})
            transport.raw('SELECT 1')

        params = self.request_params()
        self.assertEqual([p.get('session_id') for p in params], [
            ['connect-arg'], ['request'], ['connect-arg'],
        ])

    @mock.activate
    def test_ch_settings_precedence_and_request_params_isolation(self):
        settings = {'session_id': 'settings', 'max_threads': 2}
        configured = self.make_engine('?session_id=dsn', ch_settings=settings)
        no_session = self.make_engine('')
        with_session = self.make_engine('?session_id=other')
        mock.post(self.url, body='1\n')

        request_params = {'max_threads': 8}
        for engine in (configured, with_session, no_session):
            with engine.connect() as connection:
                transport = connection.connection.dbapi_connection.transport
                transport.raw('SELECT 1', params=request_params)
        with configured.connect() as connection:
            transport = connection.connection.dbapi_connection.transport
            transport.raw('SELECT 1', params={'session_id': 'request'})

        params = self.request_params()
        self.assertEqual([p.get('session_id') for p in params], [
            ['settings'], ['other'], None, ['settings'],
        ])
        self.assertEqual([p['max_threads'] for p in params], [
            ['2'], ['8'], ['8'], ['2'],
        ])
        self.assertEqual(request_params, {'max_threads': 8})
        self.assertEqual(settings, {
            'session_id': 'settings', 'max_threads': 2,
        })


class ResultFormatTestCase(TestCase):
    url = 'http://localhost:8123/'

    def setUp(self):
        self.connection = connect(self.url, 'default', 'default', '')
        self.addCleanup(self.connection.transport.http.close)
        self.cursor = self.connection.cursor()

    def test_typed_results(self):
        for query, format_ in (
            ("SELECT 42 AS n, 'FORMAT TSV' AS s /* FORMAT CSV */",
             'TabSeparatedWithNamesAndTypes'),
            ("SELECT 42 AS n, 'FORMAT TSV' AS s "
             'FORMAT TabSeparatedWithNamesAndTypes',
             'TabSeparatedWithNamesAndTypes'),
            ("SELECT 42 AS n, 'FORMAT TSV' AS s FORMAT TSVWithNamesAndTypes",
             'TSVWithNamesAndTypes'),
        ):
            with self.subTest(query=query), RequestsMock() as responses:
                responses.post(
                    self.url, body='n\ts\nUInt8\tString\n42\tFORMAT TSV\n',
                    headers={'x-clickhouse-format': format_},
                )
                self.cursor.execute(query)
                self.assertEqual(self.cursor.fetchall(), [[42, 'FORMAT TSV']])

    def test_parse_bool_types(self):
        for true_value, false_value in (('true', 'false'), ('1', '0')):
            with self.subTest(true_value=true_value), RequestsMock() as mocker:
                mocker.post(
                    self.url,
                    body=(
                        'b\tn\ts\tu\nBool\tNullable(Bool)\tString\tUInt8\n'
                        f'{true_value}\t{true_value}\t{true_value}\t1\n'
                        f'{false_value}\t{false_value}\t{false_value}\t0\n'
                        f'{false_value}\t\\N\t{false_value}\t0\n'
                    ),
                )
                self.cursor.execute('SELECT b, n, s, u')
                true_row, false_row, null_row = self.cursor.fetchall()
                self.assertIs(true_row[0], True)
                self.assertIs(true_row[1], True)
                self.assertIs(false_row[0], False)
                self.assertIs(false_row[1], False)
                self.assertIs(null_row[0], False)
                self.assertIsNone(null_row[1])
                self.assertEqual(true_row[2:], [true_value, 1])
                self.assertEqual(false_row[2:], [false_value, 0])
                self.assertIs(type(true_row[3]), int)
                self.assertIs(type(false_row[3]), int)

    def test_rejects_invalid_bool_values(self):
        for type_ in ('Bool', 'Nullable(Bool)'):
            for value in ('2', 'yes', ''):
                case = self.subTest(type_=type_, value=value)
                with case, RequestsMock() as mocker:
                    mocker.post(self.url, body=f'b\n{type_}\n{value}\n')
                    with self.assertRaisesRegex(ValueError, 'ClickHouse Bool'):
                        self.cursor.execute('SELECT b')

    @mock.activate
    def test_parse_datetime_timezones(self):
        mock.post(
            self.url,
            body=(
                'bare\tutc\tlocal\n'
                "DateTime\tDateTime(\\'UTC\\')\t"
                "Nullable(DateTime(\\'America/New_York\\'))\n"
                '2024-07-15 11:00:00\t2024-07-15 11:00:00\t'
                '2024-07-15 07:00:00\n'
                '2024-07-15 11:00:00\t2024-07-15 11:00:00\t\\N\n'
            ),
        )
        self.cursor.execute('SELECT bare, utc, local')
        self.assertEqual([col[:2] for col in self.cursor.description], [
            ('bare', 'DateTime'),
            ('utc', "DateTime('UTC')"),
            ('local', "Nullable(DateTime('America/New_York'))"),
        ])
        utc = datetime(2024, 7, 15, 11)
        local = datetime(2024, 7, 15, 7)
        self.assertEqual(self.cursor.fetchall(), [
            [utc, utc, local], [utc, utc, None],
        ])

    def test_parse_datetime64_precisions(self):
        for precision, microsecond in enumerate((
            0, 100000, 120000, 123000, 123400, 123450, 123456,
            123456, 123456, 123456,
        )):
            with self.subTest(precision=precision), RequestsMock() as mocker:
                type_ = f"DateTime64({precision}, 'UTC')"
                value = '2024-01-15 10:30:00'
                if precision:
                    value += '.' + '123456789'[:precision]
                mocker.post(
                    self.url,
                    body=(
                        f'dt\tn\n{type_}\tNullable({type_})\n'
                        f'{value}\t{value}\n{value}\t\\N\n'
                    ),
                )
                self.cursor.execute('SELECT dt, n')
                expected = datetime(2024, 1, 15, 10, 30, 0, microsecond)
                self.assertEqual(self.cursor.fetchall(), [
                    [expected, expected], [expected, None],
                ])

    @mock.activate
    def test_parse_pre_epoch_datetime64_truncates_without_rounding(self):
        mock.post(
            self.url,
            body="dt\nDateTime64(9, 'UTC')\n1969-12-31 23:59:59.999999999\n",
        )
        self.cursor.execute('SELECT dt')
        self.assertEqual(self.cursor.fetchall(), [
            [datetime(1969, 12, 31, 23, 59, 59, 999999)],
        ])

    def test_rejects_malformed_datetime_values(self):
        for type_, fraction in (
            ('DateTime64(9)', '1234567Z'),
            ('DateTime64(9)', '1234567890'),
            ('DateTime', '123456789'),
            ("DateTime('UTC')", '123456789'),
        ):
            case = self.subTest(type_=type_, fraction=fraction)
            with case, RequestsMock() as mocker:
                body = f'dt\n{type_}\n2024-01-15 10:30:00.{fraction}\n'
                mocker.post(self.url, body=body)
                with self.assertRaises(ValueError):
                    self.cursor.execute('SELECT dt')

    @mock.activate
    def test_parse_array_shapes_and_keep_scalar_columns(self):
        mock.post(
            self.url,
            body=(
                b'a\tn\te\tnil\ts\tu\nArray(Array(Nullable(String)))\t'
                b'Array(Array(Nullable(Int16)))\tArray(Nothing)\t'
                b'Array(Nullable(Nothing))\tString\tUInt8\n'
                rb"[['a,b','[x]','\'','\\','\\\'','\\n','\\N','NULL',NULL,'',"
                b"'\"',"
                rb"'\0\b\t\n\f\r'],[]]"
                b'\t[[1,NULL,-2],[]]\t[]\t[NULL]\t[1,2]\\t\\\\N\t1\n'
            ),
        )
        self.cursor.execute('SELECT a, n, e, nil, s, u')
        self.assertEqual(self.cursor.fetchall(), [[
            [['a,b', '[x]', "'", '\\', "\\'", '\\n', '\\N', 'NULL', None, '',
              '"', '\0\b\t\n\f\r'], []],
            [[1, None, -2], []], [], [None], '[1,2]\t\\N', 1,
        ]])

    @mock.activate
    def test_parse_array_scalar_types(self):
        mock.post(
            self.url,
            body=(
                b'b\ti\tu\tf\td\nArray(Bool)\tArray(Int128)\tArray(UInt256)\t'
                b'Array(Float32)\tArray(Float64)\n[true,false]\t'
                b'[-170141183460469231731687303715884105728]\t'
                b'[115792089237316195423570985008687907853269984665640564039'
                b'457584007913129639935]\t[0.1,inf,-inf]\t[1e-8,nan]\n'
            ),
        )
        self.cursor.execute('SELECT b, i, u, f, d')
        flags, signed, unsigned, f32, f64 = self.cursor.fetchone()
        self.assertIs(flags[0], True)
        self.assertIs(flags[1], False)
        self.assertEqual(signed, [-2**127])
        self.assertEqual(unsigned, [2**256 - 1])
        self.assertEqual(f32, [
            0.10000000149011612, float('inf'), -float('inf'),
        ])
        self.assertEqual(f64[0], 1e-8)
        self.assertNotEqual(f64[1], f64[1])  # NaN

    @mock.activate
    def test_parse_array_string_nul_does_not_consume_following_digits(self):
        mock.post(
            self.url,
            body=(
                b'a\nArray(String)\n'
                rb"['\00','\01','\012','\\012']" b'\n'
            ),
        )
        self.cursor.execute('SELECT a')
        self.assertEqual(self.cursor.fetchall(), [[
            ['\x000', '\x001', '\x0012', '\\012'],
        ]])

    @mock.activate
    def test_parse_array_strings_respects_unicode_errors(self):
        connection = connect(
            self.url, 'default', 'default', '',
            unicode_errors='surrogateescape',
        )
        self.addCleanup(connection.transport.http.close)
        mock.post(
            self.url, body=b"a\nArray(String)\n['caf\xc3\xa9','\\t\xff']\n",
        )
        cursor = connection.cursor()
        cursor.execute('SELECT a')
        self.assertEqual(cursor.fetchall(), [[['caf\xe9', '\t\udcff']]])

    @mock.activate
    def test_unsupported_array_types_keep_legacy_text(self):
        mock.post(
            self.url,
            body=(
                "a\tb\tc\nArray(Tuple(UInt8, String))\t"
                "Array(Array(Nullable(Decimal(10, 2))))\tArray(IPv4)\n"
                "[(1,'a\\'b')]\t[[NULL,1.23]]\t['1.2.3.4']\n"
            ),
        )
        self.cursor.execute('SELECT a, b, c')
        self.assertEqual(self.cursor.fetchall(), [
            ["[(1,'a'b')]", '[[NULL,1.23]]', "['1.2.3.4']"],
        ])

    @mock.activate
    def test_raw_array_results_keep_wire_text(self):
        body = "['a,b','\\\\N','\\'']\n"
        mock.post(self.url, body=body, headers={'X-ClickHouse-Format': 'TSV'})
        self.assertEqual(
            self.connection.transport.raw('SELECT a FORMAT TSV'), body,
        )

    def test_rejects_malformed_arrays(self):
        for type_, value in (
            ('Array(Int8)', b'1'),
            ('Array(Int8)', rb'\N'),
            ('Array(Int8)', b'[1'),
            ('Array(Int8)', b'[1,]'),
            ('Array(Int8)', b'[1]]'),
            ('Array(Int8)', b'[1 2]'),
            ('Array(Int8)', b'[NULL]'),
            ('Array(Int8)', b'[128]'),
            ('Array(UInt8)', b'[-1]'),
            ('Array(Int8)', b"['1']"),
            ('Array(Bool)', b'[yes]'),
            ('Array(Float64)', b'[1_0]'),
            ('Array(Float64)', b'[1e999]'),
            ('Array(Float64)', b'[1e-999]'),
            ('Array(Float32)', b'[1e99]'),
            ('Array(Float32)', b'[1e-99]'),
            ('Array(Array(Int8))', b'[1]'),
            ('Array(Nullable(String))', b'[NULLx]'),
            ('Array(String)', b"['unclosed]"),
            ('Array(String)', rb"['\q']"),
            ('Array(String)', rb"['no end\']"),
            ('Array(String)', rb"[\N]"),
        ):
            case = self.subTest(type_=type_, value=value)
            with case, RequestsMock() as mocker:
                body = f'a\n{type_}\n'.encode() + value + b'\n'
                mocker.post(self.url, body=body)
                with self.assertRaisesRegex(ValueError, 'ClickHouse Array'):
                    self.cursor.execute('SELECT a')

    @mock.activate
    def test_rejects_wrong_field_count_in_array_row(self):
        mock.post(self.url, body=b'a\nArray(Int8)\n[1]\textra\n')
        with self.assertRaisesRegex(DatabaseException, 'Invalid.*row'):
            self.cursor.execute('SELECT a')

    def test_rejects_headerless_tsv(self):
        for second_row in ('UInt8', '\\N'):
            with self.subTest(second_row=second_row), RequestsMock() as mocker:
                mocker.post(
                    self.url, body=f'name\n{second_row}\n42\n',
                    headers={'X-ClickHouse-Format': 'TSV'},
                    content_type='text/tab-separated-values',
                )
                with self.assertRaisesRegex(
                    DatabaseException,
                    "Unsupported ClickHouse HTTP result format 'TSV'",
                ):
                    self.cursor.execute('SELECT value FROM t FORMAT TSV')

    @mock.activate
    def test_rejects_other_output_format(self):
        mock.post(
            self.url, body='{"n":42}\n',
            headers={'X-ClickHouse-Format': 'JSONEachRow'},
        )
        with self.assertRaisesRegex(DatabaseException, 'JSONEachRow'):
            self.cursor.execute('SELECT 42 AS n FORMAT JSONEachRow')

    @mock.activate
    def test_raw_preserves_custom_output_format(self):
        body = 'name\n\\N\n42\n'
        mock.post(self.url, body=body, headers={'X-ClickHouse-Format': 'TSV'})
        result = self.connection.transport.raw(
            'SELECT value FROM t FORMAT TSV',
        )
        self.assertEqual(result, body)

    def test_custom_response_without_headers_keeps_typed_default(self):
        response = SimpleNamespace(
            status_code=200, iter_lines=lambda: iter([b'n', b'UInt8', b'42']),
        )
        with patch.object(self.connection.transport.http, 'post',
                          return_value=response):
            self.cursor.execute('SELECT 42 AS n')
        self.assertEqual(self.cursor.fetchall(), [[42]])

    def test_rejects_malformed_metadata(self):
        for body in ('n\n', 'n\n\\N\n42\n', 'n\tm\nUInt8\n42\t43\n'):
            with self.subTest(body=body), RequestsMock() as responses:
                responses.post(self.url, body=body)
                with self.assertRaisesRegex(
                    DatabaseException, 'Invalid.*metadata',
                ):
                    self.cursor.execute('SELECT 42 AS n')

    @mock.activate
    def test_empty_ddl_response(self):
        mock.post(self.url, body='')
        self.cursor.execute('CREATE TABLE t (n UInt8) ENGINE = Memory')
        self.assertEqual(self.cursor.description, [])
        self.assertEqual(self.cursor.fetchall(), [])

    @mock.activate
    def test_empty_typed_result_keeps_metadata(self):
        mock.post(
            self.url, body='n\nUInt8\n',
            headers={'X-ClickHouse-Format': 'TabSeparatedWithNamesAndTypes'},
        )
        self.cursor.execute('SELECT 42 AS n WHERE 0')
        self.assertEqual(self.cursor.description[0][:2], ('n', 'UInt8'))
        self.assertEqual(self.cursor.fetchall(), [])


@pytest.mark.parametrize('use_pendulum', (
    False,
    pytest.param(True, marks=pytest.mark.skipif(
        pendulum is None, reason='Pendulum is not installed',
    )),
), ids=('datetime', 'pendulum'))
def test_datetime64_select(use_pendulum):
    type_ = PendulumDateTime64 if use_pendulum else types.DateTime64
    statement = text("""
        SELECT
            toDateTime64('2024-01-15 10:30:00.765432198', 9, 'UTC')
                AS utc_value,
            toDateTime64('2024-01-15 10:30:00.123456789', 9, 'Europe/Moscow')
                AS local_value,
            toDateTime64('2024-01-15 10:30:00.654321', 6, 'Europe/Moscow')
                AS exact,
            CAST(NULL AS Nullable(DateTime64(9))) AS missing
    """).columns(
        utc_value=type_(9, 'UTC'), local_value=type_(9, 'Europe/Moscow'),
        exact=type_(6, 'Europe/Moscow'), missing=type_(9),
    )
    with Session() as session:
        engine = create_engine(system_http_uri, connect_args={
            'http_session': session,
        })
        try:
            with engine.connect() as connection:
                row = connection.execute(statement).one()
        finally:
            engine.dispose()

    expected = (
        datetime(2024, 1, 15, 10, 30, 0, 765432),
        datetime(2024, 1, 15, 10, 30, 0, 123456),
        datetime(2024, 1, 15, 10, 30, 0, 654321),
    )
    value_type = pendulum.DateTime if use_pendulum else datetime
    tzinfo = pendulum.UTC if use_pendulum else None
    for value, timestamp in zip(row[:3], expected):
        assert type(value) is value_type
        assert value == timestamp.replace(tzinfo=tzinfo)
        assert value.tzinfo == tzinfo
    assert row.missing is None


@pytest.mark.parametrize('use_pendulum', (
    False,
    pytest.param(True, marks=pytest.mark.skipif(
        pendulum is None, reason='Pendulum is not installed',
    )),
), ids=('datetime', 'pendulum'))
def test_datetime_timezone_select(use_pendulum):
    type_ = PendulumDateTime if use_pendulum else types.DateTime
    statement = text("""
        SELECT toDateTime(epoch, 'UTC') AS utc,
               toDateTime(epoch, 'America/New_York') AS local,
               CAST(NULL AS Nullable(DateTime('America/New_York'))) AS missing
        FROM (SELECT arrayJoin([1721041200, 1730611800, 1730615400]) AS epoch)
        ORDER BY epoch
    """).columns(utc=type_('UTC'), local=type_('America/New_York'))
    with Session() as session:
        engine = create_engine(system_http_uri, connect_args={
            'http_session': session, 'stream': True,
        })
        try:
            with engine.connect() as connection:
                rows = connection.execute(statement, execution_options={
                    'settings': {'date_time_output_format': "'simple'"},
                }).all()
        finally:
            engine.dispose()

    utc_times = (
        datetime(2024, 7, 15, 11),
        datetime(2024, 11, 3, 5, 30),
        datetime(2024, 11, 3, 6, 30),
    )
    # The simple TSV format writes both instants at fall-back identically.
    local_times = (
        datetime(2024, 7, 15, 7),
        datetime(2024, 11, 3, 1, 30),
        datetime(2024, 11, 3, 1, 30),
    )
    value_type = pendulum.DateTime if use_pendulum else datetime
    tzinfo = pendulum.UTC if use_pendulum else None
    assert len(rows) == len(utc_times)
    for row, utc, local in zip(rows, utc_times, local_times):
        assert type(row.utc) is type(row.local) is value_type
        assert row.utc.tzinfo == row.local.tzinfo == tzinfo
        assert row.utc == utc.replace(tzinfo=tzinfo)
        assert row.local == local.replace(tzinfo=tzinfo)
        assert row.missing is None


def test_array_select():
    query = """
        SELECT array('a,b', char(39), concat(char(92), 'n'), 'NULL',
                     concat(char(92), 'N'), char(9, 10)) AS strings,
               CAST([[1, NULL], [], [-2]] AS Array(Array(Nullable(Int16))))
                   AS numbers,
               emptyArrayInt32() AS empty,
               [toFloat32(0.1)] AS real,
               '[1,2]' AS plain,
               toUInt8(1) AS scalar
    """
    with Session() as session:
        engine = create_engine(system_http_uri, connect_args={
            'http_session': session, 'stream': True,
        })
        try:
            with engine.connect() as connection:
                row = connection.exec_driver_sql(query).one()
        finally:
            engine.dispose()
    assert row == (
        ['a,b', "'", '\\n', 'NULL', '\\N', '\t\n'],
        [[1, None], [], [-2]], [], [0.10000000149011612], '[1,2]', 1,
    )


class TransportCase(HttpSessionTestCase):
    @property
    def url(self):
        return 'http://{host}:{port}'.format(host=self.host, port=self.port)

    @mock.activate
    def test_parse_func_count(self):
        mock.add(
            mock.POST, self.url, status=200,
            body='count_1\nUInt64\n42\n'
        )

        table = Table(
            't1', self.metadata(),
            Column('x', types.Int32, primary_key=True)
        )

        rv = self.session.query(func.count()).select_from(table).scalar()
        self.assertEqual(rv, 42)

    @mock.activate
    def test_parse_int_types(self):
        types_ = [
            'Int8', 'UInt8', 'Int16', 'UInt16', 'Int32', 'UInt32', 'Int64',
            'UInt64'
        ]
        columns = [chr(i + ord('a')) for i in range(len(types_))]

        mock.add(
            mock.POST, self.url, status=200,
            body=(
                '\t'.join(columns) + '\n' +
                '\t'.join(types_) + '\n' +
                '\t'.join(['42'] * len(types_)) + '\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            *[Column(col, types.Int) for col in columns]
        )

        rv = self.session.query(*table.c).first()
        self.assertEqual(rv, tuple([42] * len(columns)))

    @mock.activate
    def test_parse_float_types(self):
        types_ = ['Float32', 'Float64']
        columns = ['a', 'b']

        mock.add(
            mock.POST, self.url, status=200,
            body=(
                '\t'.join(columns) + '\n' +
                '\t'.join(types_) + '\n' +
                '\t'.join(['42'] * len(types_)) + '\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            *[Column(col, types.Float) for col in columns]
        )

        rv = self.session.query(*table.c).first()
        self.assertEqual(rv, tuple([42.0] * len(columns)))

    # do not call that method
    @patch.object(ClickHouseDialect_http, '_get_server_version_info')
    @mock.activate
    def test_parse_date_types(self, patched_server_info):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'Date\n' +
                '2012-10-25\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.Date)
        )

        rv = self.session.query(*table.c).first()
        self.assertEqual(rv, (date(2012, 10, 25), ))

    @patch.object(ClickHouseDialect_http, '_get_server_version_info')
    @mock.activate
    def test_parse_date_time_type(self, patched_server_info):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'DateTime64(3)\n' +
                '2012-10-25 00:00:00.0\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.DateTime)
        )

        rv = self.session.query(*table.c).first()
        self.assertEqual(rv, (datetime(2012, 10, 25), ))

    @mock.activate
    def test_parse_nullable_type(self):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'String\n' +
                '\\N\n' +
                '\\\\N\n' +
                '\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.String)
        )

        rv = self.session.query(*table.c).all()
        self.assertEqual(rv, [(None, ), ('\\N', ), ('', )])

    @mock.activate
    def test_parse_decimal(self):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'Decimal(8,8)\n' +
                '1.1\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.Decimal)
        )

        rv = self.session.query(*table.c).all()
        self.assertEqual(rv, [(Decimal('1.1'), )])

    @mock.activate
    def test_parse_decimal_bits(self):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'Decimal32(8)\n' +
                '1.1\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.Decimal)
        )

        rv = self.session.query(*table.c).all()
        self.assertEqual(rv, [(Decimal('1.1'), )])

    @mock.activate
    def test_parse_nullable_with_subtype(self):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'Nullable(Float64)\n' +
                '\\N\n' +
                '1.1\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.Float)
        )

        rv = self.session.query(*table.c).all()
        self.assertEqual(rv, [(None, ), (1.1, )])

    @mock.activate
    def test_parse_nullable_nothing(self):
        mock.add(
            mock.POST, self.url, status=200,
            body=(
                'a\n' +
                'Nullable(Nothing)\n' +
                '\\N\n'
            )
        )

        table = Table(
            't1', self.metadata(),
            Column('a', types.Float)
        )

        rv = self.session.query(*table.c).all()
        self.assertEqual(rv, [(None, )])

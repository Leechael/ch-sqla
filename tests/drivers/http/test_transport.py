from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from responses import RequestsMock, mock
from sqlalchemy import Column, func

from clickhouse_sqlalchemy import types, Table
from clickhouse_sqlalchemy.drivers.http.base import ClickHouseDialect_http
from clickhouse_sqlalchemy.drivers.http.connector import connect
from clickhouse_sqlalchemy.exceptions import DatabaseException
from tests.testcase import HttpSessionTestCase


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

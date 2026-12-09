from decimal import Decimal
from datetime import date, datetime
from unittest import TestCase
import uuid

from sqlalchemy import Column, bindparam, cast, create_engine, literal, select

from clickhouse_sqlalchemy import types, engines, Table
from clickhouse_sqlalchemy.drivers.http.escaper import Escaper
from tests.config import system_http_uri
from tests.session import http_session
from tests.testcase import BaseAbstractTestCase


UUID_VALUE = uuid.UUID('ef3e3d4b-c782-4993-83fc-894ff0aba8ff')


class StrHijackingInt(int):
    """int subclass whose string conversion is not a number."""

    def __str__(self):
        return 'hijacked'

    def __format__(self, format_spec):
        return 'hijacked'


class StrHijackingFloat(float):
    """float subclass whose string conversion is not a number."""

    def __str__(self):
        return 'hijacked'

    def __format__(self, format_spec):
        return 'hijacked'


class EscapingTestCase(BaseAbstractTestCase, TestCase):
    session = http_session

    def escaped_compile(self, clause, **kwargs):
        return str(self._compile(clause, **kwargs))

    def test_select_escaping(self):
        query = self.session.query(literal('\t'))
        self.assertEqual(
            self.escaped_compile(query, literal_binds=True),
            "SELECT '\t' AS anon_1"
        )

    def test_select_uuid_literal(self):
        query = select(literal(UUID_VALUE, type_=types.UUID))
        self.assertEqual(
            self.escaped_compile(query, literal_binds=True),
            f"SELECT '{UUID_VALUE}' AS anon_1"
        )

    def test_select_uuid_bind(self):
        engine = create_engine(system_http_uri)
        self.addCleanup(engine.dispose)
        query = select(cast(bindparam('value', type_=types.UUID), types.UUID))

        with engine.connect() as connection:
            for value in (UUID_VALUE, str(UUID_VALUE)):
                with self.subTest(value=value):
                    result = connection.execute(query, {'value': value})
                    self.assertEqual(result.scalar_one(), str(UUID_VALUE))

    def test_escaper(self):
        e = Escaper()
        self.assertEqual(e.escape([None]), '[NULL]')
        self.assertEqual(e.escape([[None]]), '[[NULL]]')
        self.assertEqual(e.escape([[123]]), '[[123]]')
        self.assertEqual(e.escape({'x': 'str'}), {'x': "'str'"})
        self.assertEqual(e.escape([Decimal('10')]), '[10.0]')
        self.assertEqual(e.escape([10.0]), '[10.0]')
        self.assertEqual(e.escape([date(2017, 1, 2)]), "['2017-01-02']")
        self.assertEqual(e.escape(dict(x=10, y=20)), {'x': 10, 'y': 20})
        with self.assertRaises(Exception) as ex:
            e.escape([object()])

        self.assertIn('Unsupported object', str(ex.exception))

        with self.assertRaises(Exception) as ex:
            e.escape('str')

        self.assertIn('Unsupported param format', str(ex.exception))

    def test_escape_uuid(self):
        e = Escaper()
        self.assertEqual(e.escape([UUID_VALUE]), f"['{UUID_VALUE}']")
        self.assertEqual(
            e.escape({'id': UUID_VALUE, 'text': str(UUID_VALUE)}),
            {'id': f"'{UUID_VALUE}'", 'text': f"'{UUID_VALUE}'"}
        )
        self.assertEqual(
            e.escape({'nested': [(UUID_VALUE, 'str'), {'id': UUID_VALUE}]}),
            {'nested': f"[['{UUID_VALUE}', 'str'], {{'id': '{UUID_VALUE}'}}]"}
        )

    def test_escape_number_subclass(self):
        e = Escaper()
        self.assertEqual(e.escape([StrHijackingInt(1)]), '[1]')
        self.assertEqual(e.escape([StrHijackingFloat(1.5)]), '[1.5]')

    def test_escape_number_subclass_scalar_interpolation(self):
        e = Escaper()
        self.assertEqual(
            'SELECT %(tid)s' % e.escape({'tid': StrHijackingInt(1)}),
            'SELECT 1'
        )
        self.assertEqual(
            'SELECT %(ratio)s' % e.escape({'ratio': StrHijackingFloat(0.5)}),
            'SELECT 0.5'
        )

    def test_escape_number_subclass_nested_containers(self):
        e = Escaper()
        self.assertEqual(
            e.escape([[StrHijackingInt(1), StrHijackingFloat(2.5)]]),
            '[[1, 2.5]]'
        )
        self.assertEqual(e.escape([(StrHijackingInt(-3),)]), '[[-3]]')
        self.assertEqual(
            e.escape([{'a': StrHijackingInt(1)}]),
            "[{'a': 1}]"
        )

    def test_escape_number_preserves_plain_values(self):
        e = Escaper()
        self.assertEqual(e.escape([1]), '[1]')
        self.assertEqual(e.escape([0]), '[0]')
        self.assertEqual(e.escape([-1]), '[-1]')
        self.assertEqual(e.escape([1.0]), '[1.0]')
        self.assertEqual(e.escape([-2.5]), '[-2.5]')
        self.assertEqual(e.escape([2 ** 64 - 1]), '[18446744073709551615]')
        self.assertEqual(e.escape([True]), '[True]')
        self.assertEqual(e.escape([True, False]), '[True,False]')

    def test_escape_datetime_microseconds(self):
        e = Escaper()
        # Whole seconds keep second-precision output.
        self.assertEqual(
            e.escape([datetime(2017, 1, 2, 3, 4, 5)]),
            "['2017-01-02 03:04:05']"
        )
        # Non-zero microseconds must be preserved.
        self.assertEqual(
            e.escape([datetime(2017, 1, 2, 3, 4, 5, 123456)]),
            "['2017-01-02 03:04:05.123456']"
        )
        self.assertEqual(
            e.escape_item(datetime(2017, 1, 2, 3, 4, 5, 1)),
            "'2017-01-02 03:04:05.000001'"
        )

    def test_escape_binary_mod(self):
        query = self.session.query(literal(1) % literal(2))
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT 1 %% 2 AS anon_1'
        )

        table = Table(
            't', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            engines.Memory()
        )

        query = self.session.query(table.c.x % table.c.x)
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t.x %% t.x AS anon_1 FROM t'
        )

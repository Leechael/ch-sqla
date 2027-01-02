from sqlalchemy import Column, MetaData, bindparam, func

from clickhouse_sqlalchemy import Table, select, types
from clickhouse_sqlalchemy.drivers.http.base import ClickHouseDialect_http
from clickhouse_sqlalchemy.drivers.native.base import ClickHouseDialect_native
from clickhouse_sqlalchemy.ext.clauses import INTERVAL_UNITS, interval
from clickhouse_sqlalchemy.sql.functions import tuple_element
from tests.testcase import CompilationTestCase


class IntervalCompilationTestCase(CompilationTestCase):
    def test_literal_and_case_insensitive_units(self):
        for unit in sorted(INTERVAL_UNITS):
            with self.subTest(unit=unit):
                self.assertEqual(
                    self.compile(interval(5, unit.lower())),
                    f'INTERVAL 5 {unit}',
                )

    def test_bindparam_and_arithmetic_and_functions(self):
        t = Table('t', MetaData(), Column('ts', types.DateTime))
        stmt = select(
            func.toStartOfInterval(t.c.ts, interval(5, 'MINUTE'))
        ).where(
            t.c.ts >= func.now() - interval(bindparam('days'), 'DAY')
        )
        compiled = self._compile(stmt)
        self.assertEqual(
            ' '.join(str(compiled).split()),
            'SELECT toStartOfInterval(t.ts, INTERVAL 5 MINUTE) AS '
            '"toStartOfInterval_1" FROM t '
            'WHERE t.ts >= now() - INTERVAL %(days)s DAY',
        )
        self.assertIsInstance(
            (t.c.ts - interval(7, 'DAY')).type, types.DateTime
        )

    def test_invalid_unit_or_bool_value_rejected(self):
        for bad_unit in ('CENTURY', '', 123):
            with self.assertRaises(ValueError):
                interval(1, bad_unit)
        with self.assertRaises(ValueError):
            interval(True, 'DAY')


class TupleElementTestCase(CompilationTestCase):
    def test_tuple_element_compilation_and_validation(self):
        t = Table(
            't', MetaData(), Column('pair', types.Tuple(types.String, types.Int32))
        )
        stmt = select(
            tuple_element(t.c.pair, 1),
            tuple_element(t.c.pair, 2),
        )
        self.assertEqual(
            self.compile(stmt),
            'SELECT tupleElement(t.pair, 1) AS "tupleElement_1", '
            'tupleElement(t.pair, 2) AS "tupleElement_2" FROM t',
        )
        for bad in (0, -1, True, '1', 1.5):
            with self.assertRaises(ValueError):
                tuple_element(t.c.pair, bad)


class SelectSettingsTestCase(CompilationTestCase):
    def test_settings_chaining_is_immutable_and_merges(self):
        t = Table('t', MetaData(), Column('x', types.Int32))
        s1 = select(t.c.x).settings(max_execution_time=10)
        s2 = s1.settings(use_skip_indexes_on_data_read=0, max_execution_time=20)
        s3 = s2.settings()
        self.assertEqual(s1._settings, {'max_execution_time': 10})
        self.assertEqual(
            s2._settings,
            {'max_execution_time': 20, 'use_skip_indexes_on_data_read': 0},
        )
        self.assertEqual(s3._settings, s2._settings)

    def test_settings_merge_precedence_across_drivers(self):
        t = Table('t', MetaData(), Column('x', types.Int32))
        stmt = select(t.c.x).settings(
            max_execution_time=10,
            use_skip_indexes_on_data_read=0,
        )
        for dialect in (ClickHouseDialect_native(), ClickHouseDialect_http()):
            compiled = stmt.compile(dialect=dialect)
            merged = dialect.execution_ctx_cls._apply_clickhouse_execution_options(
                {'settings': {'max_execution_time': 30, 'final': 1}},
                stmt,
                compiled,
            )
            self.assertEqual(
                merged['settings'],
                {
                    'max_execution_time': 30,
                    'use_skip_indexes_on_data_read': 0,
                    'final': 1,
                },
            )

    def test_query_settings_chaining_and_statement_20(self):
        t = Table('t', MetaData(), Column('x', types.Int32))
        q1 = self.session.query(t.c.x).settings(max_execution_time=5)
        q2 = q1.settings(prefer_column_name_to_alias=1)
        self.assertEqual(q1._settings, {'max_execution_time': 5})
        self.assertEqual(
            q2.statement._settings,
            {'max_execution_time': 5, 'prefer_column_name_to_alias': 1},
        )

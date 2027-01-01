from unittest import TestCase, mock

from sqlalchemy import Column, MetaData, func, select

from clickhouse_sqlalchemy import make_session, types, Table
from tests.session import system_native_session
from tests.testcase import CompilationTestCase


class CountTestCaseBase(CompilationTestCase):
    table = Table(
        't1', CompilationTestCase.metadata(),
        Column('x', types.Int32, primary_key=True)
    )

    def test_count(self):
        self.assertEqual(
            self.compile(self.session.query(func.count(self.table.c.x))),
            'SELECT count(t1.x) AS count_1 FROM t1'
        )

    def test_count_distinct(self):
        query = self.session.query(func.count(func.distinct(self.table.c.x)))
        self.assertEqual(
            self.compile(query),
            'SELECT count(distinct(t1.x)) AS count_1 FROM t1'
        )

    def test_count_no_column_specified(self):
        query = self.session.query(func.count()).select_from(self.table)
        self.assertEqual(
            self.compile(query),
            'SELECT count(*) AS count_1 FROM t1'
        )

    def _query_count_statement(self, query):
        with mock.patch.object(self.session, 'execute') as execute:
            execute.return_value._attributes = {}
            execute.return_value.one.return_value = (0,)
            query.count()
        execute.assert_called_once()
        return execute.call_args.args[0]

    def _compile_query_count(self, query):
        sql = self.compile(self._query_count_statement(query),
                           literal_binds=True)
        return ' '.join(sql.split())

    def test_grouping_modifiers_do_not_share_count_cache_key(self):
        x = self.table.c.x
        plain = self.session.query(x).group_by(x)
        self.assertIsNotNone(plain.statement._generate_cache_key())
        self.assertIsNotNone(
            self._query_count_statement(plain)._generate_cache_key()
        )

        plain_key = plain.statement._generate_cache_key()
        plain_count_key = self._query_count_statement(plain)._generate_cache_key()
        seen_keys = {plain_key.key}
        seen_count_keys = {plain_count_key.key}
        for query, clause in (
            (plain.with_cube(), 'WITH CUBE'),
            (plain.with_rollup(), 'WITH ROLLUP'),
            (plain.with_totals(), 'WITH TOTALS'),
        ):
            with self.subTest(clause=clause):
                count = self._query_count_statement(query)
                self.assertEqual(
                    self.compile(count),
                    'SELECT count(*) AS count_1 FROM '
                    '(SELECT t1.x AS t1_x FROM t1 GROUP BY t1.x '
                    f'{clause}) AS anon_1'
                )
                count_key = count._generate_cache_key()
                stmt_key = query.statement._generate_cache_key()
                self.assertIsNotNone(count_key)
                self.assertIsNotNone(stmt_key)
                self.assertNotIn(count_key.key, seen_count_keys)
                self.assertNotIn(stmt_key.key, seen_keys)
                seen_count_keys.add(count_key.key)
                seen_keys.add(stmt_key.key)

    def test_query_count_keeps_sample_and_array_join_in_subquery(self):
        x = self.table.c.x
        query = (
            self.session.query(x).sample(0.25).filter(x > 0)
            .group_by(x).with_rollup().with_totals().having(func.count() > 0)
            .order_by(x).limit_by([x], limit=1).limit(2)
        )
        for array_join, clause in (
            (query.array_join, 'ARRAY JOIN'),
            (query.left_array_join, 'LEFT ARRAY JOIN'),
        ):
            with self.subTest(clause=clause):
                joined = array_join(func.range(x))
                inner = (
                    f'SELECT t1.x AS t1_x FROM t1 SAMPLE 0.25 '
                    f'{clause} range(t1.x) WHERE t1.x > 0 '
                    'GROUP BY t1.x WITH ROLLUP WITH TOTALS '
                    'HAVING count(*) > 0 ORDER BY t1.x LIMIT 1 BY t1.x LIMIT 2'
                )
                self.assertEqual(
                    self._compile_query_count(joined),
                    f'SELECT count(*) AS count_1 FROM ({inner}) AS anon_1'
                )
                original = self.compile(joined, literal_binds=True)
                self.assertEqual(' '.join(original.split()), inner)

    def test_query_count_keeps_final_in_subquery(self):
        query = self.session.query(self.table.c.x).final()
        self.assertEqual(
            self._compile_query_count(query),
            'SELECT count(*) AS count_1 FROM '
            '(SELECT t1.x AS t1_x FROM t1 FINAL) AS anon_1'
        )


class QueryCountExecutionTestCase(TestCase):
    def test_array_join_counts_do_not_share_compiled_sql(self):
        numbers = Table('numbers', MetaData(), Column('number', types.UInt64),
                        schema='system')
        source = select(
            numbers.c.number, func.range(numbers.c.number).label('items')
        ).limit(4).subquery()
        engine = system_native_session.bind
        for order in (('plain', 'array', 'left'), ('left', 'array', 'plain')):
            with self.subTest(order=order), engine.connect() as connection:
                cache = {}
                connection = connection.execution_options(compiled_cache=cache)
                with make_session(connection) as session:
                    plain = session.query(source.c.number)
                    items = source.c['items']
                    queries = {
                        'plain': (plain, 4),
                        'array': (plain.array_join(items), 6),
                        'left': (plain.left_array_join(items), 7),
                    }
                    for name in order:
                        query, expected = queries[name]
                        self.assertEqual(query.count(), expected)
                    self.assertEqual(len(cache), 3)

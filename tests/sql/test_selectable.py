from datetime import date

from sqlalchemy import (
    Column, and_, bindparam, column, func, literal_column, table,
)
from sqlalchemy.exc import CompileError
from sqlalchemy.sql import expression

from clickhouse_sqlalchemy import types, select, Table, engines, with_fill
from tests.session import system_native_session
from tests.testcase import BaseTestCase, CompilationTestCase


class SamplePlacementTestCase(CompilationTestCase):
    def test_sample_precedes_join(self):
        source = table('t1', column('x'))
        right = table('t2', column('x')).alias('r')
        for left, name, from_sql in (
            (source, 't1', 't1'),
            (source.alias('l'), 'l', 't1 AS l'),
        ):
            for make_statement in (select, self.session.query):
                with self.subTest(left=name, statement=make_statement):
                    statement = make_statement(left.c.x).join(
                        right, left.c.x == right.c.x
                    ).sample(0.25)
                    self.assertEqual(
                        self.compile(statement).split(' FROM ', 1)[1],
                        f'{from_sql} SAMPLE %(param_1)s '
                        f'INNER JOIN t2 AS r ON {name}.x = r.x'
                    )
                    self.assertEqual(self._compile(statement).params,
                                     {'param_1': 0.25})

    def test_sample_stays_on_leftmost_source_in_chained_joins(self):
        left = table('t1', column('x')).alias('l')
        middle = table('t2', column('x'))
        inner = table('t3', column('x'))
        right = select(inner.c.x).sample(0.125).subquery('r')
        joined = left.join(middle, left.c.x == middle.c.x).join(
            right, left.c.x == right.c.x
        )
        statement = select(left.c.x).select_from(joined).sample(0.25)
        self.assertEqual(
            self.compile(statement, literal_binds=True),
            'SELECT l.x FROM t1 AS l SAMPLE 0.25 '
            'INNER JOIN t2 ON l.x = t2.x '
            'INNER JOIN (SELECT t3.x AS x FROM t3 SAMPLE 0.125) AS r '
            'ON l.x = r.x'
        )

    def test_sample_and_final_on_grouped_table(self):
        source = table('t1', column('x'))
        grouped = expression.FromGrouping(source)
        statement = select(literal_column('t1.x')).select_from(grouped)
        self.assertEqual(
            self.compile(statement.final().sample(0.25), literal_binds=True),
            'SELECT t1.x FROM (t1 FINAL SAMPLE 0.25)'
        )

    def test_sample_and_final_on_parenthesized_join(self):
        left = table('t1', column('x')).alias('l')
        right = table('t2', column('x'))
        joined = left.join(right, left.c.x == right.c.x).self_group()
        statement = select(left.c.x).select_from(joined).final().sample(0.25)
        self.assertEqual(
            self.compile(statement, literal_binds=True),
            'SELECT l.x FROM (t1 AS l FINAL SAMPLE 0.25 '
            'INNER JOIN t2 ON l.x = t2.x)'
        )

    def test_sample_scope_on_grouped_subquery(self):
        inner = table('t1', column('x'))
        subquery = select(inner.c.x).sample(0.125).subquery('s')
        grouped = expression.FromGrouping(subquery)
        statement = select(literal_column('s.x')).select_from(grouped)
        self.assertEqual(
            self.compile(statement.sample(0.25), literal_binds=True),
            'SELECT s.x FROM ((SELECT t1.x AS x FROM t1 SAMPLE 0.125) '
            'AS s SAMPLE 0.25)'
        )

    def test_sample_offset_follows_final_and_precedes_array_join(self):
        left = table('t1', column('x')).alias('l')
        right = table('t2', column('x')).alias('r')
        statement = select(left.c.x).final().sample(
            literal_column('0.25 OFFSET 0.125')
        ).array_join(func.range(left.c.x))
        for query, join_sql in (
            (statement, ''),
            (statement.join(right, left.c.x == right.c.x),
             ' INNER JOIN t2 AS r ON l.x = r.x'),
        ):
            with self.subTest(joined=bool(join_sql)):
                self.assertEqual(
                    self.compile(query),
                    'SELECT l.x FROM t1 AS l FINAL SAMPLE 0.25 OFFSET 0.125'
                    f'{join_sql} ARRAY JOIN range(l.x)'
                )


class PrewhereCompilationTestCase(CompilationTestCase):
    def test_prewhere_accumulates_before_where_after_final(self):
        source = table('t1', column('x'))
        base = select(source.c.x).where(
            source.c.x != bindparam('excluded', value=3)
        )
        statement = base.final().prewhere(
            (source.c.x == 0) | (source.c.x >= bindparam('lower', value=1)),
            source.c.x < bindparam('upper', value=5),
        ).prewhere(source.c.x != 2)
        self.assertEqual(
            self.compile(statement, literal_binds=True),
            'SELECT t1.x FROM t1 FINAL '
            'PREWHERE (t1.x = 0 OR t1.x >= 1) AND t1.x < 5 AND t1.x != 2 '
            'WHERE t1.x != 3',
        )
        self.assertEqual(
            self.compile(base.prewhere()),
            'SELECT t1.x FROM t1 WHERE t1.x != %(excluded)s',
        )

    def test_prewhere_whereclause_is_reusable_as_a_regular_filter(self):
        source = table('t1', column('x'))
        base = select(literal_column('1'))
        prefiltered = base.prewhere((source.c.x == 1) | (source.c.x == 2))
        for statement, predicate in (
            (prefiltered, 't1.x = 1 OR t1.x = 2'),
            (prefiltered.where(source.c.x < 5),
             '(t1.x = 1 OR t1.x = 2) AND t1.x < 5'),
        ):
            with self.subTest(predicate=predicate):
                clause = statement.whereclause
                compiled = clause.compile(
                    compile_kwargs={'literal_binds': True}
                )
                self.assertEqual(str(compiled), predicate)
                self.assertEqual(
                    self.compile(base.where(clause), literal_binds=True),
                    'SELECT 1 FROM t1 WHERE ' + predicate,
                )

    def test_prewhere_infers_from_and_accepts_expanding_bind(self):
        source = table('t1', column('x'))
        statement = select(literal_column('1')).prewhere(
            source.c.x.in_(bindparam('ids', expanding=True))
        )
        compiled = self._compile(statement)
        expanded = compiled.construct_expanded_state({'ids': [1, 2]})
        self.assertEqual(
            self.strip_spaces.sub('', expanded.statement),
            'SELECT 1 FROM t1 PREWHERE t1.x IN (%(ids_1)s, %(ids_2)s)',
        )
        self.assertEqual(expanded.parameters, {'ids_1': 1, 'ids_2': 2})


class WithFillCompilationTestCase(CompilationTestCase):
    def test_with_fill_orders_multiple_keys_and_aliases(self):
        source = table('t1', column('g'), column('x'), column('tie'))
        bucket = source.c.g.label('group name')
        point = source.c.x.label('point')
        statement = select(bucket, point, source.c.tie).order_by(
            with_fill('group name'),
            with_fill(point.desc(), from_=8, to=0, step=-2),
            source.c.tie.asc(),
        )
        self.assertEqual(
            self.compile(statement, literal_binds=True),
            'SELECT t1.g AS "group name", t1.x AS point, t1.tie FROM t1 '
            'ORDER BY "group name" WITH FILL, '
            'point DESC WITH FILL FROM 8 TO 0 STEP -2, t1.tie ASC',
        )

    def test_with_fill_bound_values(self):
        source = table('t1', column('x'))
        key = with_fill(source.c.x, from_=0, to=bindparam('stop', 8), step=2)
        statement = select(source.c.x).order_by(key).params(stop=10)
        query = self.session.query(source.c.x).order_by(key)
        for executable, stop in ((statement, 10), (query, 8)):
            with self.subTest(executable=type(executable)):
                compiled = self._compile(executable)
                self.assertEqual(
                    str(compiled).split('ORDER BY ', 1)[1],
                    't1.x WITH FILL '
                    'FROM %(param_1)s TO %(stop)s STEP %(param_2)s',
                )
                self.assertEqual(compiled.params, {
                    'param_1': 0, 'stop': stop, 'param_2': 2,
                })


def test_with_fill_numeric_on_server():
    numbers = func.numbers(3).table_valued('number')
    point = (numbers.c.number * 2).label('point')
    statement = expression.select(point).order_by(
        with_fill('point', from_=0, to=bindparam('stop'), step=1),
    )
    with system_native_session.bind.connect() as connection:
        for stop in (6, 7):
            rows = connection.scalars(statement, {'stop': stop}).all()
            assert rows == list(range(stop))


def test_with_fill_dates_on_server():
    numbers = func.numbers(3).table_valued('number')
    start = func.toDate(date(2024, 1, 1))
    stop = func.toDate(date(2024, 1, 7))
    day = func.addDays(start, numbers.c.number * 2).label('day')
    statement = select(day).order_by(
        with_fill(day, from_=start, to=stop, step=func.toIntervalDay(1)),
    )
    with system_native_session.bind.connect() as connection:
        assert connection.scalars(statement).all() == [
            date(2024, 1, day_number) for day_number in range(1, 7)
        ]


class SelectTestCase(BaseTestCase):
    def _make_table(self, table_name=None, *columns):
        metadata = self.metadata()
        columns = (
            (columns or (Column('x', types.Int32, primary_key=True), )) +
            (engines.Memory(), )
        )

        return Table(
            table_name or 't1',
            metadata,
            *columns
        )

    def test_group_by_with_modifiers(self):
        table = self._make_table()

        query = select(table.c.x).group_by(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 GROUP BY t1.x'
        )

        query = select(table.c.x).group_by(table.c.x).with_cube()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 GROUP BY t1.x WITH CUBE'
        )

        query = select(table.c.x).group_by(table.c.x).with_rollup()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 GROUP BY t1.x WITH ROLLUP'
        )

        query = select(table.c.x).group_by(table.c.x).with_totals()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 GROUP BY t1.x WITH TOTALS'
        )

        query = select(table.c.x).group_by(table.c.x).with_cube()\
            .with_totals()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 GROUP BY t1.x WITH CUBE WITH TOTALS'
        )

        query = select(table.c.x).group_by(table.c.x).with_rollup()\
            .with_totals()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 GROUP BY t1.x WITH ROLLUP WITH TOTALS'
        )

    def test_sample(self):
        table = self._make_table()

        query = select(table.c.x).sample(0.1).group_by(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 SAMPLE %(param_1)s GROUP BY t1.x'
        )

        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.x FROM t1 SAMPLE 0.1 GROUP BY t1.x'
        )

    def test_final(self):
        table = self._make_table()

        query = select(table.c.x).final().group_by(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 FINAL GROUP BY t1.x'
        )

    def test_limit_by(self):
        table = self._make_table()

        query = select(table.c.x).order_by(table.c.x)\
            .limit_by([table.c.x], limit=1)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 ORDER BY t1.x LIMIT %(param_1)s BY t1.x'
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.x FROM t1 ORDER BY t1.x LIMIT 1 BY t1.x'
        )

    def test_limit_by_with_offset(self):
        table = self._make_table()

        query = select(table.c.x).order_by(table.c.x)\
            .limit_by([table.c.x], offset=1, limit=2)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x FROM t1 ORDER BY t1.x '
            'LIMIT %(param_1)s, %(param_2)s BY t1.x'
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.x FROM t1 ORDER BY t1.x LIMIT 1, 2 BY t1.x'
        )

    def test_nested_type(self):
        table = self._make_table(
            't1',
            Column('x', types.Int32, primary_key=True),
            Column('parent', types.Nested(
                Column('child1', types.Int32),
                Column('child2', types.String),
            ))
        )

        query = select(
            table.c.parent.child1
        ).where(
            and_(
                table.c.parent.child1 == [1, 2],
                table.c.parent.child2 == ['foo', 'bar']
            )
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.parent.child1 FROM t1 '
            'WHERE t1.parent.child1 = [1, 2] '
            'AND t1.parent.child2 = [\'foo\', \'bar\']'
        )

    def test_nested_array_join(self):
        table = self._make_table(
            't1',
            Column('x', types.Int32, primary_key=True),
            Column('parent', types.Nested(
                Column('child1', types.Int32),
                Column('child2', types.String),
            ))
        )
        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).array_join(
            table.c.parent
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'ARRAY JOIN t1.parent'
        )

        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).array_join(
            table.c.parent.child1,
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'ARRAY JOIN t1.parent.child1'
        )

        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).array_join(
            table.c.parent.child1,
            table.c.parent.child2,
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'ARRAY JOIN t1.parent.child1, t1.parent.child2'
        )

        parent_labeled = table.c.parent.label('p')

        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).array_join(
            parent_labeled
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'ARRAY JOIN t1.parent AS p'
        )

        query = select(
            parent_labeled.child1,
            parent_labeled.child2,
            table.c.parent.child1,
        ).array_join(
            parent_labeled
        )
        self.assertEqual(
            self.compile(query),
            'SELECT p.child1, p.child2, t1.parent.child1 AS child1_1 '
            'FROM t1 '
            'ARRAY JOIN t1.parent AS p'
        )

    def test_nested_array_join_left(self):
        table = self._make_table(
            't1',
            Column('x', types.Int32, primary_key=True),
            Column('parent', types.Nested(
                Column('child1', types.Int32),
                Column('child2', types.String),
            ))
        )
        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).array_join(
            table.c.parent, left=True
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'LEFT ARRAY JOIN t1.parent'
        )

    def test_nested_left_array_join(self):
        table = self._make_table(
            't1',
            Column('x', types.Int32, primary_key=True),
            Column('parent', types.Nested(
                Column('child1', types.Int32),
                Column('child2', types.String),
            ))
        )
        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).left_array_join(
            table.c.parent
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'LEFT ARRAY JOIN t1.parent'
        )

        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).left_array_join(
            table.c.parent.child1,
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'LEFT ARRAY JOIN t1.parent.child1'
        )

        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).left_array_join(
            table.c.parent.child1,
            table.c.parent.child2,
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'LEFT ARRAY JOIN t1.parent.child1, t1.parent.child2'
        )

        parent_labeled = table.c.parent.label('p')

        query = select(
            table.c.parent.child1,
            table.c.parent.child2,
        ).left_array_join(
            parent_labeled
        )
        self.assertEqual(
            self.compile(query),
            'SELECT t1.parent.child1, t1.parent.child2 '
            'FROM t1 '
            'LEFT ARRAY JOIN t1.parent AS p'
        )

        query = select(
            parent_labeled.child1,
            parent_labeled.child2,
            table.c.parent.child1,
        ).left_array_join(
            parent_labeled
        )
        self.assertEqual(
            self.compile(query),
            'SELECT p.child1, p.child2, t1.parent.child1 AS child1_1 '
            'FROM t1 '
            'LEFT ARRAY JOIN t1.parent AS p'
        )

    def test_join(self):
        table_1 = self._make_table(
            'table_1', Column('x', types.UInt32, primary_key=True)
        )
        table_2 = self._make_table(
            'table_2', Column('y', types.UInt32, primary_key=True)
        )

        def make_statement(type=None,
                           strictness=None,
                           distribution=None,
                           full=False,
                           isouter=False):
            join = table_1.join(
                table_2,
                table_2.c.y == table_1.c.x,
                isouter=isouter,
                full=full,
                type=type,
                strictness=strictness,
                distribution=distribution
            )
            return select(table_1.c.x).select_from(join)

        def make_statement_select_join(type=None,
                                       strictness=None,
                                       distribution=None,
                                       full=False,
                                       isouter=False):
            join = select(table_1).join(
                table_2,
                table_2.c.y == table_1.c.x,
                isouter=isouter,
                full=full,
                type=type,
                strictness=strictness,
                distribution=distribution
            )
            return join

        for make_statement in (make_statement, make_statement_select_join):
            self.assertEqual(
                self.compile(make_statement(
                    type='INNER'
                )),
                'SELECT table_1.x FROM table_1 '
                'INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='INNER',
                    strictness='all'
                )),
                'SELECT table_1.x FROM table_1 '
                'ALL INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='INNER',
                    strictness='any'
                )),
                'SELECT table_1.x FROM table_1 '
                'ANY INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='INNER',
                    distribution='global'
                )),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='INNER',
                    distribution='global',
                    strictness='any'
                )),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL ANY INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='INNER',
                    distribution='global',
                    strictness='all'
                )),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL ALL INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='LEFT OUTER',
                    distribution='global',
                    strictness='all')),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL ALL LEFT OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='RIGHT OUTER',
                    distribution='global',
                    strictness='all')),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL ALL RIGHT OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='CROSS',
                    distribution='global',
                    strictness='all')),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL ALL CROSS JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(type='FULL OUTER')),
                'SELECT table_1.x FROM table_1 '
                'FULL OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(isouter=False,
                                            full=False)),
                'SELECT table_1.x FROM table_1 '
                'INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(isouter=True,
                                            full=False)),
                'SELECT table_1.x FROM table_1 '
                'LEFT OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(isouter=True,
                                            full=True)),
                'SELECT table_1.x FROM table_1 '
                'FULL OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(isouter=False,
                                            full=True)),
                'SELECT table_1.x FROM table_1 '
                'FULL OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    isouter=False, full=False,
                    type='INNER'
                )),
                'SELECT table_1.x FROM table_1 '
                'INNER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    isouter=False, full=False,
                    type='LEFT OUTER'
                )),
                'SELECT table_1.x FROM table_1 '
                'LEFT OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    isouter=False, full=False,
                    type='LEFT', strictness='ALL'
                )),
                'SELECT table_1.x FROM table_1 '
                'ALL LEFT JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    isouter=False, full=False,
                    type='LEFT', strictness='ANY'
                )),
                'SELECT table_1.x FROM table_1 '
                'ANY LEFT JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    isouter=False, full=False,
                    type='LEFT', strictness='ANY', distribution='GLOBAL'
                )),
                'SELECT table_1.x FROM table_1 '
                'GLOBAL ANY LEFT JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertRaises(
                CompileError,
                lambda: self.compile(make_statement(
                    isouter=True, full=False,
                    type='INNER', strictness='ANY', distribution='GLOBAL'
                )),
            )

            self.assertEqual(
                self.compile(make_statement(
                    type='FULL OUTER', strictness='ANY', distribution='GLOBAL'
                )),
                'SELECT table_1.x FROM table_1 GLOBAL '
                'ANY FULL OUTER JOIN table_2 ON table_2.y = table_1.x'
            )

            self.assertEqual(
                self.compile(make_statement(
                    isouter=True, full=False,
                    type='CROSS',
                )),
                'SELECT table_1.x FROM table_1 '
                'CROSS JOIN table_2 ON table_2.y = table_1.x'
            )

    def test_join_same_column_name(self):
        table_1 = self._make_table(
            'table_1', Column('x', types.UInt32, primary_key=True)
        )
        table_2 = self._make_table(
            'table_2', Column('x', types.UInt32, primary_key=True)
        )

        join = table_1.join(table_2, table_1.c.x == table_2.c.x, type='INNER')

        self.assertEqual(
            self.compile(select(table_1.c.x).select_from(join)),
            'SELECT table_1.x FROM table_1 '
            'INNER JOIN table_2 ON table_1.x = table_2.x'
        )

    def test_sql_expression_join(self):
        table_1 = self._make_table(
            'table_1', Column('x', types.UInt32, primary_key=True)
        )
        table_2 = self._make_table(
            'table_2', Column('x', types.UInt32, primary_key=True)
        )

        join = expression.join(
            table_1, table_2, onclause=table_1.c.x == table_2.c.x,
            isouter=False
        )

        self.assertEqual(
            self.compile(join),
            'table_1 INNER JOIN table_2 ON table_1.x = table_2.x'
        )

    def test_distinct_on(self):
        table = self._make_table()

        query = select(table.c.x).distinct(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT DISTINCT ON (t1.x) t1.x FROM t1'
        )

    def test_map_type(self):
        table = self._make_table(
            't1',
            Column('x', types.Int32, primary_key=True),
            Column('y', types.Map(types.String, types.String))
        )

        query = select(
            func.mapKeys(table.c.y), func.mapValues(table.c.y)
        ).where(
            func.has(table.c.y, 'foo')
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT mapKeys(t1.y) AS "mapKeys_1", '
            'mapValues(t1.y) AS "mapValues_1" '
            'FROM t1 '
            'WHERE has(t1.y, \'foo\')'
        )

    def test_nested_map_type(self):
        table = self._make_table(
            't1',
            Column('x', types.Int32, primary_key=True),
            Column(
                'y',
                types.Map(
                    types.String,
                    types.Map(types.String, types.String)
                )
            )
        )

        query = select(
            func.mapKeys(table.c.y), func.mapValues(table.c.y)
        ).where(
            func.has(table.c.y, 'foo')
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT mapKeys(t1.y) AS "mapKeys_1", '
            'mapValues(t1.y) AS "mapValues_1" '
            'FROM t1 '
            'WHERE has(t1.y, \'foo\')'
        )

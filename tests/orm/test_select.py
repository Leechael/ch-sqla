from unittest import TestCase, mock
from uuid import uuid4

from sqlalchemy import (
    Column, ForeignKey, MetaData, bindparam, exc, func, literal, select,
    tuple_,
)
from sqlalchemy.orm import aliased, joinedload, registry, relationship

from clickhouse_sqlalchemy import (
    Table, engines, make_session, types, with_fill,
)
from clickhouse_sqlalchemy import select as clickhouse_select
from clickhouse_sqlalchemy.drivers.base import clickhouse_dialect
from clickhouse_sqlalchemy.drivers.native.base import dialect as native_dialect
from clickhouse_sqlalchemy.ext.clauses import Lambda
from tests.session import system_native_session
from tests.testcase import NativeSessionTestCase, CompilationTestCase


class SelectTestCase(CompilationTestCase):

    def _make_table(self, *columns):
        columns = columns + (engines.Memory(), )
        return Table(
            't1', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            *columns
        )

    def test_select(self):
        table = self._make_table()

        query = self.session.query(table.c.x)\
            .filter(table.c.x.in_([1, 2]))\
            .having(func.count() > 0)\
            .order_by(table.c.x.desc())
        self.assertEqual(
            self.compile(query, render_postcompile=True),
            'SELECT t1.x AS t1_x '
            'FROM t1 '
            'WHERE t1.x IN (%(x_1_1)s, %(x_1_2)s) '
            'HAVING count(*) > %(count_1)s '
            'ORDER BY t1.x DESC'
        )

    def test_very_simple_select(self):
        # A non-CH specific select statement should work too.

        query = select(literal(1).label('col1'))
        self.assertEqual(
            self.compile(query),
            'SELECT %(param_1)s AS col1'
        )

    def test_group_by_query(self):
        table = self._make_table()

        query = self.session.query(table.c.x).group_by(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 GROUP BY t1.x'
        )

        query = self.session.query(table.c.x).group_by(table.c.x).with_cube()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 GROUP BY t1.x WITH CUBE'
        )
        with self.assertRaises(exc.InvalidRequestError) as ex:
            self.session.query(table.c.x).with_cube()
        with self.assertRaises(exc.InvalidRequestError) as ex:
            self.session.query(table.c.x).with_cube().with_rollup()
        self.assertIn('with_cube', str(ex.exception))

        query = self.session.query(table.c.x).group_by(table.c.x).with_rollup()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 GROUP BY t1.x WITH ROLLUP'
        )
        with self.assertRaises(exc.InvalidRequestError) as ex:
            self.session.query(table.c.x).with_rollup()
        with self.assertRaises(exc.InvalidRequestError) as ex:
            self.session.query(table.c.x).with_rollup().with_cube()
        self.assertIn('with_rollup', str(ex.exception))

        query = self.session.query(table.c.x).group_by(table.c.x).with_totals()
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 GROUP BY t1.x WITH TOTALS'
        )
        with self.assertRaises(exc.InvalidRequestError) as ex:
            self.session.query(table.c.x).with_totals()
        self.assertIn('with_totals', str(ex.exception))

    def test_array_join(self):
        table = self._make_table(
            Column('nested.array_column', types.Array(types.Int8)),
            Column('nested.another_array_column', types.Array(types.Int8))
        )
        first_label = table.c['nested.array_column'].label('from_array')
        second_not_label = table.c['nested.another_array_column']
        query = self.session.query(first_label, second_not_label)\
            .array_join(first_label, second_not_label)
        self.assertEqual(
            self.compile(query),
            'SELECT '
            't1."nested.array_column" AS from_array, '
            't1."nested.another_array_column" '
            'AS "t1_nested.another_array_column" '
            'FROM t1 '
            'ARRAY JOIN t1."nested.array_column" AS from_array, '
            't1."nested.another_array_column"'
        )

    def test_array_join_left(self):
        table = self._make_table(
            Column('nested.array_column', types.Array(types.Int8)),
            Column('nested.another_array_column', types.Array(types.Int8))
        )
        first_label = table.c['nested.array_column'].label('from_array')
        second_not_label = table.c['nested.another_array_column']
        query = self.session.query(first_label, second_not_label)\
            .array_join(first_label, second_not_label, left=True)
        self.assertEqual(
            self.compile(query),
            'SELECT '
            't1."nested.array_column" AS from_array, '
            't1."nested.another_array_column" '
            'AS "t1_nested.another_array_column" '
            'FROM t1 '
            'LEFT ARRAY JOIN t1."nested.array_column" AS from_array, '
            't1."nested.another_array_column"'
        )

    def test_left_array_join(self):
        table = self._make_table(
            Column('nested.array_column', types.Array(types.Int8)),
            Column('nested.another_array_column', types.Array(types.Int8))
        )
        first_label = table.c['nested.array_column'].label('from_array')
        second_not_label = table.c['nested.another_array_column']
        query = self.session.query(first_label, second_not_label)\
            .left_array_join(first_label, second_not_label)
        self.assertEqual(
            self.compile(query),
            'SELECT '
            't1."nested.array_column" AS from_array, '
            't1."nested.another_array_column" '
            'AS "t1_nested.another_array_column" '
            'FROM t1 '
            'LEFT ARRAY JOIN t1."nested.array_column" AS from_array, '
            't1."nested.another_array_column"'
        )

    def test_sample(self):
        table = self._make_table()

        query = self.session.query(table.c.x).sample(0.1).group_by(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 SAMPLE %(param_1)s GROUP BY t1.x'
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.x AS t1_x FROM t1 SAMPLE 0.1 GROUP BY t1.x'
        )

    def test_array_join_with_sample(self):
        table = self._make_table(
            Column('nested.array_column', types.Array(types.Int8)),
            Column('nested.another_array_column', types.Array(types.Int8)),
            engines.MergeTree(
                order_by="x",
                sample_by="x",
            )
        )
        first_label = table.c['nested.array_column'].label('from_array')
        second_not_label = table.c['nested.another_array_column']
        query = self.session.query(first_label, second_not_label).sample(0.1)\
            .array_join(first_label, second_not_label)

        self.assertEqual(
            self.compile(query),
            'SELECT '
            't1."nested.array_column" AS from_array, '
            't1."nested.another_array_column" '
            'AS "t1_nested.another_array_column" '
            'FROM t1 '
            'SAMPLE %(param_1)s '
            'ARRAY JOIN t1."nested.array_column" AS from_array, '
            't1."nested.another_array_column"'
        )

    def test_array_join_left_with_sample(self):
        table = self._make_table(
            Column('nested.array_column', types.Array(types.Int8)),
            Column('nested.another_array_column', types.Array(types.Int8)),
            engines.MergeTree(
                order_by="x",
                sample_by="x",
            )
        )
        first_label = table.c['nested.array_column'].label('from_array')
        second_not_label = table.c['nested.another_array_column']
        query = self.session.query(first_label, second_not_label).sample(0.3)\
            .array_join(first_label, second_not_label, left=True)
        self.assertEqual(
            self.compile(query),
            'SELECT '
            't1."nested.array_column" AS from_array, '
            't1."nested.another_array_column" '
            'AS "t1_nested.another_array_column" '
            'FROM t1 '
            'SAMPLE %(param_1)s '
            'LEFT ARRAY JOIN t1."nested.array_column" AS from_array, '
            't1."nested.another_array_column"'
        )

    def test_final(self):
        table = self._make_table()

        query = self.session.query(table.c.x).final().group_by(table.c.x)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 FINAL GROUP BY t1.x'
        )

    def test_limit_by(self):
        table = self._make_table()

        query = self.session.query(table.c.x).order_by(table.c.x)\
            .limit_by([table.c.x], limit=1)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 ORDER BY t1.x '
            'LIMIT %(param_1)s BY t1.x'
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.x AS t1_x FROM t1 ORDER BY t1.x LIMIT 1 BY t1.x'
        )

    def test_limit_by_with_offset(self):
        table = self._make_table()

        query = self.session.query(table.c.x).order_by(table.c.x)\
            .limit_by([table.c.x], offset=1, limit=2)
        self.assertEqual(
            self.compile(query),
            'SELECT t1.x AS t1_x FROM t1 ORDER BY t1.x '
            'LIMIT %(param_1)s, %(param_2)s BY t1.x'
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'SELECT t1.x AS t1_x FROM t1 ORDER BY t1.x LIMIT 1, 2 BY t1.x'
        )

    def test_select_modifiers_with_mapped_columns(self):
        table = self._make_table()
        mapper_registry = registry()
        self.addCleanup(mapper_registry.dispose)

        class Model:
            pass

        mapper_registry.map_imperatively(Model, table)
        for selected, column in ((table, table.c.x), (Model, Model.x),
                                 (Model.x, Model.x)):
            stmt = clickhouse_select(selected)
            with self.subTest(selected=selected, modifier='FINAL'):
                self.assertEqual(
                    self.compile(stmt.final()), 'SELECT t1.x FROM t1 FINAL'
                )
            with self.subTest(selected=selected, modifier='SAMPLE'):
                sampled = stmt.sample(0.25)
                self.assertEqual(
                    self.compile(sampled),
                    'SELECT t1.x FROM t1 SAMPLE %(param_1)s'
                )
                self.assertEqual(self._compile(sampled).params,
                                 {'param_1': 0.25})
            with self.subTest(selected=selected, modifier='LIMIT BY'):
                limited = stmt.order_by(column).limit_by(
                    [column], offset=1, limit=2
                )
                self.assertEqual(
                    self.compile(limited),
                    'SELECT t1.x FROM t1 ORDER BY t1.x '
                    'LIMIT %(param_1)s, %(param_2)s BY t1.x'
                )
                self.assertEqual(self._compile(limited).params,
                                 {'param_1': 1, 'param_2': 2})
            self.assertEqual(self.compile(stmt), 'SELECT t1.x FROM t1')

    def test_prewhere_with_aliased_orm_entity(self):
        table = self._make_table()
        mapper_registry = registry()
        self.addCleanup(mapper_registry.dispose)

        class Model:
            pass

        mapper_registry.map_imperatively(Model, table)
        model = aliased(Model, name='m')

        def add_filters(statement):
            return statement.prewhere(
                model.x > bindparam('lower', value=1)
            ).prewhere(model.x < 10).where(model.x != 5)

        statement = add_filters(clickhouse_select(model))
        query = add_filters(self.session.query(model))
        for stmt in (statement, query.statement):
            with self.subTest(statement_type=type(stmt)):
                compiled = self.compile(stmt, literal_binds=True)
                self.assertEqual(
                    compiled.split(' FROM ', 1)[1],
                    't1 AS m PREWHERE m.x > 1 AND m.x < 10 WHERE m.x != 5',
                )

    def test_query_prewhere_whereclause_is_reusable_as_a_regular_filter(self):
        table = self._make_table()
        base = self.session.query(table.c.x)
        query = base.filter(table.c.x < 5).prewhere(table.c.x > 1)
        clause = query.whereclause
        self.assertEqual(
            str(clause.compile(compile_kwargs={'literal_binds': True})),
            't1.x < 5 AND t1.x > 1',
        )
        self.assertEqual(
            self.compile(base.filter(clause), literal_binds=True),
            'SELECT t1.x AS t1_x FROM t1 WHERE t1.x < 5 AND t1.x > 1',
        )

    def test_query_prewhere_rejects_mutations_before_execution(self):
        table = self._make_table(Column('value', types.Int32))
        mapper_registry = registry()
        self.addCleanup(mapper_registry.dispose)

        class Model:
            pass

        mapper_registry.map_imperatively(Model, table)
        query = self.session.query(Model).prewhere(Model.x > 1)
        with mock.patch.object(self.session, 'execute') as execute:
            execute.side_effect = lambda stmt, *args, **kw: self.compile(stmt)
            for mutate, args in ((query.update, ({Model.value: 2},)),
                                 (query.delete, ())):
                with self.subTest(mutation=mutate.__name__):
                    with self.assertRaisesRegex(
                        exc.CompileError,
                        'PREWHERE is only supported on SELECT'
                    ):
                        mutate(*args)
            execute.assert_not_called()

    def test_final_targets_inner_select_for_joined_eager_load(self):
        table = self._make_table()
        child_table = Table(
            'child', table.metadata,
            Column('id', types.Int32, primary_key=True),
            Column('parent_id', types.Int32, ForeignKey(table.c.x)),
            engines.Memory(),
        )
        mapper_registry = registry()
        self.addCleanup(mapper_registry.dispose)

        class Parent:
            pass

        class Child:
            pass

        mapper_registry.map_imperatively(Child, child_table)
        mapper_registry.map_imperatively(
            Parent, table, properties={'children': relationship(Child)}
        )
        for stmt in (
            clickhouse_select(Parent).final(),
            self.session.query(Parent).final(),
        ):
            with self.subTest(statement_type=type(stmt)):
                stmt = stmt.options(joinedload(Parent.children)).limit(5)
                sql = ' '.join(self.compile(stmt, literal_binds=True).split())
                self.assertIn('FROM t1 FINAL LIMIT 5) AS anon_1', sql)
                self.assertEqual(sql.count('FINAL'), 1)

    def test_query_modifiers_have_distinct_cache_keys_when_nested(self):
        table = self._make_table()
        query = self.session.query(table.c.x)
        plain_nested_key = select(query.statement.subquery())._generate_cache_key()
        self.assertIsNotNone(plain_nested_key)
        seen_keys = {plain_nested_key.key}
        for modified in (query.final(), query.sample(0.25),
                         query.limit_by([table.c.x], limit=2)):
            with self.subTest(query=modified):
                nested = select(modified.statement.subquery())
                nested_key = nested._generate_cache_key()
                self.assertIsNotNone(nested_key)
                self.assertNotIn(nested_key.key, seen_keys)
                seen_keys.add(nested_key.key)

    def test_lambda_functions(self):
        query = self.session.query(
            func.arrayFilter(
                Lambda(lambda x: x.like('%World%')),
                literal(['Hello', 'abc World'], types.Array(types.String))
            ).label('test')
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            "SELECT arrayFilter("
            "x -> x LIKE '%%World%%', ['Hello', 'abc World']"
            ") AS test"
        )


class CoreORMModifierCompilationTestCase(TestCase):
    @staticmethod
    def _compile_sql(statement):
        compiled = statement.compile(
            dialect=native_dialect(), compile_kwargs={'literal_binds': True}
        )
        return ' '.join(str(compiled).split())

    def setUp(self):
        self.table = Table(
            't1', MetaData(),
            Column('x', types.Int32, primary_key=True),
            Column('items', types.Array(types.Int32)),
            engines.Memory(),
        )
        self.mapper_registry = registry()
        self.addCleanup(self.mapper_registry.dispose)

        class Model:
            pass

        self.mapper = self.mapper_registry.map_imperatively(Model, self.table)
        self.model = Model

    def test_array_join_preserves_aliased_mapped_entity(self):
        model = aliased(self.model, name='m')
        stmt = clickhouse_select(model)
        for add_join, keyword in (
            (stmt.array_join, 'ARRAY JOIN'),
            (stmt.left_array_join, 'LEFT ARRAY JOIN'),
        ):
            with self.subTest(keyword=keyword):
                self.assertEqual(
                    self._compile_sql(add_join(model.items)),
                    f'SELECT m.x, m.items FROM t1 AS m {keyword} m.items',
                )
        self.assertEqual(
            self._compile_sql(stmt), 'SELECT m.x, m.items FROM t1 AS m'
        )

    def test_group_by_modifiers_preserve_aliased_mapped_attribute(self):
        model = aliased(self.model, name='m')
        stmt = clickhouse_select(model.x).group_by(model.x)
        for modified, suffix in (
            (stmt.with_cube(), 'WITH CUBE'),
            (stmt.with_rollup(), 'WITH ROLLUP'),
            (stmt.with_totals(), 'WITH TOTALS'),
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    self._compile_sql(modified),
                    f'SELECT m.x FROM t1 AS m GROUP BY m.x {suffix}',
                )

    def test_array_join_and_group_by_modifiers_target_eager_inner_select(self):
        child_table = Table(
            'child', self.table.metadata,
            Column('id', types.Int32, primary_key=True),
            Column('parent_id', types.Int32, ForeignKey(self.table.c.x)),
            engines.Memory(),
        )

        class Child:
            pass

        self.mapper_registry.map_imperatively(Child, child_table)
        self.mapper.add_property('children', relationship(Child))
        model = self.model
        stmt = clickhouse_select(model).array_join(model.items).group_by(
            model.x, model.items
        ).with_totals().options(joinedload(model.children)).limit(5)
        sql = self._compile_sql(stmt)
        self.assertIn(
            'FROM t1 ARRAY JOIN t1.items GROUP BY t1.x, t1.items '
            'WITH TOTALS LIMIT 5) AS anon_1 LEFT OUTER JOIN child',
            sql,
        )
        self.assertEqual(sql.count('ARRAY JOIN'), 1)
        self.assertEqual(sql.count('WITH TOTALS'), 1)


class WithFillEagerLoadTestCase(TestCase):
    def test_limit_keeps_fill_in_inner_order_by(self):
        mapper_registry = registry()
        self.addCleanup(mapper_registry.dispose)
        metadata = mapper_registry.metadata
        parent = Table(
            'parent', metadata, Column('id', types.Int32, primary_key=True),
        )
        child = Table(
            'child', metadata, Column('id', types.Int32, primary_key=True),
            Column('parent_id', types.Int32, ForeignKey(parent.c.id)),
        )

        class Parent:
            pass

        class Child:
            pass

        mapper_registry.map_imperatively(Child, child)
        mapper_registry.map_imperatively(
            Parent, parent, properties={'children': relationship(Child)}
        )

        for key, direction, start, stop, step in (
            (Parent.id.asc(), 'ASC', 0, 5, 1),
            (Parent.id.desc(), 'DESC', 5, 0, -1),
        ):
            with self.subTest(direction=direction):
                stmt = clickhouse_select(Parent).options(
                    joinedload(Parent.children)
                ).order_by(with_fill(key, from_=start, to=stop, step=step))
                sql = ' '.join(str(stmt.limit(5).compile(
                    dialect=clickhouse_dialect,
                    compile_kwargs={'literal_binds': True},
                )).split())
                self.assertIn('FROM (SELECT parent.id AS id FROM parent', sql)
                self.assertIn(
                    f'ORDER BY parent.id {direction} WITH FILL '
                    f'FROM {start} TO {stop} STEP {step} LIMIT 5) AS anon_1',
                    sql,
                )
                self.assertTrue(
                    sql.endswith(f'ORDER BY anon_1.id {direction}'), sql
                )
                self.assertEqual(sql.count('WITH FILL'), 1)


class QueryModifierCacheTestCase(TestCase):
    def test_prewhere_on_merge_tree(self):
        source = Table(
            f'test_prewhere_{uuid4().hex}', MetaData(),
            Column('x', types.UInt64, primary_key=True),
            Column('value', types.UInt64),
            engines.ReplacingMergeTree(order_by='x'), schema='default',
        )
        mapper_registry = registry()
        self.addCleanup(mapper_registry.dispose)

        class Model:
            pass

        mapper_registry.map_imperatively(Model, source)
        with system_native_session.bind.connect() as connection:
            source.create(connection)
            try:
                connection.execute(source.insert(), [
                    {'x': x, 'value': x % 2} for x in range(1, 6)
                ])
                stmt = clickhouse_select(source.c.x).final().prewhere(
                    source.c.x >= bindparam('start')
                ).where(source.c.value == bindparam('value')).order_by(
                    source.c.x
                )
                self.assertEqual(
                    connection.scalars(stmt, {'start': 2, 'value': 1}).all(),
                    [3, 5],
                )

                cache = {}
                connection.execution_options(compiled_cache=cache)
                with make_session(connection) as session:
                    plain = session.query(Model.x).order_by(Model.x)
                    where = plain.filter(Model.x >= 2, Model.x < 4)
                    first = plain.prewhere(Model.x >= 2).prewhere(Model.x < 4)
                    second = plain.prewhere(Model.x >= 3).prewhere(Model.x < 5)
                    for query, expected in (
                        (plain, [1, 2, 3, 4, 5]), (where, [2, 3]),
                        (first, [2, 3]), (second, [3, 4]),
                    ):
                        self.assertEqual(
                            [row[0] for row in query.all()], expected
                        )
                    self.assertEqual(len(cache), 3)
            finally:
                source.drop(connection)

    def test_limit_by_does_not_share_compiled_sql(self):
        numbers = Table(
            'numbers', MetaData(), Column('number', types.UInt64),
            schema='system',
        )
        source = select(numbers.c.number).limit(5).subquery()
        groups = func.intDiv(source.c.number, 10)
        engine = system_native_session.bind
        for first in ('plain', 'limited'):
            with self.subTest(first=first), engine.connect() as connection:
                cache = {}
                connection = connection.execution_options(compiled_cache=cache)
                with make_session(connection) as session:
                    plain = session.query(source.c.number).order_by(
                        source.c.number
                    ).limit(5)
                    queries = {
                        'plain': (plain, [0, 1, 2, 3, 4]),
                        'limited': (plain.limit_by([groups], limit=2), [0, 1]),
                    }
                    second = 'limited' if first == 'plain' else 'plain'
                    for name in (first, second):
                        query, expected = queries[name]
                        self.assertEqual([row[0] for row in query.all()],
                                         expected)
                    self.assertEqual(
                        [row[0] for row in plain.limit_by(
                            [groups], limit=1, offset=2
                        ).all()], [2]
                    )
                    self.assertEqual(len(cache), 3)


class JoinTestCase(CompilationTestCase):
    def test_joins(self):
        t1, t2 = [Table(
            't{}'.format(i), self.metadata(),
            Column('x', types.Int32, primary_key=True),
            Column('y', types.Int32, primary_key=True),
            engines.Memory()
        ) for i in range(1, 3)]

        query = self.session.query(t1.c.x, t2.c.x) \
            .join(
            t2,
            t1.c.x == t2.c.y,
            strictness='any')

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "ANY INNER JOIN t2 ON t1.x = t2.y"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .join(
            t2,
            t1.c.x == t2.c.y,
            type='inner',
            strictness='any')

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "ANY INNER JOIN t2 ON t1.x = t2.y"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .join(
            t2,
            tuple_(t1.c.x, t2.c.y),
            type='inner',
            strictness='all'
        )

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "ALL INNER JOIN t2 USING (x, y)"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .join(t2,
                  tuple_(t1.c.x, t2.c.y),
                  type='inner',
                  strictness='all',
                  distribution='global')

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "GLOBAL ALL INNER JOIN t2 USING (x, y)"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .outerjoin(
            t2,
            tuple_(t1.c.x, t2.c.y),
            type='left outer',
            strictness='all',
            distribution='global'
        )

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "GLOBAL ALL LEFT OUTER JOIN t2 USING (x, y)"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .outerjoin(
            t2,
            tuple_(t1.c.x, t2.c.y),
            type='LEFT OUTER',
            strictness='ALL',
            distribution='GLOBAL'
        )

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "GLOBAL ALL LEFT OUTER JOIN t2 USING (x, y)"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .outerjoin(t2,
                       tuple_(t1.c.x, t2.c.y),
                       strictness='ALL',
                       type='FULL OUTER')

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "ALL FULL OUTER JOIN t2 USING (x, y)"
        )

    def test_multiple_joins(self):
        t1, t2, t3 = [Table(
            't{}'.format(i), self.metadata(),
            Column('x', types.Int32, primary_key=True),
            Column('y', types.Int32, primary_key=True),
            engines.Memory()
        ) for i in range(1, 4)]

        query = self.session.query(t1.c.x, t2.c.x) \
            .join(t2, t1.c.x == t2.c.y, strictness='any') \
            .join(t3, t1.c.x == t3.c.y, strictness='any')

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "ANY INNER JOIN t2 ON t1.x = t2.y "
            "ANY INNER JOIN t3 ON t1.x = t3.y"
        )

        query = self.session.query(t1.c.x, t2.c.x) \
            .join(t2, t1.c.x == t2.c.y, strictness='any') \
            .outerjoin(t3, t1.c.x == t3.c.y, strictness='any')

        self.assertEqual(
            self.compile(query),
            "SELECT t1.x AS t1_x, t2.x AS t2_x FROM t1 "
            "ANY INNER JOIN t2 ON t1.x = t2.y "
            "ANY LEFT OUTER JOIN t3 ON t1.x = t3.y"
        )


class JoinExecuteTestCase(NativeSessionTestCase):
    def test_execute_full_join(self):
        t1 = Table(
            't1', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            engines.Memory()
        )
        t1.create(self.session.bind)
        t2 = Table(
            't2', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            engines.Memory()
        )
        t2.create(self.session.bind)

        self.session.query(t1.c.x, t2.c.x) \
            .outerjoin(t2, t1.c.x == t2.c.x, strictness='any') \
            .all()


class YieldTest(NativeSessionTestCase):
    def test_yield_per_and_execution_options(self):
        numbers = Table(
            'numbers', self.metadata(),
            Column('number', types.UInt64, primary_key=True),
            schema='system'
        )

        query = self.session.query(numbers.c.number) \
            .limit(100) \
            .yield_per(15) \
            .execution_options(foo='bar')

        self.assertEqual(query.load_options._yield_per, 15)

        # emit query for the first 'select version()'
        self.session.query(literal(1)).scalar()

        do_execute_orig = self.session.bind.dialect.do_execute

        def side_effect(*args, **kwargs):
            context = args[3]
            options = context.execution_options
            self.assertEqual(options['stream_results'], True)
            self.assertEqual(options['foo'], 'bar')
            self.assertEqual(options['max_row_buffer'], 15)
            return do_execute_orig(*args, **kwargs)

        tgt = 'clickhouse_sqlalchemy.drivers.base.ClickHouseDialect.do_execute'
        with mock.patch(tgt, side_effect=side_effect):
            query.all()

    def test_basic(self):
        numbers = Table(
            'numbers', self.metadata(),
            Column('number', types.UInt64, primary_key=True),
            schema='system'
        )

        q = iter(
            self.session.query(numbers.c.number).yield_per(1).limit(3)
        )

        ret = []
        ret.append(next(q))
        ret.append(next(q))
        ret.append(next(q))

        with self.assertRaises(StopIteration):
            next(q)

        self.assertEqual(ret, [(0, ), (1, ), (2, )])

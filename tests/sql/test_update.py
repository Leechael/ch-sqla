from sqlalchemy import Column, bindparam, exc, func, select, update

from clickhouse_sqlalchemy import types, Table, engines
from tests.testcase import CompilationTestCase, NativeSessionTestCase
from tests.util import mock_object_attr


class UpdateAssignmentTestCase(CompilationTestCase):
    def setUp(self):
        super().setUp()
        self.table = Table(
            'events', self.metadata(),
            Column('id', types.Int32, primary_key=True),
            Column('value', types.Int32),
            Column('select', types.Int32),
            engines.MergeTree(order_by=('id', )),
            schema='analytics'
        )

    def test_update_from_column(self):
        table = self.table
        query = table.update().where(table.c.id == 25).values(
            value=table.c['select']
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'ALTER TABLE analytics.events UPDATE value="select" WHERE id = 25'
        )

    def test_update_from_arithmetic_and_function(self):
        table = self.table
        value = func.abs(
            table.c['select'] - bindparam('offset', 3)
        ) + table.c.value
        query = table.update().where(
            table.c.id == bindparam('id', 25)
        ).values(value=value)
        compiled = self._compile(query)
        self.assertEqual(
            str(compiled),
            'ALTER TABLE analytics.events UPDATE '
            'value=(abs("select" - %(offset)s) + value) WHERE id = %(id)s'
        )
        self.assertEqual(compiled.params, {'offset': 3, 'id': 25})

    def test_update_with_scalar_select(self):
        table = self.table
        lookup = select(func.max(table.c.value)).where(table.c.id == 2)
        query = table.update().where(table.c.id == 25).values(
            value=table.c.value + lookup.scalar_subquery()
        )
        self.assertEqual(
            self.compile(query, literal_binds=True),
            'ALTER TABLE analytics.events UPDATE value=(value + '
            '(SELECT max(analytics.events.value) AS max_1 '
            'FROM analytics.events WHERE analytics.events.id = 2)) '
            'WHERE id = 25'
        )


class UpdateTestCase(NativeSessionTestCase):
    def test_update(self):
        t1 = Table(
            't1', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            engines.MergeTree('x', order_by=('x', ))
        )

        query = t1.update().where(t1.c.x == 25).values(x=5)
        statement = self.compile(query, literal_binds=True)
        self.assertEqual(statement, 'ALTER TABLE t1 UPDATE x=5 WHERE x = 25')

        query = update(t1).where(t1.c.x == 25).values(x=5)
        statement = self.compile(query, literal_binds=True)
        self.assertEqual(statement, 'ALTER TABLE t1 UPDATE x=5 WHERE x = 25')

    def test_update_without_where(self):
        t1 = Table(
            't1', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            engines.MergeTree('x', order_by=('x', ))
        )

        query = t1.update().values(x=5)
        with self.assertRaises(exc.CompileError) as ex:
            self.compile(query, literal_binds=True)

        self.assertEqual(str(ex.exception), 'WHERE clause is required')

        query = update(t1).values(x=5)
        with self.assertRaises(exc.CompileError) as ex:
            self.compile(query, literal_binds=True)

        self.assertEqual(str(ex.exception), 'WHERE clause is required')

    def test_update_unsupported(self):
        t1 = Table(
            't1', self.metadata(),
            Column('x', types.Int32, primary_key=True),
            engines.MergeTree(order_by=(func.tuple(), ))
        )
        t1.drop(bind=self.session.bind, if_exists=True)
        t1.create(bind=self.session.bind)

        with self.assertRaises(exc.CompileError) as ex:
            dialect = self.session.bind.dialect
            with mock_object_attr(dialect, 'supports_update', False):
                self.session.execute(
                    t1.update().where(t1.c.x == 25).values(x=5)
                )

        self.assertEqual(
            str(ex.exception),
            'ALTER UPDATE is not supported by this server version'
        )

        with self.assertRaises(exc.CompileError) as ex:
            dialect = self.session.bind.dialect
            with mock_object_attr(dialect, 'supports_update', False):
                self.session.execute(
                    update(t1).where(t1.c.x == 25).values(x=5)
                )

        self.assertEqual(
            str(ex.exception),
            'ALTER UPDATE is not supported by this server version'
        )

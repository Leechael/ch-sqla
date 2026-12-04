from sqlalchemy import (
    Column, MetaData, bindparam, exc, func, literal_column, select, text,
)

from clickhouse_sqlalchemy import engines, types, Table
from asynch.errors import TypeMismatchError

from tests.testcase import AsynchSessionTestCase


class NativeInsertTestCase(AsynchSessionTestCase):
    async def test_rowcount_return1(self):
        metadata = self.metadata()
        table = Table(
            'test', metadata,
            Column('x', types.UInt32, primary_key=True),
            engines.Memory()
        )
        await self.run_sync(metadata.drop_all)
        await self.run_sync(metadata.create_all)

        rv = await self.session.execute(
            table.insert(),
            [{'x': x} for x in range(5)]
        )

        self.assertEqual(rv.rowcount, 5)
        self.assertEqual(
            await self.session.run_sync(
                lambda sc: sc.query(func.count()).select_from(table).scalar()
            ),
            5
        )

        rv = await self.session.execute(
            text('INSERT INTO test SELECT * FROM system.numbers LIMIT 5')
        )
        self.assertEqual(rv.rowcount, -1)

    async def test_core_nested_mapping_and_reflected_columns_round_trip(self):
        table = Table(
            'test_async_nested', self.metadata(),
            Column('id', types.UInt32),
            Column('members', types.Nested(Column('name', types.String))),
            Column('members_name', types.String),
            engines.Memory(),
        )
        async with self.session.bind.begin() as connection:
            await connection.execution_options(settings={
                **connection.sync_connection.get_execution_options().get(
                    'settings', {}
                ),
                'flatten_nested': 1,
            })
            await connection.run_sync(table.create)
            try:
                await connection.execute(table.insert(), {
                    'id': 1, 'members': {'name': ['Alice']},
                    'members_name': 'first',
                })
                reflected = await connection.run_sync(lambda sync: Table(
                    table.name, MetaData(), autoload_with=sync,
                ))
                await connection.execute(reflected.insert(), [
                    {'id': 2, 'members.name': ['Bob'],
                     'members_name': 'second'},
                    {'id': 3, 'members.name': [], 'members_name': 'third'},
                ])
                result = await connection.execute(select(
                    reflected.c.id, reflected.c['members.name'],
                    reflected.c.members_name,
                ).order_by(reflected.c.id))
                self.assertEqual(result.all(), [
                    (1, ['Alice'], 'first'), (2, ['Bob'], 'second'),
                    (3, [], 'third'),
                ])
            finally:
                await connection.run_sync(table.drop)

    async def test_core_insert_with_inline_expression_and_bound_value(self):
        metadata = self.metadata()
        table = Table(
            'test_mixed_insert', metadata,
            Column('x', types.UInt32),
            Column('y', types.UInt32),
            engines.Memory(),
        )
        await self.run_sync(metadata.create_all)
        statement = table.insert().values(
            x=literal_column('toUInt32(42)'), y=bindparam('y')
        )

        await self.session.execute(statement, {'y': 1})
        with self.assertRaisesRegex(
            NotImplementedError, 'Batch INSERT with inline SQL expressions'
        ):
            await self.session.execute(statement, [{'y': 2}, {'y': 3}])

        result = await self.session.execute(select(table.c.x, table.c.y))
        self.assertEqual(result.all(), [(42, 1)])

    async def test_core_insert_with_inline_only_values(self):
        metadata = self.metadata()
        table = Table(
            'test_inline_only_insert', metadata,
            Column('x', types.UInt32),
            engines.Memory(),
        )
        await self.run_sync(metadata.drop_all)
        await self.run_sync(metadata.create_all)
        try:
            statement = table.insert().values(
                x=literal_column('toUInt32(42)')
            )
            await self.session.execute(statement)
            with self.assertRaisesRegex(
                NotImplementedError, 'Batch INSERT with inline SQL expressions'
            ):
                await self.session.execute(statement, [{}, {}])

            result = await self.session.execute(select(table.c.x))
            self.assertEqual(result.all(), [(42,)])
        finally:
            await self.run_sync(metadata.drop_all)

    async def test_core_insert_with_multi_values(self):
        metadata = self.metadata()
        table = Table(
            'test_multi_values_insert', metadata,
            Column('x', types.UInt32),
            engines.Memory(),
        )
        await self.run_sync(metadata.drop_all)
        await self.run_sync(metadata.create_all)
        try:
            statement = table.insert().values([{'x': 1}, {'x': 2}])
            await self.session.execute(statement)

            result = await self.session.execute(
                select(table.c.x).order_by(table.c.x)
            )
            self.assertEqual(result.all(), [(1,), (2,)])
        finally:
            await self.run_sync(metadata.drop_all)

    async def test_types_check(self):
        metadata = self.metadata()
        table = Table(
            'test', metadata,
            Column('x', types.UInt32, primary_key=True),
            engines.Memory()
        )
        await self.run_sync(metadata.drop_all)
        await self.run_sync(metadata.create_all)

        with self.assertRaises(exc.DBAPIError) as ex:
            await self.session.execute(
                table.insert(),
                [{'x': -1}],
                execution_options=dict(types_check=True),
            )
        self.assertIsInstance(ex.exception.orig, TypeMismatchError)
        self.assertIn('-1 for column "x"', str(ex.exception))

        with self.assertRaises(exc.DBAPIError) as ex:
            await self.session.execute(table.insert(), {'x': -1})
        self.assertIsInstance(ex.exception.orig, TypeMismatchError)
        self.assertIn(
            'Repeat query with types_check=True for detailed info',
            str(ex.exception)
        )

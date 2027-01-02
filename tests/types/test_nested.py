from contextlib import contextmanager

from sqlalchemy import bindparam, Column, func, inspect, literal, select, text
from sqlalchemy.orm import Session, registry

from clickhouse_sqlalchemy import Table, engines, types
from tests.testcase import BaseTestCase
from tests.util import with_native_and_http_sessions


@with_native_and_http_sessions
class NestedTypeTestCase(BaseTestCase):
    @contextmanager
    def _nested_connection(self, flatten_nested):
        connection = self.session.bind.connect()
        if connection.dialect.driver == 'http':
            transport = connection.connection.driver_connection.transport
            old_setting = transport.ch_settings.get('flatten_nested')
            transport.ch_settings['flatten_nested'] = str(flatten_nested)
        else:
            old_setting = None
            try:
                settings = dict(connection.get_execution_options()['settings'])
            except KeyError:
                settings = {}
            settings['flatten_nested'] = flatten_nested
            connection = connection.execution_options(settings=settings)

        try:
            yield connection
        finally:
            if connection.dialect.driver == 'http':
                if old_setting is None:
                    transport.ch_settings.pop('flatten_nested', None)
                else:
                    transport.ch_settings['flatten_nested'] = old_setting
            connection.close()

    def _nested_table(self):
        return Table(
            'test_nested',
            self.metadata(),
            Column('id', types.UInt32),
            Column(
                'members',
                types.Nested(
                    Column('name', types.String),
                    Column('age', types.UInt8),
                )
            ),
            engines.Memory()
        )

    def _unflattened_nested_table(self):
        return Table(
            'test_nested_unflattened',
            self.metadata(),
            Column(
                'n',
                types.Nested(
                    Column('a', types.UInt32),
                    Column(
                        'b',
                        types.Nested(
                            Column('c', types.String),
                            Column(
                                'd',
                                types.Nested(Column('e', types.Date))
                            ),
                        )
                    ),
                )
            ),
            engines.Memory()
        )

    def _effective_flatten_nested(self, connection):
        value = connection.execute(
            text("SELECT getSetting('flatten_nested')")
        ).fetchall()[0][0]
        if isinstance(value, str):
            return value.strip().lower() in ('1', 'true')
        return bool(value)

    def test_flatten_nested_one_level_batch_insert_mapping_round_trip(self):
        table = self._nested_table()
        rows = [
            {
                'id': 1,
                'members': {
                    'name': ['alice', 'bob'],
                    'age': [34, 29],
                },
            },
            {
                'id': 2,
                'members': {
                    'name': ['carol'],
                    'age': [41],
                },
            },
        ]

        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                connection.execute(table.insert(), rows)

                result = connection.execute(
                    select(
                        table.c.id,
                        table.c.members.name_,
                        table.c.members.age
                    ).order_by(table.c.id)
                ).fetchall()
            finally:
                table.drop(bind=connection)

        self.assertEqual(
            result,
            [
                (1, ['alice', 'bob'], [34, 29]),
                (2, ['carol'], [41]),
            ]
        )

    def test_flatten_nested_insert_preserves_defaults_and_escaped_names(self):
        table = self._nested_table()
        table.append_column(Column('display name', types.String))
        table.append_column(Column(
            'default value', types.UInt32, default=text('42')
        ))
        table.append_column(Column(
            'bound_default', types.UInt32, default=literal(43)
        ))
        rows = [
            {
                'id': i,
                'display name': name,
                'members': {'name': [name], 'age': [age]},
            }
            for i, name, age in [(1, 'alice', 34), (2, 'bob', 29)]
        ]
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                connection.execute(table.insert(), rows)
                connection.execute(table.insert(), {
                    'id': 3, 'display name': 'carol',
                    'members': {'name': ['carol'], 'age': [41]},
                    'default value': 7, 'bound_default': 8,
                })
                result = connection.execute(select(
                    table.c.id, table.c['display name'],
                    table.c['default value'], table.c.bound_default,
                ).order_by(table.c.id)).fetchall()
            finally:
                table.drop(bind=connection)
        self.assertEqual(result, [
            (1, 'alice', 42, 43), (2, 'bob', 42, 43), (3, 'carol', 7, 8),
        ])

    def test_flatten_nested_reflection_returns_array_subcolumns(self):
        table = self._nested_table()

        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                columns = inspect(connection).get_columns(table.name)
            finally:
                table.drop(bind=connection)

        reflected = {column['name']: column['type'] for column in columns}

        self.assertNotIn('members', reflected)
        self.assertIsInstance(reflected['members.name'], types.Array)
        self.assertEqual(reflected['members.name'].item_type, types.String)
        self.assertIsInstance(reflected['members.age'], types.Array)
        self.assertEqual(reflected['members.age'].item_type, types.UInt8)

    def test_reflected_flattened_columns_can_be_inserted(self):
        table = self._nested_table()
        table.append_column(Column('members_name', types.String))
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                reflected = Table(
                    table.name, self.metadata(), autoload_with=connection
                )
                row = {
                    'id': 1, 'members.name': ['Alice'], 'members.age': [34],
                    'members_name': 'group',
                }
                connection.execute(reflected.insert(), row)
                connection.execute(reflected.insert(), [
                    dict(row, id=2), dict(row, id=3),
                ])
                result = connection.execute(select(
                    reflected.c.id, reflected.c['members.name'],
                    reflected.c.members_name,
                ).order_by(reflected.c.id)).all()
            finally:
                table.drop(bind=connection)
        self.assertEqual(
            result,
            [(i, ['Alice'], 'group') for i in (1, 2, 3)],
        )

    def test_flatten_nested_insert_preserves_core_result_parameters(self):
        table = Table(
            'test_nested_core_result', self.metadata(),
            Column('some id', types.UInt32, primary_key=True,
                   default=text('38')),
            Column('members', types.Nested(Column('name', types.String))),
            engines.Memory(),
        )
        row = {'some id': 37, 'members': {'name': ['Alice']}}
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                result = connection.execute(table.insert(), row)
                self.assertEqual(result.inserted_primary_key_rows, [(37,)])
                expected = [row] if result.context.executemany else row
                self.assertEqual(result.last_inserted_params(), expected)

                result = connection.execute(table.insert(), {
                    'members': row['members'],
                })
                self.assertEqual(result.inserted_primary_key_rows, [(38,)])
            finally:
                table.drop(bind=connection)

    def test_orm_insert_can_omit_nested_column(self):
        mapper = registry()

        class Family:
            pass

        table = self._nested_table()
        mapper.map_imperatively(Family, table, primary_key=[table.c.id])
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                with Session(connection) as session:
                    session.add(Family(id=1))
                    session.flush()
                result = connection.execute(select(
                    table.c.id, func.length(table.c.members.name_)
                )).one()
            finally:
                table.drop(bind=connection)
        self.assertEqual(result, (1, 0))

    def test_flatten_nested_tuple_children_round_trip(self):
        table = Table(
            'test_nested_tuple_child', self.metadata(),
            Column('n', types.Nested(Column('pair', types.Tuple(
                types.UInt8, types.String,
            )))),
            engines.Memory(),
        )
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                row = {'n': {'pair': [(1, 'one'), (2, 'two')]}}
                connection.execute(table.insert(), row)
                pairs = table.c.n.pair
                result = connection.execute(select(
                    func.tupleElement(func.arrayElement(pairs, 1), 1),
                    func.tupleElement(func.arrayElement(pairs, 2), 2),
                )).one()
            finally:
                table.drop(bind=connection)
        self.assertEqual(result, (1, 'two'))

    def test_probe_unflattened_nested_describe_shape(self):
        if self.server_version < (24, 6, 0):
            self.skipTest(
                'Unflattened Nested DESCRIBE shape is asserted from 24.6'
            )

        table = self._unflattened_nested_table()

        with self._nested_connection(0) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                server_version = connection.execute(
                    text('SELECT version()')
                ).fetchall()[0][0]
                flatten_nested = self._effective_flatten_nested(connection)
                described = connection.execute(text(
                    'DESCRIBE TABLE {}'.format(table.name)
                )).fetchall()
            finally:
                table.drop(bind=connection)

        self.assertRegex(server_version, r'^\d+\.\d+\.\d+')
        self.assertFalse(flatten_nested)
        self.assertEqual([row[0] for row in described], ['n'])
        self.assertTrue(described[0][1].startswith('Nested('))

        reflected = self.session.bind.dialect._get_column_type(
            'n', described[0][1]
        )
        self.assertIsInstance(reflected, types.Nested)

    def test_unflattened_nested_describe_returns_nested_type(self):
        if self.server_version < (24, 6, 0):
            self.skipTest(
                'Unflattened Nested DESCRIBE shape is asserted from 24.6'
            )

        table = self._unflattened_nested_table()

        with self._nested_connection(0) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)
            try:
                columns = inspect(connection).get_columns(table.name)
            finally:
                table.drop(bind=connection)

        reflected = columns[0]['type']
        self.assertIsInstance(reflected, types.Nested)
        self.assertEqual([column.name for column in reflected.columns],
                         ['a', 'b'])

        nested_b = reflected.columns[1].type
        self.assertIsInstance(nested_b, types.Nested)
        self.assertEqual([column.name for column in nested_b.columns],
                         ['c', 'd'])

        nested_d = nested_b.columns[1].type
        self.assertIsInstance(nested_d, types.Nested)
        self.assertEqual([column.name for column in nested_d.columns], ['e'])
        self.assertIsInstance(nested_d.columns[0].type, types.Date)

    def test_native_session_set_flatten_nested_zero_rejects_mapping_insert(
        self,
    ):
        if self.session.bind.dialect.driver != 'native':
            self.skipTest('session-level SET tracking is native-specific')

        table = self._nested_table()

        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)

        try:
            with self.session.bind.connect() as connection:
                connection.execute(text('SET flatten_nested = 0'))
                with self.assertRaisesRegex(
                    NotImplementedError,
                    'flatten_nested=0 insert support is not implemented'
                ):
                    connection.execute(
                        table.insert(),
                        {
                            'id': 1,
                            'members': {
                                'name': ['alice'],
                                'age': [34],
                            },
                        }
                    )
        finally:
            with self.session.bind.connect() as connection:
                table.drop(bind=connection, if_exists=True)

    def test_native_set_quoted_flatten_nested_zero_rejects_insert(self):
        if self.session.bind.dialect.driver != 'native':
            self.skipTest('session-level SET tracking is native-specific')

        table = self._nested_table()

        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)

        try:
            with self.session.bind.connect() as connection:
                connection.execute(text("SET flatten_nested = '0'"))
                with self.assertRaisesRegex(
                    NotImplementedError,
                    'flatten_nested=0 insert support is not implemented'
                ):
                    connection.execute(
                        table.insert(),
                        {
                            'id': 1,
                            'members': {
                                'name': ['alice'],
                                'age': [34],
                            },
                        }
                    )
        finally:
            with self.session.bind.connect() as connection:
                table.drop(bind=connection, if_exists=True)

    def test_native_set_list_flatten_nested_zero_rejects_insert(self):
        if self.session.bind.dialect.driver != 'native':
            self.skipTest('session-level SET tracking is native-specific')

        table = self._nested_table()

        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)

        try:
            with self.session.bind.connect() as connection:
                connection.execute(text(
                    'SET flatten_nested = 0, max_threads = 4'
                ))
                with self.assertRaisesRegex(
                    NotImplementedError,
                    'flatten_nested=0 insert support is not implemented'
                ):
                    connection.execute(
                        table.insert(),
                        {
                            'id': 1,
                            'members': {
                                'name': ['alice'],
                                'age': [34],
                            },
                        }
                    )
        finally:
            with self.session.bind.connect() as connection:
                table.drop(bind=connection, if_exists=True)

    def test_native_multiline_set_flatten_nested_zero_rejects_insert(self):
        if self.session.bind.dialect.driver != 'native':
            self.skipTest('session-level SET tracking is native-specific')

        table = self._nested_table()

        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)

        try:
            with self.session.bind.connect() as connection:
                connection.execute(text(
                    'SET max_threads = 1,\nflatten_nested = 0'
                ))
                with self.assertRaisesRegex(
                    NotImplementedError,
                    'flatten_nested=0 insert support is not implemented'
                ):
                    connection.execute(
                        table.insert(),
                        {
                            'id': 1,
                            'members': {
                                'name': ['alice'],
                                'age': [34],
                            },
                        }
                    )
        finally:
            with self.session.bind.connect() as connection:
                table.drop(bind=connection, if_exists=True)


    def test_single_row_insert_values_with_inline_expr_and_nested(self):
        table = self._nested_table()
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)

        try:
            with self._nested_connection(1) as connection:
                connection.execute(
                    table.insert().values(
                        id=func.toUInt32(10),
                        members={'name': ['alice', 'bob'], 'age': [30, 25]},
                    )
                )
                connection.execute(
                    table.insert().values(
                        id=11,
                        members={'name': ['carol'], 'age': [40]},
                    )
                )
                connection.execute(
                    table.insert().values(
                        id=func.toUInt32(12),
                        members=bindparam('custom_members'),
                    ),
                    {'custom_members': {'name': ['dave'], 'age': [22]}},
                )
                rows = connection.execute(
                    select(
                        table.c.id,
                        table.c.members.name_,
                        table.c.members.age,
                    ).order_by(table.c.id)
                ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        (10, ['alice', 'bob'], [30, 25]),
                        (11, ['carol'], [40]),
                        (12, ['dave'], [22]),
                    ],
                )
        finally:
            with self._nested_connection(1) as connection:
                table.drop(bind=connection, if_exists=True)

    def test_single_row_insert_values_respects_flatten_nested_zero(self):
        if self.session.bind.dialect.driver != 'native':
            self.skipTest('session-level SET tracking is native-specific')

        table = self._nested_table()
        with self._nested_connection(1) as connection:
            table.drop(bind=connection, if_exists=True)
            table.create(bind=connection)

        try:
            with self.session.bind.connect() as connection:
                connection.execute(text('SET flatten_nested = 0'))
                with self.assertRaisesRegex(
                    NotImplementedError,
                    'flatten_nested=0 insert support is not implemented',
                ):
                    connection.execute(
                        table.insert().values(
                            id=func.toUInt32(1),
                            members={'name': ['alice'], 'age': [34]},
                        )
                    )
        finally:
            with self.session.bind.connect() as connection:
                table.drop(bind=connection, if_exists=True)

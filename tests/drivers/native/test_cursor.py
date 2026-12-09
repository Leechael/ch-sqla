import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import bindparam, column, create_engine, table, text

from clickhouse_sqlalchemy.drivers.native.connector import Connection, Cursor
from tests.testcase import NativeSessionTestCase
from tests.util import require_server_version


class CursorTestCase(NativeSessionTestCase):
    def test_execute_without_context(self):
        raw = self.session.bind.raw_connection()
        cur = raw.cursor()

        cur.execute("SELECT * FROM system.numbers LIMIT 1")
        rv = cur.fetchall()
        self.assertEqual(len(rv), 1)

    def test_execute_with_context(self):
        rv = self.session.execute(text("SELECT * FROM system.numbers LIMIT 1"))

        self.assertEqual(len(rv.fetchall()), 1)

    def test_check_iter_cursor(self):
        rv = self.session.execute(
            text('SELECT number FROM system.numbers LIMIT 5')
        )
        self.assertListEqual(list(rv), [(x,) for x in range(5)])

    def test_execute_with_stream(self):
        rv = self.session.execute(
            text("SELECT * FROM system.numbers LIMIT 1")
        ).yield_per(10)

        self.assertEqual(len(rv.fetchall()), 1)

    def test_with_stream_results(self):
        rv = self.session.execute(text("SELECT * FROM system.numbers LIMIT 1"),
                                  execution_options={"stream_results": True})

        self.assertEqual(len(rv.fetchall()), 1)

    @require_server_version(23, 2, 1)
    def test_with_settings_in_execution_options(self):
        rv = self.session.execute(
            text("SELECT * FROM system.numbers LIMIT 1"),
            execution_options={"settings": {"final": 1}}
        )
        self.assertEqual(
            dict(rv.context.execution_options), {"settings": {"final": 1}}
        )
        self.assertEqual(len(rv.fetchall()), 1)

    def test_set_query_id(self):
        query_id = str(uuid.uuid4())
        rv = self.session.execute(
            text(
                f"SELECT query_id "
                f"FROM system.processes "
                f"WHERE query_id = '{query_id}'"
            ), execution_options={'query_id': query_id}
        )
        self.assertEqual(rv.fetchall()[0][0], query_id)


@pytest.fixture
def offline_native_connection(monkeypatch):
    transport = Mock(spec=Connection.transport_cls)
    monkeypatch.setattr(
        Connection.transport_cls, 'from_url', lambda _: transport
    )
    engine = create_engine('clickhouse+native://')
    monkeypatch.setattr(engine.dialect, 'initialize', lambda _: None)
    try:
        with engine.connect() as connection:
            yield connection, transport
    finally:
        engine.dispose()


@pytest.fixture(params=['update', 'delete'])
def mutation_statement(request):
    items = table('items', column('id'), column('value'))
    if request.param == 'update':
        statement = items.update().values(value=2)
    else:
        statement = items.delete()
    return statement.where(items.c.id == bindparam('target_id'))


def test_compiled_batch_mutation_is_rejected(
    offline_native_connection, mutation_statement
):
    connection, transport = offline_native_connection

    with pytest.raises(NotImplementedError, match='Execute each mutation'):
        connection.execute(
            mutation_statement, [{'target_id': 1}, {'target_id': 2}]
        )

    transport.execute.assert_not_called()
    transport.execute_iter.assert_not_called()


@pytest.mark.parametrize('operation', [
    'ALTER TABLE items UPDATE value=2 WHERE id=%(id)s',
    '/* INSERT */\n-- comment\n aLtEr TABLE items DELETE WHERE id=%(id)s',
    '/* outer /* inner */ INSERT */ '
    'UPDATE items SET value=2 WHERE id=%(id)s',
    '#! comment\n \ufeffDeLeTe FROM items WHERE id=%(id)s',
])
def test_raw_batch_mutation_is_rejected(operation):
    transport = Mock(spec=Connection.transport_cls)
    cursor = Cursor(SimpleNamespace(transport=transport))

    with pytest.raises(NotImplementedError, match='Execute each mutation'):
        cursor.executemany(operation, [{'id': 1}, {'id': 2}])

    assert transport.mock_calls == []


@pytest.mark.parametrize('params', [{'target_id': 1}, [{'target_id': 1}]])
def test_single_mutation_uses_ordinary_driver_execution(
    offline_native_connection, mutation_statement, params
):
    connection, transport = offline_native_connection
    transport.execute.return_value = ([], [])

    result = connection.execute(mutation_statement, params)

    transport.execute.assert_called_once()
    args, kwargs = transport.execute.call_args
    assert args[0].startswith('ALTER TABLE items ')
    assert kwargs['params']['target_id'] == 1
    assert kwargs['with_column_types'] is True
    assert result.rowcount == -1
    assert result.fetchall() == []


@pytest.mark.parametrize('params', [None, []])
def test_mutation_without_parameter_sets_still_executes(
    offline_native_connection, params
):
    connection, transport = offline_native_connection
    transport.execute.return_value = ([], [])

    statement = text('ALTER TABLE items DELETE WHERE id=1')
    result = connection.execute(statement, params)

    transport.execute.assert_called_once()
    assert transport.execute.call_args.kwargs['params'] == {}
    assert transport.execute.call_args.kwargs['with_column_types'] is True
    assert result.rowcount == -1


@pytest.mark.parametrize('raw', [False, True])
def test_batch_insert_uses_driver_insert_protocol(
    offline_native_connection, raw
):
    connection, transport = offline_native_connection
    transport.execute.return_value = 2
    rows = [{'id': 1}, {'id': 2}]
    if raw:
        sql = (
            '/* outer /* inner */ DELETE */\n-- UPDATE\n# comment\n'
            'iNsErT INTO items (id) VALUES'
        )
        result = connection.exec_driver_sql(sql, rows)
    else:
        sql = 'INSERT INTO items (id) VALUES'
        statement = table('items', column('id')).insert()
        result = connection.execute(statement, rows)

    transport.execute.assert_called_once()
    args, kwargs = transport.execute.call_args
    assert args[0].rstrip() == sql
    assert kwargs['params'] == rows
    assert 'with_column_types' not in kwargs
    assert result.rowcount == 2
    assert result.fetchall() == []
